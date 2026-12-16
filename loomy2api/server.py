"""HTTP gateway: OpenAI-compatible + Anthropic-compatible endpoints."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import os
import select
import socket
import threading
import time
import traceback
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from . import constants as C
from . import anthropic as anth
from .httpc import ClientGone
from .panel import Panel
from .pool import AccountPool, PoolError
from .routing import session_key
from .upstream import ModelGateway, UpstreamError, sse_usage, human_usage
from .usage import UsageLedger

__all__ = ["Gateway", "serve"]


def _secret_equal(a: str, b: str) -> bool:
    """常量时间比较两个密钥。

    先 SHA-256 摘要再比：长度差异被吸收进摘要，比较耗时不随前缀匹配长度变化，
    避免计时侧信道（借鉴 workbuddy2api-panel 的 internal/httpauth）。
    """
    da = hashlib.sha256((a or "").encode("utf-8")).digest()
    db = hashlib.sha256((b or "").encode("utf-8")).digest()
    return hmac.compare_digest(da, db)


def _rate(usage: Dict[str, Any], elapsed: float) -> str:
    """把 usage 折算成 token/秒，拼进日志尾巴。"""
    if not elapsed or elapsed <= 0:
        return ""
    total = 0
    for key in ("completion_tokens", "total_tokens"):
        value = (usage or {}).get(key)
        if isinstance(value, (int, float)) and value:
            total = int(value)
            break
    return f" {total / elapsed:.1f}tok/s" if total else ""


def _rewrite_sse_model(line: bytes, display: str) -> bytes:
    """Rewrite the top-level ``"model"`` of one SSE ``data:`` line to
    ``display`` (the outward id). Only that one key is touched — the
    content/reasoning/tool_calls bytes pass through untouched. Non-JSON,
    ``[DONE]`` and non-data lines are returned unchanged."""
    s = line.strip()
    if not s.startswith(b"data:"):
        return line
    payload = s[5:].strip()
    if not payload or payload == b"[DONE]":
        return line
    try:
        j = json.loads(payload.decode("utf-8"))
    except Exception:                               # noqa: BLE001
        return line
    if not isinstance(j, dict) or "model" not in j:
        return line
    j["model"] = display
    return b"data: " + json.dumps(j, ensure_ascii=False).encode("utf-8")


# ------------------------------------------------------------------ context compress
# Gateway-side auto-compression, deliberately simple (owner order 2026-10-28:
# no LLM summarisation call, no extra upstream round trip, no latency on the
# normal path). Trigger: estimated prompt + reserved output >= 85% of the
# model's context_length. Action: drop the OLDEST whole conversation blocks
# until back under 70%, never dropping system messages, never splitting an
# assistant tool_calls + its tool results, never dropping the last block.

def _msg_text(msg):
    content = msg.get('content')
    parts = []
    if isinstance(content, str):
        parts.append(content)
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict):
                for key in ('text', 'content'):
                    value = part.get(key)
                    if isinstance(value, str):
                        parts.append(value)
    for call in (msg.get('tool_calls') or []):
        if isinstance(call, dict):
            fn = call.get('function') or {}
            if isinstance(fn.get('name'), str):
                parts.append(fn['name'])
            if isinstance(fn.get('arguments'), str):
                parts.append(fn['arguments'])
    return ''.join(parts)

def _estimate_tokens(messages, tools):
    total = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        total += 8
        text = _msg_text(msg)
        # 与原逐字生成器完全等价的计数，但走 C 实现：
        # encode('ascii', 'ignore') 只保留 ord <= 127 的字符，
        # 其长度即 ASCII 字符数，其余均为非 ASCII 字符。
        ascii_n = len(text.encode('ascii', 'ignore'))
        # 非 ASCII 字符按 0.7 token 计：2026-12-06 实测，9240 字中文正文
        # 上游实计 6003 prompt token（0.65 字/token），旧的 1.0 估算
        # 高估约 1.5 倍，曾导致 12-03 一次 1,086,020 估算触发压缩、丢了
        # 958 条消息，而实际约 700K 根本没到 891K 的压缩线。0.7 留一点
        # 余量；宁可少压一点（上游超限会明确 400），不静默丢上下文。
        total += int((len(text) - ascii_n) * 0.7) + ascii_n // 4
    if tools:
        try:
            total += len(json.dumps(tools, ensure_ascii=False)) // 4
        except Exception:
            pass
    return total


def _use_keepalive_path(orig_max: int, est_prompt: int, cfg) -> bool:
    """非流式请求是否走 chunked + 保活的长任务路。

    触发条件（任一成立）：客户端原始输出上限大，或输入 prompt 大。
    只看输出上限不够：大 prompt 小 cap 的请求同样在 prefill 上花
    几十秒——2026-12-06 实测 prefill 约 600 tok/s，30K 输入约 50s，
    再叠加生成必超 Cloudflare 60s 504 线。阈值 30000 来自该速度。
    代价与原长任务路相同：先发 200 头，上游非 200 只能以 200 + 错误
    body 回，状态码会被掩盖；这是为大任务保活付的代价，注释写明。
    """
    min_tok = int(cfg.get("keepalive_min_tokens") or 1500)
    min_input = int(cfg.get("keepalive_min_input_tokens") or 30000)
    return orig_max >= min_tok or est_prompt >= min_input


def _open_budget(est_prompt: int, cfg) -> float:
    """流式打开（上传 + 等响应头）的预算秒数，按 prompt 大小缩放。

    2026-12-15 实锤：旧版固定 20s 统管上传与等头，大 prompt 上传停顿
    或上游 prefill 期间迟迟不回头，三个账号轮流在 20s 被砍、502 收场
    ——72 小时 stream 44 次尝试 0 成功，非流式（3600s 时限）却能通。
    上游回头慢是 prefill，不是连接已死：预算 = 基础 20s + 每 300
    估算 token 加 1s，封顶 stream_open_max_seconds（默认 180s）。
    小 prompt 仍是 20s 快失败、快换号，行为不变。
    """
    base = float(cfg.get("stream_first_chunk_timeout") or 20)
    cap = float(cfg.get("stream_open_max_seconds") or 180)
    return min(cap, base + max(0, int(est_prompt)) / 300.0)


def _compress_messages(messages, tools, context_length, max_output, threshold=0.85, target=0.70):
    if not messages or not context_length or context_length <= 0:
        return messages, None
    if not (0 < threshold < 1) or not (0 < target < threshold):
        return messages, None
    limit = int(context_length * threshold)
    goal = int(context_length * target)
    rough = sum(len(_msg_text(m)) for m in messages if isinstance(m, dict))
    if tools:
        try:
            rough += len(json.dumps(tools, ensure_ascii=False)) // 4
        except Exception:
            pass
    if rough + int(max_output or 0) <= limit:
        return messages, None
    total = _estimate_tokens(messages, tools) + int(max_output or 0)
    if total <= limit:
        return messages, None
    system = [m for m in messages if isinstance(m, dict) and m.get('role') == 'system']
    blocks = []
    current = []
    for m in messages:
        if not isinstance(m, dict) or m.get('role') == 'system':
            continue
        if m.get('role') == 'user' and current:
            blocks.append(current)
            current = [m]
        elif current:
            current.append(m)
        else:
            current = [m]
    if current:
        blocks.append(current)
    if len(blocks) <= 1:
        return messages, None
    kept = list(blocks)
    # 各 block 的 token 数只算一次（原代码每丢一个 block 就把剩余全部
    # 重算一遍：N 个 block 就是 N 次全量估算，巨型 prompt 下直接卡死）。
    # 每条消息的 token 贡献是可加的，tools 只计一次，与原算术完全等价。
    block_tokens = [_estimate_tokens(b, None) for b in kept]
    system_tokens = _estimate_tokens(system, tools)
    max_out = int(max_output or 0)
    total_kept = system_tokens + sum(block_tokens)
    drop = 0
    while len(kept) - drop > 1 and total_kept + max_out > goal:
        total_kept -= block_tokens[drop]
        drop += 1
    kept = kept[drop:]
    result = system + [m for b in kept for m in b]
    if len(result) == len(messages):
        return messages, None
    info = {'original_tokens': total, 'compressed_tokens': _estimate_tokens(result, tools) + int(max_output or 0), 'dropped_messages': len(messages) - len(result), 'kept_messages': len(result)}
    return result, info

def _security_headers(cfg) -> Dict[str, str]:
    """面板/接口的安全响应头（可关）。CSP 只放行内联脚本与同源资源。

    面板是单文件内联 HTML（go:embed 风格），所以 ``unsafe-inline`` 必须留着，
    但 ``connect-src 'self'`` 仍能把数据外发限制在同源。
    """
    if not cfg.get("security_headers", True):
        return {}
    return {
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
    }


class Logger:
    """Timestamped file+console logger (never raises).

    三件事（都是排障时最缺的）:

    * **级别** —— ``[INFO]`` / ``[WARN]`` / ``[ERROR]``，面板可按级别过滤。
      兼容历史写在消息里的 ``[warn]`` / ``[error]`` 前缀：自动升级为级别
      并剥掉前缀，不重复显示。
    * **请求 ID** —— thread-local 上下文，一次请求的所有日志串在同一个
      ``[req:xxxxxxxx]`` 下；错误响应里回传同一个 ID，日志能对上号。
    * **按大小轮转** —— 默认 20MB，留 3 份历史，避免日志文件把盘撑满。
    """

    def __init__(self, log_dir: Path, name: str = "gateway.log",
                 console: bool = True, max_bytes: int = 20 * 1024 * 1024,
                 backups: int = 3):
        self.path = Path(log_dir) / name
        self.console = console
        self.max_bytes = max_bytes
        self.backups = backups
        self._lock = threading.Lock()
        self._ctx = threading.local()

    # -- 请求上下文（thread-local）------------------------------------
    def bind(self, **kw) -> None:
        for k, v in kw.items():
            setattr(self._ctx, k, v)

    def unbind(self, *names) -> None:
        for n in names:
            try:
                delattr(self._ctx, n)
            except AttributeError:
                pass

    # -- 级别便捷方法 -------------------------------------------------
    def info(self, message: str) -> None:
        self(message, level="INFO")

    def warn(self, message: str) -> None:
        self(message, level="WARN")

    def error(self, message: str) -> None:
        self(message, level="ERROR")

    def __call__(self, message: str, *, level: str = "INFO",
                 console: Optional[bool] = None) -> None:
        # 历史消息里的级别前缀 → 升级为真正的级别
        for prefix, lv in (("[warn]", "WARN"), ("[error]", "ERROR"),
                           ("[debug]", "DEBUG")):
            if message.startswith(prefix):
                level = lv
                message = message[len(prefix):].lstrip()
                break
        rid = getattr(self._ctx, "request_id", None)
        head = "[%s]" % time.strftime("%Y-%m-%d %H:%M:%S")
        if rid:
            head += " [req:%s]" % rid
        line = "%s [%s] %s" % (head, level, message)
        if self.console if console is None else console:
            print(line, flush=True)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                self._rotate_if_needed()
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception:                               # noqa: BLE001
            pass

    def _rotate_if_needed(self) -> None:
        """超 max_bytes 就轮转：当前 → .1，.1 → .2 …… 超出 backups 的丢弃。"""
        try:
            if not self.path.exists():
                return
            if self.path.stat().st_size < self.max_bytes:
                return
            for i in range(self.backups, 0, -1):
                src = self.path.with_name(self.path.name + ".%d" % i)
                if i >= self.backups:
                    try:
                        src.unlink()
                    except OSError:
                        pass
                    continue
                dst = self.path.with_name(self.path.name + ".%d" % (i + 1))
                if src.exists():
                    src.rename(dst)
            self.path.rename(self.path.with_name(self.path.name + ".1"))
        except Exception:                               # noqa: BLE001
            pass


class Gateway:
    """Holds the configuration, the account pool and the model catalogue."""

    def __init__(self, cfg, log: Optional[Logger] = None):
        self.cfg = cfg
        self.log = log or Logger(cfg.path("log_dir", "logs"),
                                 console=bool(cfg.get("log_console", True)))
        self.pool = AccountPool(cfg, logger=self.log)
        self.models_client = ModelGateway(cfg)
        self.panel = Panel(self)
        self.models: list = []
        self._models_lock = threading.Lock()
        #: 请求级用量台账（面板「用量」页）
        self.usage = UsageLedger(
            int(cfg.get("usage_max_entries") or 500),
            persist_path=Path(__file__).resolve().parent.parent / "state"
            / "usage.jsonl")

    # -- model catalogue -------------------------------------------------

    def refresh_models(self) -> list:
        acc = None
        try:
            acc = self.pool.acquire()
            payload = self.models_client.models(acc.session)
            data = payload.get("data") or []
            for m in data:
                if isinstance(m, dict) and (m.get("multiplier") in (None, "", 0)):
                    # 取名字里**最后**一个 x 倍率：型号本身就带数字
                    # （"Spark-X2.6 正式版(限时免费)(x0.0)" 取第一个会读成 2.6，
                    # 实际倍率是末尾的 x0.0）。2026-11-14 实锤。
                    mms = re.findall(r"(?:x|×)([0-9]+(?:\.[0-9]+)?)",
                                     str(m.get("name") or ""), re.I)
                    if mms:
                        m["multiplier"] = float(mms[-1])
                # 字段级修正与 catalogue() 共用同一张表：2026-12-03 起上游
                # 名字是干净的 "Spark X2.6"，正则会读出 2.6，这里直接钉死 0.0
                #（限时免费），避免 self.models 与对外目录口径不一致。
                for _k, _v in C.MODEL_FIELD_OVERRIDES.get(
                        m.get("id") or "", {}).items():
                    m[_k] = _v
            with self._models_lock:
                self.models = data
            self.log(f"上游模型列表已刷新：{len(data)} 个")
        except Exception as exc:                        # noqa: BLE001
            with self._models_lock:
                have = bool(self.models)
            if not have:
                self.models = [dict(m, object="model", owned_by="loomy")
                               for m in C.FALLBACK_MODELS]
                self.log(f"[warn] 拉取模型列表失败，使用内置清单：{exc}")
        finally:
            if acc is not None:
                # 之前漏了 release，在途计数一直占着（默认不限所以没爆，
                # 但开了 max_inflight_per_account 就会慢慢占满）
                self.pool.release(acc)
        return self.models

    def start_models_refresher(self) -> None:
        """后台线程：定期刷新上游模型列表。

        之前只在启动时拉一次，7 天不更新用户都发现不了
        （2026-10-13 实锤：10-06 到 10-13 零刷新）。
        默认 24 小时，可配 ``models_refresh_hours``（最少 1 小时）。
        """
        if getattr(self, "_models_thread", None) \
                and self._models_thread.is_alive():
            return
        interval = max(3600, int(float(self.cfg.get("models_refresh_hours")
                                      or 24) * 3600))
        stop = threading.Event()
        self._models_stop = stop

        def _loop() -> None:
            # 启动时 start() 已经刷过一次，这里先睡满一个周期
            while not stop.wait(interval):
                try:
                    self.refresh_models()
                except Exception as exc:                # noqa: BLE001
                    self.log(f"[warn] 模型列表定时刷新异常：{exc}")

        t = threading.Thread(target=_loop, name="models-refresher", daemon=True)
        t.start()
        self._models_thread = t
        self.log(f"模型列表定时刷新已启动（每 {interval / 3600:.1f} 小时）")

    def start_daily_checkin(self) -> None:
        """后台线程：每日自动签到（领每日积分）。

        之前只有面板手动按钮，用户忘记点就断档
        （2026-10-14 实锤：3147 烧光额度后才发现当天没签到，
        但周期内已领过，再点也领不到）。
        每天 UTC 00:30 后检查一次（错开整点），上游幂等，
        已领过则直接跳过。可配 ``daily_checkin`` false 关闭。
        """
        if getattr(self, "_checkin_thread", None) \
                and self._checkin_thread.is_alive():
            return
        if str(self.cfg.get("daily_checkin", "true")).lower() in ("0", "false", "no"):
            self.log("每日自动签到已关闭（daily_checkin=false）")
            return
        stop = threading.Event()
        self._checkin_stop = stop
        last_date = {"v": ""}

        def _loop() -> None:
            import datetime as _dt
            while not stop.wait(3600):          # 每小时看一眼
                try:
                    today = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
                    if today == last_date["v"]:
                        continue
                    # 每天 00:30 UTC 后再签，错开整点重置
                    now_utc = _dt.datetime.now(_dt.timezone.utc)
                    if now_utc.hour == 0 and now_utc.minute < 30:
                        continue
                    result = self.panel.checkin()
                    ok = sum(1 for r in result.get("results", []) if r.get("ok"))
                    total = len(result.get("results", []))
                    self.log(f"[checkin] 每日自动签到完成：{ok}/{total} 个账号成功")
                    last_date["v"] = today
                except Exception as exc:        # noqa: BLE001
                    self.log(f"[warn] 每日自动签到异常：{exc}")

        t = threading.Thread(target=_loop, name="daily-checkin", daemon=True)
        t.start()
        self._checkin_thread = t
        self.log("每日自动签到已启动（每天 UTC 00:30 后执行）")

    def catalogue(self) -> list:
        # Downstream model ids are the official ones, not the upstream API's
        # abbreviations: upstream DeepSeek-V4.1-Flash is shown as
        # deepseek-v4.1-flash, and upstream deepseek-v4-flash-1017 is shown as
        # deepseek-v4.1-flash-1017 (the official DeepSeek id; the 1017 snapshot
        # belongs to V4.1, not V4). Upstream requests still use the upstream ids
        # (see resolve_model); translating here on every call keeps a later
        # upstream refresh from reverting the outward ids.
        # Same treatment for C.MODEL_FIELD_OVERRIDES: fields the upstream
        # itself gets wrong (spark-x2.6 multiplier) are corrected here so
        # /v1/models and the panel can never show the wrong value, whatever
        # a refresh returned.
        with self._models_lock:
            if not self.models:
                self.models = [dict(m, object="model", owned_by="loomy")
                               for m in C.FALLBACK_MODELS]
            out = []
            for m in self.models:
                if isinstance(m, dict):
                    if m.get("id") == "DeepSeek-V4.1-Flash":
                        m = dict(m, id="deepseek-v4.1-flash")
                    if m.get("id") == "deepseek-v4-flash-1017":
                        m = dict(m, id="deepseek-v4.1-flash-1017")
                    override = C.MODEL_FIELD_OVERRIDES.get(m.get("id") or "")
                    if override:
                        m = dict(m, **override)
                out.append(m)
            return out

    def max_output_tokens(self, model: str) -> int:
        # Upstream catalogue carries a per-model max_output_tokens; use it
        # as the gateway-wide maximum. Fallback map covers the models seen
        # in the live catalogue when the catalogue refresh has failed.
        for entry in self.catalogue():
            if isinstance(entry, dict) and entry.get("id") == model:
                v = entry.get("max_output_tokens")
                if isinstance(v, int) and v > 0:
                    return v
        known = {
            "deepseek-v4.1-flash-1017": 384000,
            "deepseek-v4-flash-1017": 384000,
            "DeepSeek-V4.1-Flash": 384000,
            "deepseek-v4.1-flash": 384000,
            "Hy4-Flash": 64000,
            "spark-x2.6": 131072,
            "GLM-5.3-Flash": 131072,
            "qwen3.8-flash": 131072,
        }
        return known.get(model, 131072)

    def context_length(self, model: str) -> int:
        for entry in self.catalogue():
            if isinstance(entry, dict) and entry.get('id') == model:
                v = entry.get('context_length')
                if isinstance(v, int) and v > 0:
                    return v
        known = {'deepseek-v4.1-flash-1017': 1048576, 'deepseek-v4-flash-1017': 1048576, 'DeepSeek-V4.1-Flash': 1048576, 'deepseek-v4.1-flash': 1048576, 'Hy4-Flash': 1000000, 'spark-x2.6': 1048576, 'GLM-5.3-Flash': 1048576, 'qwen3.8-flash': 1000000}
        return known.get(model, 1048576)

    def outward_model_id(self, requested: str) -> str:
        """Client-facing id for a request: the raw id with only the provider
        prefix stripped, or the configured (outward) default when the client
        sent none. This is what /v1/models shows and what responses report
        (see display_model); the upstream wire id is resolve_model's job."""
        name = str(requested or "").strip()
        if self.cfg.get("strip_model_prefix", True) and "/" in name:
            name = name.split("/", 1)[1].strip()
        return name or str(self.cfg.get("default_model") or C.DEFAULT_MODEL)

    def display_model(self, requested: str, served: str) -> str:
        """Model id to report downstream for a completed call.

        ``requested`` is the client's raw model string ("" = default);
        ``served`` is the id upstream actually put in its response.
        - served == resolve(requested) → the client got what it asked for:
          report the OUTWARD id (the id the client asked for, e.g.
          ``deepseek-v4.1-flash-1017``), not the upstream wire id.
          Without this, downstream consistency checks (newapi model test)
          see a mismatch and fail the model. (2026-12-03: the 1017 wire id
          is the official id now; the old abbreviated wire id
          ``deepseek-v4-flash-1017`` is dead upstream.)
        - otherwise upstream silently fell back to another model: report
          ``served`` as-is, so the fallback stays detectable instead of
          being papered over with the requested name.
        - served missing/empty: no evidence of a fallback → outward id.
        """
        if not served or served == self.resolve_model(requested):
            return self.outward_model_id(requested)
        return served

    def resolve_model(self, requested: str) -> str:
        """Model ids are used **verbatim**, with two alias exceptions.

        Only the provider prefix is stripped (``imodel/deepseek-…`` →
        ``deepseek-…``), because several clients insist on writing it. Note that
        the upstream itself falls back to its default model when it does not
        recognise an id (measured 2026-11-14: ``gpt-4o-mini`` → ``spark-x2.6``,
        HTTP 200; the old default ``deepseek-v4-flash-0731`` is delisted, so a
        request for it now also lands on ``spark-x2.6``), so a typo degrades
        instead of erroring — always check the ``model`` field of the response.

        Aliases (downstream official id → upstream API id):
        - ``deepseek-v4.1-flash`` → ``DeepSeek-V4.1-Flash`` (outward catalogue
          shows the lowercase id; sending it upstream would silently fall back).
        - ``deepseek-v4-flash-1017`` → ``deepseek-v4.1-flash-1017`` (reverse
          alias, 2026-12-03): the upstream API renamed the wire id — the
          abbreviated ``deepseek-v4-flash-1017`` is dead upstream (measured
          2026-12-03: it silently serves ``spark-x2.6``) and the official
          DeepSeek id ``deepseek-v4.1-flash-1017`` is now the upstream id
          verbatim, so the official id passes through unchanged. Old clients
          still sending the abbreviated id are translated up to the official
          id instead of falling back.

        The response side is display_model's job: it reports the outward id
        when upstream served the resolved id, and the served id when upstream
        silently fell back — the wire id must never leak into responses.
        """
        # Default goes through the same alias translation below: the
        # configured default is the outward (official) id, but upstream
        # must receive the upstream id — returning it untranslated would
        # silently serve the upstream default (spark-x2.6).
        name = self.outward_model_id(requested)
        if name == "deepseek-v4.1-flash":
            name = "DeepSeek-V4.1-Flash"
        # 2026-12-03: upstream renamed the 1017 wire id. The abbreviated
        # deepseek-v4-flash-1017 is dead (falls back to spark-x2.6); the
        # official id deepseek-v4.1-flash-1017 is now the upstream id, so
        # it passes through unchanged. Old clients still sending the
        # abbreviated id are translated up to the official id.
        if name == "deepseek-v4-flash-1017":
            name = "deepseek-v4.1-flash-1017"
        return name

    # -- background ------------------------------------------------------

    def start(self) -> None:
        self.pool.bootstrap()
        self.pool.start()
        self.refresh_models()
        self.start_models_refresher()
        self.start_daily_checkin()


# ------------------------------------------------------------------ handler


def _rate_backoff(gw, acc_name: str, model: str, hits: int) -> bool:
    """429 退避 + 止损（2026-11-26）：上游 429 原文是“模型服务当前繁忙”
    （rate_limit_error，模型级），同模型换号也一样 429；同一请求 1 秒内
    撞穿 3 个号只会把全池都打进 600~1200s 模型冷却。第 1 次 429 后退避
    N 秒再换号；第 2 次直接停，不再烧第 3 个号。返回 True=继续换号，
    False=停止，直接把 429 回给客户端。"""
    backoff = float(gw.cfg.get("retry_429_backoff_seconds") or 8)
    if hits >= 2:
        gw.log(f"[call] {acc_name} {model} http=429 已连撞 {hits} 次"
               f"（模型级繁忙，换号无用），停止换号")
        return False
    gw.log(f"[call] {acc_name} {model} http=429 模型级繁忙，"
           f"退避 {backoff:.0f}s 后再换号重试")
    time.sleep(backoff)
    return True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "loomy2api"
    gateway: Gateway = None                        # injected by serve()

    #: Statuses that implicate the *account* (drop its session / cool it down).
    ACCOUNT_FAULT = (401, 403, 402, 429)
    #: Statuses where retrying is pointless (the request itself is wrong).
    FATAL_REQUEST = (400, 404, 422)

    def setup(self):                               # noqa: D102
        super().setup()
        self._body_read = False

    # ------------------------------------------------------------- basics

    def log_message(self, fmt, *args):             # silence default access log
        return

    def _json(self, status: int, obj: Any, extra: Optional[dict] = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            for key, value in (extra or {}).items():
                self.send_header(key, str(value))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError,
                ConnectionAbortedError, TimeoutError) as exc:
            # 客户端已断开（中途取消/读超时自杀）——静默收场，别再往死管道写。
            # 之前这里抛 BrokenPipeError 会被调用方的兜底 except 接住再走
            # _error()（也是写死管道），连打两段 traceback、还给日志留一条
            # 假 502（2026-10-18 日志实锤：/v1/chat/completions 与
            # /api/panel/state 都出现过）。
            self.close_connection = True
            try:
                self.gateway.log(f"{self.command} {self._path()} → 客户端已断开，"
                                 f"响应丢弃（{type(exc).__name__}）",
                                 level="WARN")
            except Exception:                           # noqa: BLE001
                pass

    def _error(self, status: int, message: str, kind: str = "invalid_request_error") -> None:
        # Drain any unread request body and close the connection: on Windows an
        # abort (RST) rather than a clean error surfaces otherwise when we
        # reject before reading the payload (e.g. a 401 from the API-key gate).
        self._drain()
        self.close_connection = True
        payload: Dict[str, Any] = {"message": message, "type": kind, "code": status}
        rid = getattr(self, "_req_id", None)
        if rid:
            payload["request_id"] = rid
        # 被拒的请求也要留痕：之前只有响应里有，日志里查不到，
        # 排障时看不到「谁在打、为什么被拒」。带 req id，能对上号。
        try:
            self.gateway.log(
                f"{self.command} {self._path()} → {status} {message}",
                level=("ERROR" if status >= 500 else "WARN"))
        except Exception:                               # noqa: BLE001
            pass
        self._json(status, {"error": payload})

    # -- chunked 保活：防 Cloudflare 60~100s 504 -------------------------

    def _chunked_open(self) -> None:
        """开一个 chunked 响应（不带 Content-Length，可边算边发）。

        body 仍是合法 JSON（保活写的是 RFC 8259 允许的前导空白）。
        实测：走 Cloudflare 代理时非流式响应有 ~60s 硬限制（三次实测
        均在 62s 断连），换成 SSE Content-Type 也一样 —— 那是 CF 的
        限制，保活解决不了；但在**不走 CF** 的入口（IP 直连）上，保活
        能正常撑住长任务。
        """
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

    def _chunk_write(self, data: bytes) -> bool:
        """写一个 chunk；客户端已断开时返回 False。"""
        try:
            self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
            self.wfile.flush()
            return True
        except Exception:                               # noqa: BLE001
            return False

    def _chunk_close(self) -> None:
        try:
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except Exception:                               # noqa: BLE001
            pass

    def _client_gone(self) -> bool:
        """客户端是否已断开（非阻塞探测）。

        select 可读 + ``recv(MSG_PEEK)`` 返回空 = 对端已发 FIN。
        请求体早已读完，无未读数据会误判。任何异常按已断开处理。
        """
        try:
            sock = self.connection
            r, _, _ = select.select([sock], [], [], 0)
            if not r:
                return False
            return sock.recv(1, socket.MSG_PEEK) == b""
        except Exception:                               # noqa: BLE001
            return True

    def _read_stream_chunk(self, conn, resp, budget: float,
                           ping_interval: float = 15.0) -> bytes:
        """读一块上游流；空闲超 ping_interval 就向客户端发 SSE 注释保活。

        用途：首块等待与流中断保活。2026-12-06 实测：6K prompt 的首字
        在好账号上约 10s，32K prompt 的首字超 30s；Cloudflare 约 60~100s
        无字节就 504，qoder 约 60s 断开。直通流式路发头后不再静默等，
        每 15s 一个 ``: ping`` 注释（SSE 客户端直接忽略），budget 秒内
        没数据抛 TimeoutError，返回 ``b""`` 表示上游 EOF。客户端已断开
        时抛 ConnectionResetError，调用方按“客户端已断开”收尾。

        实现必须用 select + peek，不能用短 socket 超时 + 重试读：
        CPython 的 ``http.client`` 在 ``resp.read()`` 超时后会把底层的
        ``SocketIO`` 毒掉（``_timeout_occurred`` 置位，此后每次读都抛
        ``OSError: cannot read from timed out object``），而且超时那一
        刻已进缓冲的数据会丢——2026-12-06 实测，15 字节的 chunk1 在
        0.5s 超时读里丢了，后续读再也拿不到它。所以这里只在「缓冲里有
        数据（peek 非阻塞判断）或 select 说 socket 可读」时才调
        ``resp.read()``，socket 超时全程保持 ``budget``（只防真死流），
        绝不用短时限去轮询。
        """
        gw = self.gateway
        deadline = time.time() + budget
        sock = gw.models_client.live_socket(conn, resp)
        # socket 超时改成 budget：读块只在有数据时发生，超时即真死流。
        gw.models_client.set_stream_timeout(conn, budget, resp)
        while True:
            if sock is not None:
                # 缓冲里已有数据（上游一次发得多时 BufferedReader 会把
                # 多余字节留在缓冲里，select 看不到它们）：直接读。
                try:
                    sock.settimeout(0)  # peek 非阻塞：空缓冲立刻回 b""
                    has_buffered = bool(resp.fp.peek(1))
                except Exception:                   # noqa: BLE001
                    has_buffered = False
                finally:
                    try:
                        sock.settimeout(budget)
                    except Exception:               # noqa: BLE001
                        pass
                if has_buffered:
                    return resp.read(4096)
                # 缓冲为空：select 等 socket 数据，ping_interval 一到就保活。
                try:
                    r, _, _ = select.select([sock], [], [], ping_interval)
                except Exception:                   # noqa: BLE001
                    r = []
                if r:
                    return resp.read(4096)
            else:
                # 拿不到 socket（极少见）：退化成带 budget 超时的直接读。
                # 读超时即流已死，直接报超时，不重试（重试会撞上 CPython
                # 的 reader 毒化：超时后每次读都抛 OSError）。
                try:
                    return resp.read(4096)
                except (TimeoutError, OSError) as exc:
                    raise TimeoutError(f"上游 {budget:.0f}s 无数据") from exc
            if self._client_gone():
                raise ConnectionResetError("client disconnected")
            if time.time() >= deadline:
                raise TimeoutError(f"上游 {budget:.0f}s 无数据")
            try:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                raise ConnectionResetError("client disconnected")

    def _run_with_keepalive(self, fn, interval: float = 15.0,
                            cancel: Optional[threading.Event] = None):
        """阻塞调用上游期间，定期写 JSON 合法的前导空白保活。

        Cloudflare 免费版对「无字节流动」的请求约 60~100s 就返回 504 ——
        非流式长任务（写长文 / 长代码）必然被掐（实测 62s 即 504）。
        chunked + 空白前缀让连接持续有字节流动；RFC 8259 允许 JSON 值
        前后有空白，客户端 ``json.loads()`` 直接忽略，解析不受影响。

        客户端断开时（每 0.4s 探测一次，不用等 15s 的保活写失败才
        发现）立刻置位 ``cancel`` 并返回，让工作线程停掉上游调用，
        不再给已走的客户端白跑上游。
        """
        box: Dict[str, Any] = {}
        done = threading.Event()

        def worker() -> None:
            try:
                box["value"] = fn()
            except Exception as exc:                    # noqa: BLE001
                box["error"] = exc
            finally:
                done.set()

        threading.Thread(target=worker, daemon=True).start()
        last = time.time()
        while not done.wait(0.4):
            if self._client_gone():
                if cancel is not None:
                    cancel.set()
                return None                             # 客户端已断开
            if time.time() - last >= interval:
                if not self._chunk_write(b" "):         # 前导空白，JSON 合法
                    if cancel is not None:
                        cancel.set()
                    return None                         # 客户端已断开
                last = time.time()
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _drain(self) -> None:
        if self._body_read:
            return
        self._body_read = True
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            self._read_chunked()                    # 读掉并丢弃
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length:
            try:
                self.rfile.read(length)
            except Exception:                       # noqa: BLE001
                pass

    def _read_chunked(self) -> bytes:
        """读 chunked 请求体（``Transfer-Encoding: chunked``）。

        之前只认 Content-Length：大 prompt 的客户端一旦用 chunked 传输，
        请求体被整段丢弃 → 上游收到空 messages → 400，还会误冷却账号。
        """
        data = bytearray()
        try:
            while True:
                line = self.rfile.readline(65536).strip()
                if b";" in line:
                    line = line.split(b";", 1)[0]
                try:
                    size = int(line, 16)
                except ValueError:
                    break
                if size == 0:                       # 最后一块 → 读 trailer
                    while True:
                        trailer = self.rfile.readline(65536)
                        if trailer in (b"\r\n", b"\n", b""):
                            break
                    break
                data += self.rfile.read(size)
                self.rfile.read(2)                  # 块尾 CRLF
                if len(data) > 64 * 1024 * 1024:    # 64MB 防护
                    break
        except Exception:                           # noqa: BLE001
            pass
        return bytes(data)

    def _query_int(self, name: str, default: int) -> int:
        from urllib.parse import parse_qs, urlparse as _urlparse
        values = parse_qs(_urlparse(self.path).query).get(name) or []
        try:
            return int(values[0])
        except (IndexError, ValueError):
            return default

    def _read_body(self) -> bytes:
        if self._body_read:
            return b""
        self._body_read = True
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return self._read_chunked()
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length else b""

    def _read_json(self) -> Dict[str, Any]:
        raw = self._read_body()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:                        # noqa: BLE001
            raise ValueError(f"请求体不是合法 JSON / body is not valid JSON: {exc}") from exc

    def _path(self) -> str:
        """Normalise the path, keeping the non-``/v1`` surfaces intact.

        Clients are sloppy about the prefix, so ``/chat/completions`` is
        rewritten to ``/v1/chat/completions``; the panel, its API and the
        health/admin endpoints are exempt.
        """
        path = self.path.split("?", 1)[0]
        while "/v1/v1" in path:
            path = path.replace("/v1/v1", "/v1")
        if path in ("", "/", "/index.html"):
            return "/panel"                       # the panel is the landing page
        exempt = ("/panel", "/api/", "/health", "/admin", "/favicon")
        if not path.startswith(exempt):
            if path != "/v1" and not path.startswith("/v1/"):
                path = "/v1" + path
        return path.rstrip("/") or "/"

    # --------------------------------------------------------------- auth

    def _presented_key(self) -> Tuple[str, str]:
        """Pull the caller's key out of whatever shape they sent it in.

        Real clients are all over the place: ``Authorization: Bearer k``,
        bare ``Authorization: k``, ``x-api-key``, or a query parameter — and
        some paste a key with stray whitespace/quotes. Accept all of them so a
        client is never rejected for cosmetics.
        """
        from urllib.parse import parse_qs, urlparse as _urlparse

        raw = (self.headers.get("Authorization") or "").strip()
        if raw.lower().startswith("basic "):
            # 反代层（nginx auth_basic）的凭证，不是本网关的 key；
            # 不跳过它会把 Basic 串当 key 去比，导致 x-api-key 永远轮不到
            raw = ""
        if raw:
            if raw.lower().startswith("bearer "):
                return raw[7:].strip(), "authorization:bearer"
            if raw.lower().startswith("token "):
                return raw[6:].strip(), "authorization:token"
            return raw, "authorization:raw"
        for header in ("x-api-key", "api-key", "apikey", "x-goog-api-key"):
            value = (self.headers.get(header) or "").strip()
            if value:
                return value, f"header:{header}"
        query = parse_qs(_urlparse(self.path).query)
        for name in ("api_key", "apikey", "key", "access_token"):
            if query.get(name):
                return query[name][0].strip(), f"query:{name}"
        return "", "none"

    @staticmethod
    def _mask(value: str) -> str:
        if not value:
            return "(empty)"
        if len(value) <= 12:
            return value[:4] + "…"
        return f"{value[:8]}…{value[-4:]}(len={len(value)})"

    def _authorized(self) -> bool:
        path = self.path.split("?", 1)[0]
        keys = self.gateway.cfg.api_keys
        panel_pw = str(self.gateway.cfg.get("panel_password") or "")
        # 登录端点自身豁免（它就是拿凭证的地方）
        if path == "/api/panel/login":
            return True
        if not keys and not panel_pw:
            return True
        token, source = self._presented_key()
        token = token.strip().strip('"').strip("'")
        if token and any(_secret_equal(token, k) for k in keys):
            return True
        # 面板路径：面板密码（登录成功后前端持有的管理令牌）也可作为凭证
        if path.startswith("/api/panel/") and panel_pw:
            if _secret_equal(token, panel_pw):
                return True
        if path.startswith("/api/panel/"):
            self.gateway.log(f"[auth] 面板拒绝 {self.command} {self.path}")
            self._error(401, "请先登录面板 / panel login required",
                        "panel_auth_required")
            return False
        # never log the secret itself — just enough to see what arrived
        self.gateway.log(f"[auth] 拒绝 {self.command} {self.path} ← {source} "
                         f"token={self._mask(token)}")
        self._error(401, "无效的 API Key / invalid API key", "authentication_error")
        return False

    # --------------------------------------------- 面板登录（密码 → api key）

    _login_fails: Dict[str, List[float]] = {}

    def _panel_login(self, payload: Dict[str, Any]) -> None:
        """面板密码登录：成功返回 api_key（即面板管理令牌）。带简单防爆破。

        ``payload`` 由 ``_panel_api`` 解析后传入——这里**不能**再调
        ``_read_json()``：``_body_read`` 标志会让第二次读拿到空 body，
        密码恒为空、永远「密码错误」（实测踩过）。
        """
        import time as _t
        pw = str((payload or {}).get("password") or "")
        panel_pw = str(self.gateway.cfg.get("panel_password") or "")
        ip = self.client_address[0]
        now = _t.time()
        # 防爆破：同 IP 10 分钟内最多 8 次失败
        fails = [t for t in self._login_fails.get(ip, []) if now - t < 600]
        if len(fails) >= 8:
            self._error(429, "尝试过多，请 10 分钟后再试", "rate_limited")
            return
        if not panel_pw:
            self._error(404, "未启用面板登录（panel_password 未设置）",
                        "no_panel_auth")
            return
        if not pw or not _secret_equal(pw, panel_pw):
            fails.append(now)
            self._login_fails[ip] = fails
            self.gateway.log(f"[auth] 面板登录失败 {ip}（{len(fails)}/8）")
            self._error(401, "密码错误", "authentication_error")
            return
        self._login_fails.pop(ip, None)
        keys = self.gateway.cfg.api_keys
        self._json(200, {"ok": True, "api_key": (keys[0] if keys else ""),
                         "auth_required": bool(keys)})

    # ------------------------------------------------------------ routing

    def do_OPTIONS(self):                             # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):                                # noqa: N802
        self.do_GET()

    def handle_one_request(self):
        """每个请求进来都绑一个 8 位 request_id。

        日志里会出现 ``[req:xxxxxxxx]``，错误响应里回传同一个 ID ——
        客户端贴过来的报错能直接对上网关日志里那几行。
        """
        rid = uuid.uuid4().hex[:8]
        self._req_id = rid
        try:
            self.gateway.log.bind(request_id=rid)
        except Exception:                               # noqa: BLE001
            pass
        try:
            super().handle_one_request()
        finally:
            try:
                self.gateway.log.unbind("request_id")
            except Exception:                           # noqa: BLE001
                pass

    def do_GET(self):                                 # noqa: N802
        path = self._path()
        if path in ("/v1/health", "/health", "/healthz", "/v1/healthz"):
            return self._health()
        if path == "/panel/app.js":
            return self._panel_js()
        if path == "/panel/login-link":
            return self._login_link_page()
        if path in ("/panel", "/", "/index.html"):
            return self._panel_page()
        if not self._authorized():
            return
        try:
            if path == "/v1/models":
                return self._models()
            if path == "/v1/points":
                return self._points()
            if path in ("/v1/admin/accounts", "/admin/accounts"):
                return self._accounts()
            if path == "/api/panel/state":
                refresh = "refresh=1" in (self.path or "")
                return self._json(200, self.gateway.panel.state(refresh=refresh))
            if path == "/api/panel/logs":
                lines = self._query_int("lines", 200)
                return self._json(200, self.gateway.panel.logs(lines))
            if path == "/api/panel/usage":
                limit = self._query_int("limit", 100)
                from urllib.parse import parse_qs as _pqs, urlparse as _pu
                upstream = (_pqs(_pu(self.path).query).get("upstream")
                            or ["0"])[0] in ("1", "true")
                return self._json(200, self.gateway.panel.usage(
                    limit=limit, upstream=upstream))
            if path == "/api/panel/apikey":
                # 只给已通过 nginx Basic Auth 的管理员看（反代注入 X-Panel-Auth）
                if not (self.headers.get("X-Panel-Auth") or "").strip():
                    return self._error(401, "仅限面板认证来源 / panel auth required",
                                       "authentication_error")
                keys = self.gateway.cfg.api_keys
                return self._json(200, {"ok": True,
                                        "api_key": (keys[0] if keys else "")})
            if path == "/api/panel/points":
                from urllib.parse import parse_qs as _pqs, urlparse as _pu
                refresh = (_pqs(_pu(self.path).query).get("refresh")
                           or ["0"])[0] in ("1", "true")
                return self._json(200, self.gateway.panel.points(refresh=refresh))
            if path == "/api/panel/models":
                return self._json(200, self.gateway.panel.models_view())
            if path == "/api/panel/tasks":
                return self._json(200, self.gateway.panel.platform_tasks())
            if path == "/api/panel/jobs":
                return self._json(200, {"ok": True,
                                        "jobs": self.gateway.pool.jobs_snapshot()})
            if path == "/api/panel/login/poll":
                state = ""
                from urllib.parse import parse_qs, urlparse as _u
                state = (parse_qs(_u(self.path).query).get("state") or [""])[0]
                return self._json(200, self.gateway.panel.login_poll(state))
            if path == "/api/panel/proxies":
                return self._json(200, self.gateway.panel.proxies())
            if path == "/api/panel/config":
                return self._json(200, {"ok": True,
                                        "config": self.gateway.cfg.public_view(),
                                        "restart_keys": list(
                                            self.gateway.cfg.RESTART_KEYS)})
            if path == "/favicon.ico":
                return self._error(404, "no favicon")
            return self._error(404, f"未知路径 / unknown path: {self.path}")
        except PoolError as exc:
            return self._error(503, str(exc), "account_pool_error")
        except Exception as exc:                        # noqa: BLE001
            self.gateway.log(f"[error] GET {self.path.split('?', 1)[0]}: {exc}\n{traceback.format_exc()}")
            return self._error(502, f"上游调用失败 / upstream failure: {exc}", "upstream_error")

    def do_POST(self):                                # noqa: N802
        path = self._path()
        if not self._authorized():
            return
        try:
            if path == "/v1/chat/completions":
                return self._chat()
            if path == "/v1/messages":
                return self._messages()
            if path == "/v1/embeddings":
                return self._passthrough("embeddings")
            if path == "/v1/images/generations":
                return self._passthrough("images/generations")
            if path == "/v1/responses":
                return self._responses()
            if path in ("/v1/admin/accounts/reload", "/admin/accounts/reload"):
                self.gateway.pool.load()
                self.gateway.refresh_models()
                return self._json(200, self.gateway.pool.snapshot())
            if path == "/api/panel/config":
                return self._config_patch()
            if path.startswith("/api/panel/"):
                return self._panel_api(path)
            return self._error(404, f"未知路径 / unknown path: {self.path}")
        except ValueError as exc:
            return self._error(400, str(exc))
        except PoolError as exc:
            return self._error(400, str(exc), "account_pool_error")
        except Exception as exc:                        # noqa: BLE001
            self.gateway.log(f"[error] POST {self.path.split('?', 1)[0]}: {exc}\n{traceback.format_exc()}")
            try:
                return self._error(502, f"上游调用失败 / upstream failure: {exc}",
                                   "upstream_error")
            except Exception:                           # noqa: BLE001
                return

    # ------------------------------------------------------------- panel

    def _panel_page(self) -> None:
        body = self.gateway.panel.html()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in _security_headers(self.gateway.cfg).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _login_link_page(self) -> None:
        """登录链接的落地页（微信扫码 / 手机号+密码，完成后自动回调面板）。"""
        body = self.gateway.panel.login_link_page()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in _security_headers(self.gateway.cfg).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _panel_js(self) -> None:
        body = self.gateway.panel.js()
        self.send_response(200)
        self.send_header("Content-Type", "application/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in _security_headers(self.gateway.cfg).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _panel_api(self, path: str) -> None:
        payload = self._read_json()
        panel = self.gateway.panel
        handlers = {
            "/api/panel/accounts": panel.add_account,
            "/api/panel/accounts/update": panel.update_account,
            "/api/panel/accounts/remove": panel.remove_account,
            "/api/panel/accounts/renew": panel.renew_account,
            "/api/panel/accounts/test": panel.test_account,
            "/api/panel/accounts/identity": panel.identity,
            "/api/panel/accounts/proxy": panel.set_proxy,
            "/api/panel/refresh": lambda _p: panel.refresh(_p),
            "/api/panel/jobs/run": lambda p: panel.run_job(p),
            "/api/panel/usage/clear": lambda _p: panel.clear_usage(),
            "/api/panel/login/start": panel.login_start,
            "/api/panel/login/send": panel.login_send,
            "/api/panel/login/submit": panel.login_submit,
            "/api/panel/apikey": panel.apikey_view,
            "/api/panel/checkin": panel.checkin,
            "/api/panel/tasks": panel.platform_tasks,
            "/api/panel/redeem": panel.redeem,
            "/api/panel/invite": panel.bind_invite,
            "/api/panel/login/wechat/start": panel.login_wechat_start,
            "/api/panel/login/wechat/qr/start": panel.login_wechat_qr_start,
            "/api/panel/login/wechat/qr/poll": panel.login_wechat_qr_poll,
            "/api/panel/login/wechat/browser": panel.login_wechat_browser,
            "/api/panel/login/wechat/cancel": panel.login_wechat_cancel,
            "/api/panel/login/wechat/complete": panel.login_wechat_complete,
            "/api/panel/login/wechat/bind/send": panel.login_wechat_bind_send,
            "/api/panel/login/wechat/bind/submit": panel.login_wechat_bind_submit,
        }
        if path == "/api/panel/login":
            return self._panel_login(payload)
        handler = handlers.get(path)
        if handler is None:
            return self._error(404, f"未知面板接口 / unknown panel endpoint: {path}")
        result = handler(payload)
        if not isinstance(result, dict):
            result = {"ok": True, "result": result}
        return self._json(200, result)

    # ------------------------------------------------------ simple routes

    def _health(self) -> None:
        gw = self.gateway
        accounts = gw.pool.accounts
        return self._json(200, {
            "status": "ok" if gw.pool.usable() else "degraded",
            "healthy": len(gw.pool.usable()),
            "total": len(accounts),
            "service": "loomy2api",
            "name": "loomy2api",
            "upstream": gw.cfg["upstream"],
            "accounts": len(accounts),
            "usable_accounts": len(gw.pool.usable()),
            "models": len(gw.catalogue()),
            "auth_required": bool(gw.cfg.api_keys),
            "strategy": gw.cfg.get("strategy"),
            "sticky": gw.pool.sticky.snapshot(),
            "inflight": gw.pool.inflight.snapshot(),
            "panel": f"http://{gw.cfg['host']}:{gw.cfg['port']}/panel",
        })

    def _config_patch(self) -> None:
        """在线改配置（深合并 + 原子写 + 热生效）。"""
        gw = self.gateway
        payload = self._read_json()
        updates = payload.get("config") if isinstance(payload, dict) else None
        if not isinstance(updates, dict):
            return self._error(400, "缺少 config 对象 / missing config object")
        try:
            restart = gw.cfg.patch(updates)
        except ValueError as exc:
            return self._error(400, str(exc))
        # 池参数改了要重建选号/粘性组件
        gw.pool.apply_config()
        gw.log(f"[panel] 配置已更新（{', '.join(updates) or '空补丁'}）"
               + (f"；需重启：{', '.join(restart)}" if restart else "；全部热生效"))
        return self._json(200, {"ok": True, "restart_required": restart,
                                "config": gw.cfg.public_view()})

    def _models(self) -> None:
        gw = self.gateway
        catalogue = gw.catalogue()
        if not catalogue:
            gw.refresh_models()
            catalogue = gw.catalogue()
        return self._json(200, {"object": "list", "data": list(catalogue)})

    def _points(self) -> None:
        gw = self.gateway
        out = []
        for acc in gw.pool.accounts:
            gw.pool.refresh_quota(acc)
            out.append({
                "name": acc.name,
                "userid": acc.userid,
                "available": acc.available,
                "balance": acc.balance,
                "daily_balance": acc.daily_balance,
                "requests": acc.requests,
                "points_used": acc.points_used,
            })
        gw.pool.save()
        # the same account can appear twice (own session + imported client
        # session) — count its quota only once
        seen: Dict[str, int] = {}
        for item in out:
            key = item["userid"] or item["name"]
            if isinstance(item["available"], int):
                seen[key] = max(seen.get(key, 0), item["available"])
        return self._json(200, {
            "total_available": sum(seen.values()),
            "unique_accounts": len(seen),
            "accounts": out,
        })

    def _accounts(self) -> None:
        return self._json(200, self.gateway.pool.snapshot())

    # ------------------------------------------------------- passthroughs

    def _passthrough(self, suffix: str) -> None:
        gw = self.gateway
        raw = self._read_body()
        acc = gw.pool.acquire()
        t0 = time.time()
        status, headers, data = gw.models_client.call(
            acc.session, suffix, json.loads(raw.decode("utf-8")) if raw else {},
            # 生图是单次回包、生成期间零字节流动，空闲超时不适用；
            # 保持长时限显式传入，不跟随聊天路径的 120s 默认。
            timeout=float(gw.cfg.get("timeout") or 3600))
        # 记账：生图一次扣上百积分，之前完全不进台账，「用量」页自然是错的。
        # points 在响应**顶层**（images/generations 无 usage 对象，实测）。
        try:
            body = json.loads(data.decode("utf-8", "replace"))
        except ValueError:
            body = {}
        points = body.get("points_consumed") if isinstance(body, dict) else None
        if points is None and isinstance(body, dict):
            points = (body.get("usage") or {}).get("points_consumed")
        try:
            req_model = str((json.loads(raw.decode("utf-8")) if raw else {})
                            .get("model") or "")
        except ValueError:
            req_model = ""
        if status >= 400:
            # 带上 model：404（模型不存在）才能落进模型级冷却分支，
            # 不至于把唯一账号打进 60s 短冷却。
            gw.pool.report_failure(acc, status,
                                   data[:200].decode("utf-8", "replace"),
                                   model=req_model)
        else:
            gw.pool.report_success(acc)
        gw.usage.record(account=acc.name, model=req_model or suffix,
            status=status, usage={} if points is None
            else {"points_consumed": int(points or 0)},
            latency=time.time() - t0, kind="image" if "images" in suffix else "passthrough",
            proxy=acc.proxy or "")
        try:
            self.send_response(status)
            self.send_header("Content-Type",
                             headers.get("Content-Type", "application/json"))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError,
                ConnectionAbortedError, TimeoutError):
            self.close_connection = True

    # ---------------------------------------------------------- chat (core)

    def _chat_stream_to_json(self, req: Dict[str, Any], extra: Dict[str, str],
                             model: str, skey: Optional[str] = None,
                             cancel: Optional[threading.Event] = None,
                             requested: str = "") -> Tuple[int, bytes]:
        """非流式长任务 → **用流式调上游** → 聚合回 OpenAI 非流式 JSON。

        实测：上游对「长时间无响应」的非流式请求会在 ~60s 返回 504
        （8000 tok 任务 62s 即 http=504，日志实锤），但同一个模型的流式
        调用能跑几分钟（32000 tok / 212s 成功）。所以把非流式长任务转成
        流式取数，边收 SSE 边聚合，最后拼回非流式格式返回 —— 客户端
        无感，长任务不再被上游 504 掐断。
        """
        gw = self.gateway
        sreq = dict(req)
        sreq["stream"] = True
        tried: list = []
        last: Tuple[int, bytes] = (0, b"")
        rate_hits = 0
        for _ in range(int(gw.cfg.get("max_retries") or 0) + 1):
            if cancel is not None and cancel.is_set():
                return last                             # 客户端已走，不换号重试
            try:
                acc = gw.pool.acquire(exclude=tried, model=model,
                                      session_key_value=skey)
            except PoolError as exc:
                gw.log(f"[warn] {exc}")
                break
            tried.append(acc.name)
            started = time.time()
            conn = resp = None
            first_chunk = b""
            idle = float(gw.cfg.get("stream_idle_timeout") or 120)
            open_budget = _open_budget(
                _estimate_tokens(sreq.get("messages") or [],
                                 sreq.get("tools")), gw.cfg)
            try:
                # 两段式打开（与直通流式路同款）：等头预算按 prompt 缩放
                # （_open_budget，2026-12-15 实锤固定 20s 把大 prompt 全
                # 砍成 504）；首块耐心等满 idle——外层 keepalive 线程在
                # 给客户端喂空白块，慢 prefill 合法。
                conn, resp = gw.models_client.stream_open(
                    acc.session, "chat/completions", sreq, extra,
                    proxy=acc.proxy or None,
                    timeout=idle, first_timeout=open_budget,
                    write_timeout=min(open_budget, 60.0))
            except Exception as exc:                    # noqa: BLE001
                gw.pool.release(acc)
                gw.log(f"[call] {acc.name} {model} 长任务流式连接异常：{exc} → 换账号重试")
                gw.pool.report_failure(acc, 504, str(exc), model=model,
                                       network=True)
                last = (504, str(exc).encode("utf-8"))
                continue
            if resp.status != 200:
                data = resp.read()
                conn.close()
                gw.pool.release(acc)
                last = (resp.status, data)
                reason = data[:200].decode("utf-8", "replace")
                gw.usage.record(account=acc.name, model=model, status=resp.status,
                                latency=time.time() - started, kind="chat",
                                error=reason, proxy=acc.proxy)
                gw.pool.report_failure(acc, resp.status, reason, model=model)
                if resp.status == 429:
                    rate_hits += 1
                    if not _rate_backoff(gw, acc.name, model, rate_hits):
                        break
                continue
            # 首块：耐心读满 idle（外层 keepalive 在顶客户端），超时/空流
            # 按上游失败 failover 换账号。
            gw.models_client.set_stream_timeout(conn, idle, resp)
            try:
                first_chunk = resp.read(4096)
            except (TimeoutError, ConnectionError, OSError) as exc:
                gw.pool.release(acc)
                gw.log(f"[call] {acc.name} {model} 长任务流式首字节超时：{exc} → 换账号重试")
                gw.pool.report_failure(acc, 504, str(exc), model=model)
                last = (504, str(exc).encode("utf-8"))
                continue
            if not first_chunk:
                gw.pool.release(acc)
                gw.log(f"[call] {acc.name} {model} 长任务流式上游空流 → 换账号重试")
                gw.pool.report_failure(acc, 504, "upstream empty stream", model=model)
                last = (504, b"upstream empty stream")
                continue

            content_parts: list = []
            reason_parts: list = []
            tools: Dict[int, Dict[str, str]] = {}
            finish = ""
            usage: Dict[str, Any] = {}
            rid = ""
            model_out = ""
            created = int(time.time())
            # 首块已在上面耐心读出来了，先喂进 buffer，别丢
            buffer = first_chunk
            stream_eof = False  # 只有读到 EOF 才算干净，finally 据此决定回池还是关闭
            try:
                while True:
                    if cancel is not None and cancel.is_set():
                        return last                     # 客户端已走，停掉聚合
                    # 先处理 buffer 里已有的完整行——首块探测读出来的那块
                    # 也在这里处理，否则流一 EOF 就丢了（旧循环是“读完再
                    # 处理”，首块在循环外读出来后必须先处理一次）。
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        line = line.strip()
                        if not line.startswith(b"data:"):
                            continue
                        payload = line[5:].strip()
                        if payload == b"[DONE]":
                            continue
                        try:
                            j = json.loads(payload.decode("utf-8"))
                        except Exception:               # noqa: BLE001
                            continue
                        if j.get("id"):
                            rid = j["id"]
                        if j.get("created"):
                            created = j["created"]
                        if j.get("model"):
                            # 上游对不认识的模型会静默回落 —— 以回包为准，
                            # 否则客户端/面板会误以为用的是请求里那个模型
                            model_out = j["model"]
                        if j.get("usage"):
                            usage = j["usage"]
                        ch = (j.get("choices") or [{}])[0]
                        if ch.get("finish_reason"):
                            finish = ch["finish_reason"]
                        d = ch.get("delta") or {}
                        if d.get("content"):
                            content_parts.append(d["content"])
                        if d.get("reasoning_content"):
                            reason_parts.append(d["reasoning_content"])
                        for tc in (d.get("tool_calls") or []):
                            idx = tc.get("index", 0)
                            slot = tools.setdefault(idx, {"name": "", "args": ""})
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["name"] += fn["name"]
                            if fn.get("arguments"):
                                slot["args"] += fn["arguments"]
                    chunk = resp.read(4096)
                    if not chunk:
                        stream_eof = True
                        break
                    buffer += chunk
            except (TimeoutError, ConnectionError, OSError) as exc:
                if cancel is not None and cancel.is_set():
                    return last                         # 客户端已走，不换号重试
                # 上游流中断/单次 read 超时（stream_idle_timeout）：之前这里
                # 没有 except，异常直接炸到外层 502 整单失败不换账号。
                # 现在记 504 → continue failover 换账号重新聚合。
                gw.log(f"[call] {acc.name} {model} 长任务流中断/超时：{exc} → 换账号重试")
                last = (504, json.dumps({"error": {
                    "message": f"上游流中断/超时（已换账号重试）: {exc}",
                    "type": "upstream_error", "code": 504}},
                    ensure_ascii=False).encode("utf-8"))
                continue
            finally:
                gw.pool.release(acc)
                try:
                    gw.models_client.release_stream(
                        conn, resp, "chat/completions",
                        acc.proxy or None, stream_eof)
                except Exception:                       # noqa: BLE001
                    pass
            elapsed = time.time() - started
            content = "".join(content_parts)
            reasoning = "".join(reason_parts)
            msg: Dict[str, Any] = {"role": "assistant", "content": content}
            if reasoning:
                msg["reasoning_content"] = reasoning
            if tools:
                msg["tool_calls"] = [
                    {"id": "call_%d" % i, "type": "function",
                     "function": {"name": t["name"], "arguments": t["args"]}}
                    for i, t in sorted(tools.items())]
                if not content:
                    msg["content"] = None
            obj = {"id": rid or ("chatcmpl-" + uuid.uuid4().hex[:12]),
                   "object": "chat.completion", "created": created,
                   # 回包 model 以 display_model 为准：上游按请求服务时报对外 id，
                   # 上游静默回落时如实报被服务的模型（不要拿请求名盖住回落）。
                   "model": gw.display_model(requested, model_out),
                   "choices": [{"index": 0, "message": msg, "logprobs": None,
                                "finish_reason": finish or "stop"}],
                   "usage": usage}
            gw.pool.report_success(acc, usage, model=model)
            gw.usage.record(account=acc.name, model=model, status=200, usage=usage,
                            latency=elapsed, kind="chat", proxy=acc.proxy)
            gw.log(f"[call] {acc.name} {model} {elapsed:.1f}s http=200 流式聚合 "
                   f"{human_usage(usage)}{_rate(usage, elapsed)}")
            return (200, json.dumps(obj, ensure_ascii=False).encode("utf-8"))
        return last

    # ------------------------------------------------- Responses API 兼容层

    def _responses(self) -> None:
        """OpenAI Responses API（``/v1/responses``）最小兼容层。

        上游只有 chat/completions；这里把 Responses 请求转成 chat 请求调
        上游，再把结果包回 Responses 形状（非流式直接回 JSON；流式走
        ``_responses_stream`` 真流式下发，首帧一到就发，不再整条等完
        才回放）。之前该路径直接 404，带 key 的客户端（如 Codex CLI）
        每打一次就是一条 WARN + 404。
        """
        gw = self.gateway
        req = self._read_json()
        requested_raw = req.get("model")
        model = gw.resolve_model(requested_raw)

        messages: list = []
        instr = req.get("instructions")
        if isinstance(instr, str) and instr.strip():
            messages.append({"role": "system", "content": instr})
        inp = req.get("input")
        if isinstance(inp, str):
            messages.append({"role": "user", "content": inp})
        elif isinstance(inp, list):
            for item in inp:
                if not isinstance(item, dict):
                    continue
                itype = item.get("type") or ("message" if item.get("role") else "")
                if itype in ("", "message"):
                    content = item.get("content")
                    if isinstance(content, list):
                        content = "".join(
                            p.get("text", "") for p in content
                            if isinstance(p, dict) and isinstance(p.get("text"), str))
                    if content is None:
                        content = ""
                    messages.append({"role": item.get("role") or "user",
                                     "content": content})
                elif itype == "function_call":
                    _args = item.get("arguments") or ""
                    if not isinstance(_args, str):
                        _args = json.dumps(_args, ensure_ascii=False)
                    messages.append({"role": "assistant", "content": None,
                                     "tool_calls": [{"id": item.get("call_id") or "",
                                                     "type": "function",
                                                     "function": {"name": item.get("name") or "",
                                                                    "arguments": _args}}]})
                elif itype == "function_call_output":
                    _out = item.get("output") or ""
                    if isinstance(_out, list):
                        _out = "".join(
                            (part.get("text") or "") if isinstance(part, dict) else str(part)
                            for part in _out)
                    messages.append({"role": "tool",
                                     "tool_call_id": item.get("call_id") or "",
                                     "content": str(_out)})
        if not messages:
            return self._error(400, "input 不能为空 / input required",
                               "invalid_request_error")
        chat_req: Dict[str, Any] = {"model": model, "messages": messages}
        chat_req["max_tokens"] = gw.max_output_tokens(model)
        for key in ("temperature", "top_p"):
            if req.get(key) is not None:
                chat_req[key] = req[key]
        # Responses tools were previously dropped entirely: the upstream
        # then reasoned "no tools defined" and never emitted tool_calls.
        # Responses function tools are flat (name/description/parameters),
        # chat tools are nested under "function".
        _chat_tools = []
        for _t in (req.get("tools") or []):
            if not isinstance(_t, dict):
                continue
            if _t.get("type") not in (None, "function"):
                continue  # built-in tools (web_search etc) have no chat form
            _fn = _t.get("function") or _t
            if not _fn.get("name"):
                continue
            _chat_tools.append({"type": "function",
                                "function": {"name": _fn.get("name"),
                                             "description": _fn.get("description") or "",
                                             "parameters": _fn.get("parameters") or
                                             {"type": "object", "properties": {}}}})
        if _chat_tools:
            chat_req["tools"] = _chat_tools
        _tc = req.get("tool_choice")
        if isinstance(_tc, str):
            chat_req["tool_choice"] = _tc
        elif isinstance(_tc, dict):
            if _tc.get("type") == "function" and _tc.get("name"):
                chat_req["tool_choice"] = {"type": "function",
                                           "function": {"name": _tc.get("name")}}
            elif _tc.get("type") in ("auto", "required", "none"):
                chat_req["tool_choice"] = _tc["type"]
        if req.get("parallel_tool_calls") is not None:
            chat_req["parallel_tool_calls"] = req["parallel_tool_calls"]
        _reasoning = req.get("reasoning")
        if isinstance(_reasoning, dict) and _reasoning.get("effort"):
            chat_req["reasoning_effort"] = _reasoning["effort"]
        elif req.get("reasoning_effort"):
            chat_req["reasoning_effort"] = req["reasoning_effort"]

        self._maybe_compress(chat_req, model)
        if req.get("stream"):
            return self._responses_stream(chat_req, model, requested_raw)
        status, data = self._chat_upstream(chat_req, model, tag="responses")
        if status != 200:
            try:
                body = json.loads(data.decode("utf-8"))
            except Exception:                       # noqa: BLE001
                body = {"error": {"message":
                                  data[:500].decode("utf-8", "replace"),
                                  "type": "upstream_error", "code": status}}
            return self._json(status, body)
        try:
            obj = json.loads(data.decode("utf-8"))
        except Exception:                           # noqa: BLE001
            return self._error(502, "上游返回非 JSON / upstream non-JSON",
                               "upstream_error")
        resp = self._responses_from_chat(
            obj, gw.display_model(requested_raw, obj.get("model") or ""))

        return self._json(200, resp)

    def _responses_stream(self, chat_req: Dict[str, Any], model: str,
                          requested: str = "") -> None:
        """Responses 流式：上游 chat SSE 到一块，立刻翻成 Responses 事件发一块。

        真流式，不再等整条聚合完才回放（旧的伪流式在长任务里让客户端
        全程零字节，直到最后才爆发——和 chat 直通路 2026-12-06 的
        119s 零字节 502 同款）。打开方式与 ``_chat_stream`` 一致：
        响应头 20s 内不到就换账号；200 一到发 ``response.created``，
        首块用心跳等满 120s；思考增量发 ``reasoning_summary_text.delta``，
        正文增量发 ``output_text.delta``，最后发 ``response.completed``。
        工具调用增量先攒着，结束前一次性发 function_call 事件（上游
        发工具调用时本就是整块给的）。
        """
        gw = self.gateway
        sreq = dict(chat_req)
        sreq["stream"] = True
        tried: list = []
        conn = resp = None
        acc = None
        started = time.time()
        first_chunk_at = None
        idle = float(gw.cfg.get("stream_idle_timeout") or 120)
        open_budget = _open_budget(
            _estimate_tokens(chat_req.get("messages") or [],
                             chat_req.get("tools")), gw.cfg)
        ping_interval = float(gw.cfg.get("stream_ping_interval") or 15)
        for _ in range(int(gw.cfg.get("max_retries") or 0) + 1):
            try:
                acc = gw.pool.acquire(exclude=tried, model=model)
            except PoolError as exc:
                gw.log(f"[warn] {exc}")
                break
            tried.append(acc.name)
            try:
                conn, resp = gw.models_client.stream_open(
                    acc.session, "chat/completions", sreq, None,
                    proxy=acc.proxy or None,
                    timeout=idle, first_timeout=open_budget,
                    write_timeout=min(open_budget, 60.0))
            except Exception as exc:                    # noqa: BLE001
                gw.pool.release(acc)
                gw.log(f"[responses] {acc.name} {model} stream 连接异常：{exc} → 换账号重试")
                gw.usage.record(account=acc.name, model=model, status=504,
                                kind="responses", error=str(exc), stream=True,
                                proxy=acc.proxy)
                gw.pool.report_failure(acc, 504, str(exc), model=model,
                                       network=True)
                conn = resp = None
                continue
            if resp.status == 200:
                break
            data = resp.read()
            conn.close()
            reason = data[:200].decode("utf-8", "replace")
            gw.pool.release(acc)
            gw.pool.report_failure(acc, resp.status, reason, model=model)
            if resp.status in self.ACCOUNT_FAULT:
                gw.log(f"[responses] {acc.name} {model} stream http={resp.status}"
                       f" → 账号问题，换账号重试")
            else:
                gw.log(f"[responses] {acc.name} {model} stream http={resp.status}"
                       f" → 上游异常，换账号重试（不冷却该账号）")
            conn = resp = None
        if resp is None:
            return self._json(502, {"error": {
                "message": "所有账号都失败了 / all accounts failed",
                "type": "upstream_error", "code": 502}})
        if resp.status != 200:
            data = resp.read()
            conn.close()
            gw.pool.release(acc)
            try:
                return self._json(resp.status, json.loads(data.decode("utf-8")))
            except Exception:                           # noqa: BLE001
                return self._error(resp.status, data[:500].decode("utf-8", "replace"),
                                   "upstream_error")

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True

        seq = [0]

        def _evt(name: str, payload: dict) -> bool:
            # Codex 的 Responses SSE 解析器从 data JSON 的顶层 ``type``
            # 识别事件，不能只依赖 ``event:`` 行。这里统一覆盖调用方传入的
            # 内部 item/content type，避免 output_text 之类错误值漏到协议层。
            payload = dict(payload)
            payload["type"] = name
            try:
                self.wfile.write(
                    f"event: {name}\ndata: ".encode("utf-8")
                    + json.dumps(payload, ensure_ascii=False).encode("utf-8")
                    + b"\n\n")
                self.wfile.flush()
                seq[0] += 1
                return True
            except (BrokenPipeError, ConnectionResetError,
                    ConnectionAbortedError, TimeoutError):
                self.close_connection = True
                return False

        resp_obj: Dict[str, Any] = {
            "id": "resp_" + uuid.uuid4().hex[:24], "object": "response",
            "created_at": int(time.time()), "status": "in_progress",
            "model": gw.outward_model_id(requested), "output": [],
            "output_text": "", "error": None, "incomplete_details": None,
            "usage": {"input_tokens": 0, "output_tokens": 0,
                      "total_tokens": 0,
                      "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}},
        }
        if not _evt("response.created", {"response": resp_obj,
                                         "sequence_number": seq[0]}):
            gw.pool.release(acc)
            try:
                conn.close()
            except Exception:                           # noqa: BLE001
                pass
            return

        content_parts: list = []
        reason_parts: list = []
        tools: Dict[int, Dict[str, str]] = {}
        finish = ""
        usage: Dict[str, Any] = {}
        rid = ""
        model_out = ""
        created = int(time.time())
        reason_id = "rs_" + uuid.uuid4().hex[:24]
        msg_id = "msg_" + uuid.uuid4().hex[:24]
        reason_open = False
        reason_out_index = 0
        msg_open = False
        msg_out_index = 0  # _feed 里按思考是否先开动态定（0 或 1）

        def _feed(obj: Dict[str, Any]) -> bool:
            """处理一个上游 chat chunk，增量发 Responses 事件。"""
            nonlocal finish, rid, model_out, created, reason_open, msg_open, msg_out_index
            if obj.get("id"):
                rid = obj["id"]
            if obj.get("created"):
                created = obj["created"]
            if obj.get("model"):
                model_out = obj["model"]
            if obj.get("usage"):
                usage.update(obj["usage"])
            ch = (obj.get("choices") or [{}])[0]
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
            d = ch.get("delta") or {}
            if d.get("reasoning_content"):
                if not reason_open:
                    reason_open = True
                    if not _evt("response.output_item.added", {
                            "output_index": reason_out_index,
                            "item": {"type": "reasoning", "id": reason_id,
                                     "summary": []},
                            "sequence_number": seq[0]}):
                        return False
                    if not _evt("response.reasoning_summary_part.added", {
                            "item_id": reason_id,
                            "output_index": reason_out_index,
                            "summary_index": 0,
                            "part": {"type": "summary_text", "text": ""},
                            "sequence_number": seq[0]}):
                        return False
                reason_parts.append(d["reasoning_content"])
                if not _evt("response.reasoning_summary_text.delta", {
                        "item_id": reason_id,
                        "output_index": reason_out_index,
                        "summary_index": 0,
                        "delta": d["reasoning_content"],
                        "sequence_number": seq[0]}):
                    return False
            if d.get("content"):
                if not msg_open:
                    msg_open = True
                    # 思考先开时消息排第 1，否则消息就是第 0 项。
                    msg_out_index = 1 if reason_open else 0
                    if not _evt("response.output_item.added", {
                            "output_index": msg_out_index,
                            "item": {"type": "message", "id": msg_id,
                                     "status": "in_progress", "role": "assistant",
                                     "content": []},
                            "sequence_number": seq[0]}):
                        return False
                content_parts.append(d["content"])
                if not _evt("response.output_text.delta", {
                        "text": d["content"],
                        "item_id": msg_id, "output_index": msg_out_index,
                        "content_index": 0, "sequence_number": seq[0]}):
                    return False
            for tc in (d.get("tool_calls") or []):
                idx = tc.get("index", 0)
                slot = tools.setdefault(idx, {"name": "", "args": ""})
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] += fn["name"]
                if fn.get("arguments"):
                    slot["args"] += fn["arguments"]
            return True

        buffer = b""
        stream_eof = False
        try:
            try:
                first_chunk = self._read_stream_chunk(conn, resp, idle, ping_interval)
            except TimeoutError as exc:
                gw.log(f"[responses] {acc.name} {model} stream 首字节超时：{exc}")
                gw.usage.record(account=acc.name, model=model, status=0,
                                latency=time.time() - started, kind="responses",
                                error=str(exc), stream=True, proxy=acc.proxy)
                _evt("error", {"type": "error",
                               "message": f"上游首字节超时：{exc}"})
                return
            if not first_chunk:
                gw.log(f"[responses] {acc.name} {model} stream 上游空流")
                _evt("error", {"type": "error",
                               "message": "上游空流 / upstream stream ended without content"})
                return
            first_chunk_at = time.time()
            buffer = first_chunk
            while True:
                if self._client_gone():
                    gw.log(f"[responses] {acc.name} {model} client disconnected")
                    return
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    line = line.strip()
                    if not line.startswith(b"data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == b"[DONE]":
                        continue
                    try:
                        obj = json.loads(payload.decode("utf-8"))
                    except Exception:                   # noqa: BLE001
                        continue
                    if not _feed(obj):
                        gw.log(f"[responses] {acc.name} {model} client disconnected")
                        return
                chunk = self._read_stream_chunk(conn, resp, idle, ping_interval)
                if not chunk:
                    stream_eof = True
                    break
                buffer += chunk
            # 收尾：先把攒着的工具调用发出去，再按顺序关各项、发 completed。
            # 工具调用的 output_index 从已开项之后接着排（思考 0、消息 1，
            # 或无思考时消息 0），不与消息撞号。
            if reason_open:
                _evt("response.reasoning_summary_text.done", {
                    "item_id": reason_id, "output_index": reason_out_index,
                    "summary_index": 0, "text": "".join(reason_parts),
                    "sequence_number": seq[0]})
                _evt("response.output_item.done", {
                    "output_index": reason_out_index,
                    "item": {"type": "reasoning", "id": reason_id,
                             "summary": [{"type": "summary_text",
                                          "text": "".join(reason_parts)}]},
                    "sequence_number": seq[0]})
            out_index = (1 if reason_open else 0) + (1 if msg_open else 0)
            for i, t in sorted(tools.items()):
                call_id = "call_" + uuid.uuid4().hex[:24]
                _evt("response.output_item.added", {
                    "output_index": out_index,
                    "item": {"type": "function_call", "id": call_id,
                             "call_id": call_id, "name": t["name"],
                             "arguments": t["args"], "status": "completed"},
                    "sequence_number": seq[0]})
                _evt("response.function_call_arguments.delta", {
                    "item_id": call_id,
                    "output_index": out_index, "content_index": 0,
                    "delta": t["args"], "sequence_number": seq[0]})
                _evt("response.function_call_arguments.done", {
                    "item_id": call_id,
                    "output_index": out_index, "content_index": 0,
                    "arguments": t["args"], "sequence_number": seq[0]})
                _evt("response.output_item.done", {
                    "output_index": out_index,
                    "item": {"type": "function_call", "id": call_id,
                             "call_id": call_id, "name": t["name"],
                             "arguments": t["args"], "status": "completed"},
                    "sequence_number": seq[0]})
                out_index += 1
            if msg_open:
                content = "".join(content_parts)
                _evt("response.output_text.done", {
                    "text": content,
                    "item_id": msg_id, "output_index": msg_out_index,
                    "content_index": 0, "sequence_number": seq[0]})
                _evt("response.output_item.done", {
                    "output_index": msg_out_index,
                    "item": {"type": "message", "id": msg_id,
                             "status": "completed", "role": "assistant",
                             "content": [{"type": "output_text", "text": content,
                                          "annotations": []}]},
                    "sequence_number": seq[0]})
            # 拼最终 response 对象（与非流式 _responses_from_chat 同构）。
            _msg = {"role": "assistant",
                    "content": "".join(content_parts),
                    "reasoning_content": "".join(reason_parts)}
            if tools:
                _msg["tool_calls"] = [
                    {"id": "call_%d" % i, "type": "function",
                     "function": {"name": t["name"],
                                  "arguments": t["args"]}}
                    for i, t in sorted(tools.items())]
            obj = {"id": rid or ("chatcmpl-" + uuid.uuid4().hex[:12]),
                   "object": "chat.completion", "created": created,
                   "model": model_out,
                   "choices": [{"index": 0, "message": _msg,
                                "finish_reason": finish or "stop"}],
                   "usage": usage}
            resp_final = self._responses_from_chat(
                obj, gw.display_model(requested, obj.get("model") or ""))
            resp_final["status"] = "completed"
            elapsed = time.time() - started
            ttfb = (first_chunk_at - started) if first_chunk_at else elapsed
            delivered = _evt("response.completed", {"response": resp_final,
                                                     "sequence_number": seq[0]})
            # 上游流已经完整消费完；即使下游在最后一帧断开，也要记录实际消耗。
            # 账号侧按上游成功处理，请求账本则记中断，不能记 http=200。
            gw.pool.report_success(acc, usage, model=model)
            if not delivered:
                error = "client disconnected before response.completed"
                gw.usage.record(account=acc.name, model=model, status=0,
                                usage=usage, latency=elapsed, ttfb=ttfb,
                                kind="responses", error=error, stream=True,
                                proxy=acc.proxy)
                gw.log(f"[responses] {acc.name} {model} {elapsed:.1f}s "
                       f"{human_usage(usage)}{_rate(usage, elapsed)} "
                       f"ttfb={ttfb:.2f}s error={error}")
                return
            gw.usage.record(account=acc.name, model=model, status=200, usage=usage,
                            latency=elapsed, ttfb=ttfb, stream=True,
                            kind="responses", proxy=acc.proxy)
            gw.log(f"[responses] {acc.name} {model} {elapsed:.1f}s http=200 "
                   f"{human_usage(usage)}{_rate(usage, elapsed)} "
                   f"ttfb={ttfb:.2f}s stream")
        except (BrokenPipeError, ConnectionResetError):
            gw.log(f"[responses] {acc.name} {model} client disconnected")
        except Exception as exc:                        # noqa: BLE001
            gw.log(f"[responses] {acc.name} {model} stream 异常：{exc}")
            gw.usage.record(account=acc.name, model=model, status=0,
                            latency=time.time() - started, kind="responses",
                            error=str(exc), stream=True, proxy=acc.proxy)
            _evt("error", {"type": "error", "message": str(exc)})
        finally:
            gw.pool.release(acc)
            try:
                gw.models_client.release_stream(
                    conn, resp, "chat/completions",
                    acc.proxy or None, stream_eof)
            except Exception:                           # noqa: BLE001
                pass

    def _responses_from_chat(self, obj: Dict[str, Any],
                             model: str) -> Dict[str, Any]:
        """chat.completion → OpenAI Responses API 对象。"""
        choice = (obj.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        content = msg.get("content") or ""
        reasoning = msg.get("reasoning_content") or ""
        usage = obj.get("usage") or {}
        ptd = usage.get("prompt_tokens_details")
        ctd = usage.get("completion_tokens_details")
        if not isinstance(ptd, dict):
            ptd = {}
        if not isinstance(ctd, dict):
            ctd = {}

        def _token_int(value: Any) -> int:
            """Codex 的 completed usage 要求 i64；上游显式 null 必须归一成 0。"""
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return 0
            return max(0, int(value))
        output: list = []
        if reasoning:
            output.append({"type": "reasoning",
                           "id": "rs_" + uuid.uuid4().hex[:24],
                           "summary": [{"type": "summary_text",
                                        "text": reasoning}]})
        for _tc in (msg.get("tool_calls") or []):
            _fn = _tc.get("function") or {}
            _call_id = _tc.get("id") or "call_" + uuid.uuid4().hex[:24]
            output.append({"type": "function_call",
                           "id": _call_id, "call_id": _call_id,
                           "name": _fn.get("name") or "",
                           "arguments": _fn.get("arguments") or "",
                           "status": "completed"})
        if content:
            output.append({"type": "message",
                           "id": "msg_" + uuid.uuid4().hex[:24],
                           "status": "completed", "role": "assistant",
                           "content": [{"type": "output_text",
                                        "text": content, "annotations": []}]})
        return {"id": "resp_" + uuid.uuid4().hex[:24], "object": "response",
                "created_at": int(time.time()), "status": "completed",
                "model": model, "output": output,
                "output_text": content, "error": None,
                "incomplete_details": None,
                "usage": {
                    "input_tokens": _token_int(usage.get("prompt_tokens")),
                    "output_tokens": _token_int(usage.get("completion_tokens")),
                    "total_tokens": _token_int(usage.get("total_tokens")),
                    "input_tokens_details": {
                        "cached_tokens": _token_int(
                            ptd.get("cached_tokens"))},
                    "output_tokens_details": {
                        "reasoning_tokens": _token_int(
                            ctd.get("reasoning_tokens"))},
                }}

    def _maybe_compress(self, req: Dict[str, Any], model: str) -> None:
        try:
            msgs = req.get('messages') or []
            threshold = float(self.gateway.cfg.get('context_compress_threshold') or 0.85)
            target = float(self.gateway.cfg.get('context_compress_target') or 0.70)
            new_msgs, info = _compress_messages(msgs, req.get('tools'), self.gateway.context_length(model), int(req.get('max_tokens') or 0), threshold, target)
            if info is not None:
                req['messages'] = new_msgs
                self.gateway.log(f"[compress] {model} ~{info['original_tokens']} tok -> ~{info['compressed_tokens']} tok, dropped {info['dropped_messages']} msgs, kept {info['kept_messages']}")
        except Exception:
            pass  # compression must never break a request: fall through unchanged

    def _chat_upstream(self, chat_req: Dict[str, Any], model: str,
                       tag: str = "") -> Tuple[int, bytes]:
        """独立的上游调用核（带重试/记账/冷却），Responses 兼容层专用。"""
        gw = self.gateway
        tried: list = []
        last: Tuple[int, bytes] = (0, b"")
        pool_err = ""
        rate_hits = 0
        for _ in range(int(gw.cfg.get("max_retries") or 0) + 1):
            try:
                acc = gw.pool.acquire(model=model)
            except PoolError as exc:
                pool_err = str(exc)
                gw.log(f"[warn] {exc}")
                break
            tried.append(acc.name)
            started = time.time()
            try:
                status, _hdrs, data = gw.models_client.call(
                    acc.session, "chat/completions", chat_req,
                    proxy=acc.proxy or None,
                    timeout=float(gw.cfg.get("request_timeout") or 120))
            except (TimeoutError, ConnectionError, OSError) as exc:
                gw.log(f"[call] {acc.name} {model} 上游超时/连接异常：{exc} → 换账号重试")
                gw.pool.report_failure(acc, 504, f"上游超时/连接异常 {exc}",
                                       model=model, network=True)
                last = (504, json.dumps({"error": {
                    "message": f"上游超时/连接异常: {exc}",
                    "type": "upstream_error", "code": 504}},
                    ensure_ascii=False).encode("utf-8"))
                continue
            finally:
                gw.pool.release(acc)
            if status == 200:
                try:
                    usage = (json.loads(data.decode("utf-8")) or {}).get(
                        "usage") or {}
                except Exception:                   # noqa: BLE001
                    usage = {}
                elapsed = time.time() - started
                gw.pool.report_success(acc, usage, model=model)
                gw.usage.record(account=acc.name, model=model, status=200,
                                usage=usage, latency=elapsed, kind="chat",
                                proxy=acc.proxy)
                gw.log(f"[call] {acc.name} {model} {elapsed:.1f}s http=200 "
                       f"{human_usage(usage)}{_rate(usage, elapsed)}"
                       f"{f' [{tag}]' if tag else ''}")
                return 200, data
            reason = data[:200].decode("utf-8", "replace")
            gw.usage.record(account=acc.name, model=model, status=status,
                            latency=time.time() - started, kind="chat",
                            error=reason, proxy=acc.proxy)
            gw.pool.report_failure(acc, status, reason, model=model)
            last = (status, data)
            if status in self.FATAL_REQUEST:        # not an account problem
                break
            if status == 429:
                rate_hits += 1
                if not _rate_backoff(gw, acc.name, model, rate_hits):
                    break
        if not last[1]:
            return (503, json.dumps(
                {"error": {"message": pool_err or "无可用账号 / no usable account",
                           "type": "account_pool_error", "code": 503}},
                ensure_ascii=False).encode("utf-8"))
        return last

    def _chat(self) -> None:
        gw = self.gateway
        req = self._read_json()
        # 原始请求 id（翻回上游 id 之前）：回包 model 显示用，对外 id。
        requested_raw = req.get("model")
        model = gw.resolve_model(requested_raw)
        # Owner order 2026-10-28: output cap is always the model maximum.
        # The gateway previously had NO default at all -- it passed the
        # client value verbatim, so a client sending 20/120 tokens (or
        # nothing, letting the upstream pick) truncated thinking models
        # to an empty answer (finish=length). Explicit client caps are
        # raised to the model maximum here, by design; the model still
        # stops naturally, a larger cap does not force longer output.
        _max_out = gw.max_output_tokens(model)
        # Long-task keepalive path is decided by the CLIENT's original cap,
        # not the forced cap: the chunked path sends 200 headers before the
        # upstream result is known, so it would mask 402/504 statuses for
        # every short request. Forced cap still applies upstream.
        _orig_max = int(req.get("max_tokens") or 0)
        req["max_tokens"] = _max_out
        if "max_completion_tokens" in req:
            req["max_completion_tokens"] = _max_out
        stream = bool(req.get("stream"))
        skey = session_key(req)                 # 会话粘性键（可能为 None）

        # image 等非 chat 模型打 chat/completions 上游必 404，还会把账号
        # 打进冷却。这里直接 400 快速失败并指路正确端点（不打上游、不冷却）。
        _entry = next((m for m in gw.catalogue()
                       if isinstance(m, dict) and (m.get("id") == model or (model == "DeepSeek-V4.1-Flash" and m.get("id") == "deepseek-v4.1-flash") or (model == "deepseek-v4-flash-1017" and m.get("id") == "deepseek-v4.1-flash-1017"))), None)
        if _entry and _entry.get("type") not in (None, "", "chat"):
            return self._error(
                400, f"模型 {model} 是 {_entry.get('type')} 类型，"
                     f"不支持 /v1/chat/completions"
                     f"（生图请走 /v1/images/generations）",
                "invalid_request_error")

        # 空 messages 直接 400 快速失败：不打上游、不占账号、不冷却。
        # 之前这种请求会打到上游吃 400，再被 report_failure 冷却唯一账号
        # 300s，整个池子瘫痪（01:38~02:25 事故实锤）。
        if not (req.get("messages") or []):
            return self._error(400, "messages 不能为空（请求体解析失败或客户端未传）",
                               "invalid_request_error")

        # 显式要求不思考时，上游 chat/completions 并不认 reasoning_effort /
        # enable_thinking（实测均无效），只认 /no_think 前缀。把标准字段
        # 翻译成上游认的前缀，避免小 max_tokens 下思考占满预算、正文为空。
        # 仅在客户端明确要求时改写，不改默认行为、不改重试/冷却规则。
        _no_think = (
            str(req.get("reasoning_effort") or "").lower() == "none"
            or req.get("enable_thinking") is False
            or (isinstance(req.get("chat_template_kwargs"), dict)
                and req["chat_template_kwargs"].get("enable_thinking") is False)
        )
        if _no_think:
            for _m in req.get("messages") or []:
                if (
                    isinstance(_m, dict)
                    and _m.get("role") == "user"
                    and isinstance(_m.get("content"), str)
                    and not _m["content"].lstrip().startswith("/no_think")
                ):
                    _m["content"] = "/no_think " + _m["content"]
                    break

        extra: Dict[str, str] = {}
        for src, dst in (("chat_id", "ChatId"), ("msg_id", "MsgId"),
                         ("turn_id", "TurnId")):
            value = req.pop(src, None)
            if value:
                extra[dst] = value
        purpose = req.pop("request_purpose", None)
        if purpose:
            extra["X-Loomy-Request-Purpose"] = purpose
        req["model"] = model
        self._maybe_compress(req, model)

        if stream:
            return self._chat_stream(req, extra, model, skey, requested=requested_raw)

        def core() -> Tuple[int, bytes]:
            """调上游（含重试）→ ``(status, body)``，不负责写响应。"""
            tried: list = []
            last: Tuple[int, bytes] = (0, b"")
            pool_err = ""
            rate_hits = 0
            for _ in range(int(gw.cfg.get("max_retries") or 0) + 1):
                try:
                    acc = gw.pool.acquire(exclude=tried, model=model,
                                          session_key_value=skey)
                except PoolError as exc:
                    pool_err = str(exc)
                    gw.log(f"[warn] {exc}")
                    break
                tried.append(acc.name)
                started = time.time()
                try:
                    status, _hdrs, data = gw.models_client.call(
                        acc.session, "chat/completions", req, extra,
                        proxy=acc.proxy or None,
                        timeout=float(gw.cfg.get("request_timeout") or 120))
                except (TimeoutError, ConnectionError, OSError) as exc:
                    # 上游超时/连接异常 → 转成 504 走下面既有的失败分支：
                    # 记账 + report_failure(>=500 只熔断不冷却) + 换账号重试。
                    # 之前这里直接炸到外层 502，且 sock timeout 是 3600s ——
                    # 上游 GLM 卡住（实测 0.1 tok/s）时整条请求挂死，
                    # 客户端只能干等到自己超时（qwenpaw「老是卡死」根因）。
                    gw.log(f"[call] {acc.name} {model} 上游超时/连接异常："
                           f"{type(exc).__name__}: {exc} → 换账号重试")
                    status = 504
                    data = json.dumps({"error": {
                        "message": f"上游超时/连接异常: {exc}",
                        "type": "upstream_error", "code": 504}},
                        ensure_ascii=False).encode("utf-8")
                finally:
                    gw.pool.release(acc)
                if status == 200:
                    try:
                        obj = json.loads(data.decode("utf-8"))
                    except Exception:                   # noqa: BLE001
                        obj = None
                    usage = (obj or {}).get("usage") or {}
                    elapsed = time.time() - started
                    gw.pool.report_success(acc, usage, model=model)
                    gw.usage.record(account=acc.name, model=model, status=200,
                                    usage=usage, latency=elapsed, kind="chat",
                                    proxy=acc.proxy)
                    gw.log(f"[call] {acc.name} {model} {elapsed:.1f}s http=200 "
                           f"{human_usage(usage)}{_rate(usage, elapsed)}")
                    return (200, data)
                last = (status, data)
                reason = data[:200].decode("utf-8", "replace")
                gw.usage.record(account=acc.name, model=model, status=status,
                                latency=time.time() - started, kind="chat",
                                error=reason, proxy=acc.proxy)
                if status in self.ACCOUNT_FAULT:
                    gw.log(f"[call] {acc.name} {model} http={status} → 账号问题，换账号重试")
                    gw.pool.report_failure(acc, status, reason, model=model)
                    if skey:
                        gw.pool.sticky.unbind(skey, acc.name)   # 失败解绑
                    if status == 429:
                        rate_hits += 1
                        if not _rate_backoff(gw, acc.name, model, rate_hits):
                            break
                else:
                    # upstream hiccup (502/504/500) — do NOT punish the account
                    gw.pool.report_failure(acc, status, reason, model=model)
                    gw.log(f"[call] {acc.name} {model} http={status} → 上游异常，换账号重试"
                           f"（不冷却该账号）")
                if status in self.FATAL_REQUEST:        # not an account problem
                    break
            if not last[1]:
                # 一次上游都没打成（池子空 / 全在冷却 / 模型级冷却）——
                # 给客户端一个明确的 503，而不是 502 + 空 body。
                return (503, json.dumps(
                    {"error": {"message": pool_err or "无可用账号 / no usable account",
                               "type": "account_pool_error", "code": 503}},
                    ensure_ascii=False).encode("utf-8"))
            return last

        # 长任务（输出上限大，或输入 prompt 大）→ chunked + 保活，绕开
        # Cloudflare 60~100s 504。输入阈值见 _use_keepalive_path。
        est_prompt = _estimate_tokens(req.get("messages") or [], req.get("tools"))
        if _use_keepalive_path(_orig_max, est_prompt, gw.cfg):
            self._chunked_open()
            try:
                # 长任务：内部转流式取数（上游非流式 ~60s 就 504），
                # 聚合后仍以非流式 JSON 返回，客户端无感。
                _cancel = threading.Event()
                res = self._run_with_keepalive(
                    lambda: self._chat_stream_to_json(req, extra, model, skey,
                                                      cancel=_cancel,
                                                      requested=requested_raw),
                    cancel=_cancel)
            except Exception as exc:                    # noqa: BLE001
                res = (502, json.dumps({"error": {
                    "message": str(exc), "type": "upstream_error", "code": 502}
                }).encode("utf-8"))
            if not res:
                return                                  # 客户端已断开
            status, data = res
            if not data:
                data = json.dumps({"error": {
                    "message": "所有账号都失败了 / all accounts failed",
                    "type": "upstream_error", "code": 502}}).encode("utf-8")
            self._chunk_write(data)
            self._chunk_close()
            return

        # 短请求：走原路径，保留精确 HTTP 状态码；200 回包的 model 字段
        # 以 display_model 为准（对外 id；静默回落时如实报被服务的模型）。
        status, data = core()
        try:
            obj = json.loads(data.decode("utf-8"))
        except Exception:                               # noqa: BLE001
            return self._error(status or 502, data[:500].decode("utf-8", "replace"),
                               "upstream_error")
        if status == 200 and isinstance(obj, dict):
            obj["model"] = gw.display_model(requested_raw, obj.get("model") or "")
        return self._json(status or 502, obj)

    def _chat_stream(self, req: Dict[str, Any], extra: Dict[str, str],
                     model: str, skey: Optional[str] = None,
                     requested: str = "") -> None:
        gw = self.gateway
        tried: list = []
        conn = resp = None
        acc = None
        probe_started = time.time()
        first_chunk_at = None
        rate_hits = 0
        stop_429 = False
        last_429_data = None
        idle = float(gw.cfg.get("stream_idle_timeout") or 120)
        ping_interval = float(gw.cfg.get("stream_ping_interval") or 15)
        est_prompt = _estimate_tokens(req.get("messages") or [],
                                      req.get("tools"))
        open_budget = _open_budget(est_prompt, gw.cfg)
        # 大 prompt 先发头保活：等头预算按 prompt 缩放后可达分钟级，
        # 下游（Cloudflare ~60-100s、qoder ~60s）等不起静默。先发
        # 200 头 + : ping，账号尝试在心跳后面继续，全失败发错误收尾
        # 帧。代价：这类请求 HTTP 状态码恒为 200，上游错误只在帧里
        # （与非流式长任务保活路同款代价）。小 prompt 不走这里，
        # 失败仍如实回 429/502 状态码。
        early = est_prompt >= int(
            gw.cfg.get("stream_early_flush_min_tokens") or 12000)
        headers_sent = False

        def _send_headers() -> bool:
            nonlocal headers_sent
            if headers_sent:
                return True
            try:
                self.send_response(200)
                self.send_header("Content-Type",
                                 "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.close_connection = True
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False
            headers_sent = True
            return True

        def _heartbeat() -> bool:
            try:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        def _send_tail(message: str, code: int = 504) -> None:
            """上游断流/全失败时给客户端发收尾帧，别让 SSE 挂在半路。"""
            try:
                tail = json.dumps({"error": {
                    "message": message, "type": "upstream_error",
                    "code": code}}, ensure_ascii=False).encode("utf-8")
                self.wfile.write(b"data: " + tail + b"\n\n")
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass                                    # 客户端已走，无所谓

        if early and not _send_headers():
            gw.log(f"[call] {model} client disconnected before upstream")
            return
        for _ in range(int(gw.cfg.get("max_retries") or 0) + 1):
            try:
                acc = gw.pool.acquire(exclude=tried, model=model,
                                      session_key_value=skey)
            except PoolError as exc:
                gw.log(f"[warn] {exc}")
                break
            tried.append(acc.name)
            try:
                # 两段式打开：等响应头的预算按 prompt 缩放（_open_budget）。
                # 旧版固定 20s 统管上传+等头，2026-12-15 实锤把大 prompt
                # 全砍成 504（72h stream 44 次尝试 0 成功）。头到了说明
                # 请求已被接受，首块等待由发头后的心跳循环接管。
                conn, resp = gw.models_client.stream_open(
                    acc.session, "chat/completions", req, extra,
                    proxy=acc.proxy or None,
                    timeout=idle, first_timeout=open_budget,
                    write_timeout=min(open_budget, 60.0),
                    heartbeat=_heartbeat if early else None,
                    ping_interval=ping_interval)
            except ClientGone:
                gw.pool.release(acc)
                gw.log(f"[call] {acc.name} {model} client disconnected")
                return
            except Exception as exc:                    # noqa: BLE001
                gw.pool.release(acc)
                gw.log(f"[call] {acc.name} {model} stream 连接异常：{exc} → 换账号重试")
                gw.usage.record(account=acc.name, model=model, status=504,
                                kind="chat", error=str(exc),
                                stream=True, proxy=acc.proxy)
                gw.pool.report_failure(acc, 504, str(exc), model=model,
                                       network=True)
                conn = resp = None
                continue
            if resp.status == 200:
                break
            data = resp.read()
            conn.close()
            reason = data[:200].decode("utf-8", "replace")
            gw.pool.release(acc)
            if resp.status in self.ACCOUNT_FAULT:
                gw.log(f"[call] {acc.name} {model} stream http={resp.status}"
                       f" → 账号问题，换账号重试")
                gw.pool.report_failure(acc, resp.status, reason, model=model)
                if skey:
                    gw.pool.sticky.unbind(skey, acc.name)
                if resp.status == 429:
                    rate_hits += 1
                    last_429_data = data
                    if not _rate_backoff(gw, acc.name, model, rate_hits):
                        stop_429 = True
            else:
                gw.pool.report_failure(acc, resp.status, reason, model=model)
                gw.log(f"[call] {acc.name} {model} stream http={resp.status}"
                       f" → 上游异常，换账号重试（不冷却该账号）")
            conn = resp = None
            if stop_429:
                break

        if last_429_data is not None:
            if early:
                _send_tail("上游限流 / upstream rate limited (429): "
                           + last_429_data[:300].decode("utf-8", "replace"),
                           429)
                return
            try:
                return self._json(429, json.loads(last_429_data.decode("utf-8")))
            except Exception:                           # noqa: BLE001
                return self._error(429, last_429_data[:500].decode("utf-8", "replace"),
                                   "upstream_error")
        if resp is None:
            if early:
                _send_tail("所有账号都失败了 / all accounts failed", 502)
                return
            return self._error(502, "所有账号都失败了 / all accounts failed",
                               "upstream_error")
        if resp.status != 200:
            data = resp.read()
            conn.close()
            gw.pool.release(acc)
            if early:
                _send_tail(data[:500].decode("utf-8", "replace"), resp.status)
                return
            try:
                return self._json(resp.status, json.loads(data.decode("utf-8")))
            except Exception:                           # noqa: BLE001
                return self._error(resp.status, data[:500].decode("utf-8", "replace"),
                                   "upstream_error")

        started = probe_started
        # 发头后立刻一个 : ping（_send_headers 内）：客户端马上看到
        # 字节，不再干等；首块没来之前每 15s 再发，Cloudflare /
        # qoder 不会因静默掐断。大 prompt 已在尝试前发过，这里跳过。
        if not _send_headers():
            gw.log(f"[call] {acc.name} {model} client disconnected")
            gw.pool.release(acc)
            try:
                conn.close()
            except Exception:                           # noqa: BLE001
                pass
            return

        usage: Dict[str, Any] = {}
        buffer = b""
        display: Optional[str] = None

        def _emit_lines(data: bytes) -> bool:
            """把 data 里的完整 SSE 行按对外 model 改写后发给客户端；
            不完整的行尾留在 buffer 里等下一段。返回 False 表示客户端已断开。
            对外显示名由第一个带 model 的帧决定（display_model）：上游按
            请求服务时报对外 id，上游静默回落时如实报被服务的模型。"""
            nonlocal buffer, display
            buffer += data
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if display is None:
                    try:
                        _j = json.loads(line.strip()[5:].strip().decode("utf-8"))
                    except Exception:                   # noqa: BLE001
                        _j = None
                    if isinstance(_j, dict) and _j.get("model"):
                        display = gw.display_model(requested, _j["model"])
                if display is not None:
                    line = _rewrite_sse_model(line, display)
                try:
                    self.wfile.write(line + b"\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return False
                sse_usage(line.strip(), usage)
            return True

        # 首块：心跳等满 idle 预算——上游已接单，慢 prefill 合法，耐心等；
        # 预算耗尽或上游秒关空流时发收尾帧，不让客户端挂着。
        try:
            first_chunk = self._read_stream_chunk(conn, resp, idle, ping_interval)
        except (BrokenPipeError, ConnectionResetError):
            gw.log(f"[call] {acc.name} {model} client disconnected")
            gw.pool.release(acc)
            try:
                conn.close()
            except Exception:                           # noqa: BLE001
                pass
            return
        except TimeoutError as exc:
            gw.log(f"[call] {acc.name} {model} stream 首字节超时：{exc} → 发收尾帧")
            gw.usage.record(account=acc.name, model=model, status=0,
                            latency=time.time() - started, kind="chat",
                            error=str(exc), stream=True, proxy=acc.proxy)
            _send_tail(f"上游首字节超时 / upstream first byte timeout: {exc}")
            gw.pool.release(acc)
            try:
                gw.models_client.release_stream(
                    conn, resp, "chat/completions",
                    acc.proxy or None, False)
            except Exception:                           # noqa: BLE001
                pass
            return
        if not first_chunk:
            gw.log(f"[call] {acc.name} {model} stream 上游空流 → 发收尾帧")
            gw.usage.record(account=acc.name, model=model, status=0,
                            latency=time.time() - started, kind="chat",
                            error="upstream empty stream", stream=True,
                            proxy=acc.proxy)
            _send_tail("上游空流 / upstream stream ended without content")
            gw.pool.release(acc)
            try:
                gw.models_client.release_stream(
                    conn, resp, "chat/completions",
                    acc.proxy or None, False)
            except Exception:                           # noqa: BLE001
                pass
            return
        first_chunk_at = time.time()
        if not _emit_lines(first_chunk):
            gw.log(f"[call] {acc.name} {model} client disconnected")
            gw.pool.release(acc)
            try:
                conn.close()
            except Exception:                           # noqa: BLE001
                pass
            return
        stream_eof = False  # 只有读到 EOF 才算干净，finally 据此决定回池还是关闭
        try:
            while True:
                if self._client_gone():
                    gw.log(f"[call] {acc.name} {model} client disconnected")
                    return                              # finally 放号、关连接
                chunk = self._read_stream_chunk(conn, resp, idle, ping_interval)
                if not chunk:
                    stream_eof = True
                    break
                if not _emit_lines(chunk):
                    gw.log(f"[call] {acc.name} {model} client disconnected")
                    return
            if buffer:
                # 最后一行可能没有尾随换行：照样改写后发出，别丢
                if not _emit_lines(b"\n"):
                    gw.log(f"[call] {acc.name} {model} client disconnected")
                    return
            elapsed = time.time() - started
            ttfb = (first_chunk_at - started) if first_chunk_at else elapsed
            gw.pool.report_success(acc, usage, model=model)
            gw.usage.record(account=acc.name, model=model, status=200, usage=usage,
                            latency=elapsed, ttfb=ttfb, stream=True, kind="chat",
                            proxy=acc.proxy)
            gw.log(f"[call] {acc.name} {model} {elapsed:.1f}s http=200 "
                   f"{human_usage(usage)}{_rate(usage, elapsed)} "
                   f"ttfb={ttfb:.2f}s stream")
        except (BrokenPipeError, ConnectionResetError):
            gw.log(f"[call] {acc.name} {model} client disconnected")
        except Exception as exc:                        # noqa: BLE001
            # 上游断流 / 读超时：记账 + 给客户端发**收尾帧**。之前这里直接
            # 关连接，SSE 没有 [DONE]，客户端 aiohttp 报「对端在未发送完整
            # 消息体的情况下关闭了连接（分块读取不完整）」（qwenpaw 实锤）。
            gw.log(f"[call] {acc.name} {model} stream 中断："
                   f"{type(exc).__name__}: {exc} → 发收尾帧")
            gw.usage.record(account=acc.name, model=model, status=0,
                            latency=time.time() - started, kind="chat",
                            error=str(exc), stream=True, proxy=acc.proxy)
            _send_tail(f"上游流中断（{type(exc).__name__}）"
                       f"/ upstream stream broken: {exc}")
        finally:
            gw.pool.release(acc)
            try:
                gw.models_client.release_stream(
                    conn, resp, "chat/completions",
                    acc.proxy or None, stream_eof)
            except Exception:                           # noqa: BLE001
                pass

    # -------------------------------------------------- anthropic messages

    def _messages(self) -> None:
        gw = self.gateway
        req = self._read_json()
        if not (req.get("messages") or req.get("prompt")):
            return self._error(400, "messages 不能为空（请求体解析失败或客户端未传）",
                               "invalid_request_error")
        payload = anth.anthropic_to_openai(req)
        # 原始请求 id（翻回上游 id 之前）：回包 model 显示用，对外 id。
        requested_raw = payload.get("model")
        payload["model"] = gw.resolve_model(requested_raw)
        model = payload["model"]
        _orig_max = int(payload.get("max_tokens") or 0)
        payload["max_tokens"] = gw.max_output_tokens(model)
        skey = session_key(payload)
        self._maybe_compress(payload, model)
        if req.get("stream"):
            return self._messages_stream(payload, model, skey,
                                         requested=requested_raw)

        # 长任务：内部转流式取数再聚合（上游非流式 ~60s 就 504），
        # 拿到 OpenAI JSON 后同样走 anthropic 转换，客户端无感。
        # 触发条件与 _chat 一致（输出上限大，或输入 prompt 大）。
        est_prompt = _estimate_tokens(payload.get("messages") or [],
                                      payload.get("tools"))
        if _use_keepalive_path(_orig_max, est_prompt, gw.cfg):
            self._chunked_open()
            try:
                _cancel = threading.Event()
                res = self._run_with_keepalive(
                    lambda: self._chat_stream_to_json(payload, {}, model, skey,
                                                      cancel=_cancel,
                                                      requested=requested_raw),
                    cancel=_cancel)
            except Exception as exc:                    # noqa: BLE001
                res = (502, json.dumps({"error": {
                    "message": str(exc), "type": "upstream_error", "code": 502}
                }).encode("utf-8"))
            if not res:
                return                                  # 客户端已断开
            status, data = res
            if not data:
                data = json.dumps({"error": {
                    "message": "所有账号都失败了 / all accounts failed",
                    "type": "upstream_error", "code": 502}}).encode("utf-8")
            try:
                obj = json.loads(data.decode("utf-8"))
            except Exception:                           # noqa: BLE001
                obj = None
            if status == 200 and isinstance(obj, dict) and obj.get("choices"):
                # obj["model"] 已由 _chat_stream_to_json 按 display_model 归一，
                # 转换器收到的就是对外 id（不要再传解析后的上游 id）。
                out = json.dumps(anth.openai_to_anthropic(obj, obj.get("model") or model),
                                 ensure_ascii=False).encode("utf-8")
            else:
                out = data                              # 上游错误体原样透传
            self._chunk_write(out)
            self._chunk_close()
            return

        tried: list = []
        last: Tuple[int, bytes] = (0, b"")
        for _ in range(int(gw.cfg.get("max_retries") or 0) + 1):
            try:
                acc = gw.pool.acquire(exclude=tried, model=model,
                                      session_key_value=skey)
            except PoolError as exc:
                gw.log(f"[warn] {exc}")
                break
            tried.append(acc.name)
            started = time.time()
            try:
                status, _h, data = gw.models_client.call(
                    acc.session, "chat/completions", payload, proxy=acc.proxy or None,
                    # 非流式单次回包：sock timeout 就是总时长，空闲概念不适用；
                    # 之前这里没传超时、走 3600 默认，120s 会误杀慢生成，
                    # 所以保持 3600 显式传入（与生图 _passthrough 同理）。
                    timeout=float(gw.cfg.get("timeout") or 3600))
            finally:
                gw.pool.release(acc)
            if status == 200:
                obj = json.loads(data.decode("utf-8"))
                usage = obj.get("usage") or {}
                elapsed = time.time() - started
                gw.pool.report_success(acc, usage, model=model)
                gw.usage.record(account=acc.name, model=model, status=200, usage=usage,
                                latency=elapsed, kind="messages", proxy=acc.proxy)
                gw.log(f"[messages] {acc.name} {model} {elapsed:.1f}s "
                       f"http=200 {human_usage(usage)}{_rate(usage, elapsed)}")
                return self._json(200, anth.openai_to_anthropic(
                    obj, gw.display_model(requested_raw, obj.get("model") or "")))
            last = (status, data)
            reason = data[:200].decode("utf-8", "replace")
            gw.usage.record(account=acc.name, model=model, status=status,
                            latency=time.time() - started, kind="messages",
                            error=reason, proxy=acc.proxy)
            if status in self.ACCOUNT_FAULT:
                gw.pool.report_failure(acc, status, reason, model=model)
                if skey:
                    gw.pool.sticky.unbind(skey, acc.name)
                gw.log(f"[messages] {acc.name} {model} http={status} → 账号问题，换账号重试")
            else:
                gw.pool.report_failure(acc, status, reason, model=model)
                gw.log(f"[messages] {acc.name} {model} http={status}"
                       f" → 上游异常，换账号重试（不冷却该账号）")
            if status in self.FATAL_REQUEST:
                break
        status, data = last
        return self._json(status or 502, {
            "type": "error",
            "error": {"type": "api_error",
                      "message": data[:500].decode("utf-8", "replace")}})

    def _messages_stream(self, payload: Dict[str, Any], model: str,
                         skey: Optional[str] = None,
                         requested: str = "") -> None:
        gw = self.gateway
        tried: list = []
        conn = resp = None
        acc = None
        first_chunk_at: Optional[float] = None
        idle = float(gw.cfg.get("stream_idle_timeout") or 120)
        open_budget = _open_budget(
            _estimate_tokens(payload.get("messages") or [],
                             payload.get("tools")), gw.cfg)
        ping_interval = float(gw.cfg.get("stream_ping_interval") or 15)
        started = time.time()

        for _ in range(int(gw.cfg.get("max_retries") or 0) + 1):
            try:
                acc = gw.pool.acquire(exclude=tried, model=model,
                                      session_key_value=skey)
            except PoolError as exc:
                gw.log(f"[warn] {exc}")
                break
            tried.append(acc.name)
            try:
                # 两段式打开（与 _chat_stream 同款）：等头预算按 prompt
                # 缩放；首块由下面发头后的心跳循环等。
                conn, resp = gw.models_client.stream_open(
                    acc.session, "chat/completions", payload,
                    proxy=acc.proxy or None,
                    timeout=idle, first_timeout=open_budget,
                    write_timeout=min(open_budget, 60.0))
            except Exception as exc:                    # noqa: BLE001
                gw.pool.release(acc)
                gw.log(f"[messages] {acc.name} {model} stream 连接异常：{exc} → 换账号重试")
                gw.usage.record(account=acc.name, model=model, status=504,
                                kind="messages", error=str(exc), stream=True,
                                proxy=acc.proxy)
                gw.pool.report_failure(acc, 504, str(exc), model=model,
                                       network=True)
                conn = resp = None
                continue
            if resp.status == 200:
                break
            data = resp.read()
            conn.close()
            reason = data[:200].decode("utf-8", "replace")
            gw.pool.release(acc)
            if resp.status in self.ACCOUNT_FAULT:
                gw.pool.report_failure(acc, resp.status, reason, model=model)
                if skey:
                    gw.pool.sticky.unbind(skey, acc.name)
                gw.log(f"[messages] {acc.name} {model} stream http={resp.status}"
                       f" → 账号问题，换账号重试")
            else:
                gw.pool.report_failure(acc, resp.status, reason, model=model)
                gw.log(f"[messages] {acc.name} {model} stream http={resp.status}"
                       f" → 上游异常，换账号重试（不冷却该账号）")
            conn = resp = None

        if resp is None:
            return self._json(502, {"type": "error", "error": {
                "type": "api_error", "message": "all accounts failed"}})
        if resp.status != 200:
            data = resp.read()
            conn.close()
            gw.pool.release(acc)
            return self._json(resp.status, {"type": "error", "error": {
                "type": "api_error", "message": data[:500].decode("utf-8", "replace")}})

        # 流式 message_start 在首帧上游块之前就发出，那时还不知道上游实际
        # 服务了哪个模型，所以先按对外 id 发；静默回落在这个流式路径里无法
        # 事后纠正（非流式路径会如实报被服务的模型）。
        translator = anth.StreamTranslator(gw.outward_model_id(requested))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.close_connection = True

        def emit(event: str, data: Dict[str, Any]) -> None:
            self.wfile.write(
                f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                .encode("utf-8"))
            self.wfile.flush()

        # message_start 先发（Anthropic 协议要求），它本身就是流向客户端
        # 的字节；首块等待仍由心跳循环顶着，慢 prefill 时每 15s 一个 : ping。
        buffer = b""
        stream_eof = False  # 只有读到 EOF 才算干净，finally 据此决定回池还是关闭
        try:
            for event, data in translator.start():
                emit(event, data)
            # 首块：心跳等满 idle 预算（见 _chat_stream 同款说明）。
            try:
                first_chunk = self._read_stream_chunk(conn, resp, idle, ping_interval)
            except TimeoutError as exc:
                gw.log(f"[messages] {acc.name} {model} stream 首字节超时：{exc}")
                gw.usage.record(account=acc.name, model=model, status=0,
                                latency=time.time() - started, kind="messages",
                                error=str(exc), stream=True, proxy=acc.proxy)
                raise
            if not first_chunk:
                gw.log(f"[messages] {acc.name} {model} stream 上游空流")
                gw.usage.record(account=acc.name, model=model, status=0,
                                latency=time.time() - started, kind="messages",
                                error="upstream empty stream", stream=True,
                                proxy=acc.proxy)
                raise RuntimeError("upstream empty stream")
            first_chunk_at = time.time()
            buffer = first_chunk
            while True:
                if self._client_gone():
                    gw.log(f"[messages] {acc.name} {model} client disconnected")
                    return                              # finally 放号、关连接
                # 先处理 buffer 里已有的完整行，再读下一块——否则流一 EOF
                # 首块就丢了。
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    line = line.strip()
                    if not line.startswith(b"data:"):
                        continue
                    body = line[5:].strip()
                    if not body or body == b"[DONE]":
                        continue
                    try:
                        obj = json.loads(body)
                    except Exception:                   # noqa: BLE001
                        continue
                    for event, data in translator.feed(obj):
                        emit(event, data)
                chunk = self._read_stream_chunk(conn, resp, idle, ping_interval)
                if not chunk:
                    stream_eof = True
                    break
                buffer += chunk
            for event, data in translator.finish():
                emit(event, data)
            elapsed = time.time() - started
            ttfb = (first_chunk_at - started) if first_chunk_at else elapsed
            gw.pool.report_success(acc, translator.usage, model=model)
            gw.usage.record(account=acc.name, model=model, status=200,
                            usage=translator.usage, latency=elapsed, ttfb=ttfb,
                            stream=True, kind="messages", proxy=acc.proxy)
            gw.log(f"[messages] {acc.name} {model} {elapsed:.1f}s "
                   f"http=200 {human_usage(translator.usage)}"
                   f"{_rate(translator.usage, elapsed)} ttfb={ttfb:.2f}s stream")
        except (BrokenPipeError, ConnectionResetError):
            gw.log(f"[messages] {acc.name} {model} client disconnected")
        except Exception as exc:                        # noqa: BLE001
            gw.log(f"[messages] {acc.name} {model} stream 异常：{exc}")
            gw.usage.record(account=acc.name, model=model, status=0,
                            latency=time.time() - started, kind="messages",
                            error=str(exc), stream=True, proxy=acc.proxy)
        finally:
            gw.pool.release(acc)
            try:
                gw.models_client.release_stream(
                    conn, resp, "chat/completions",
                    acc.proxy or None, stream_eof)
            except Exception:                           # noqa: BLE001
                pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    # Windows lets two processes bind the same port with SO_REUSEADDR, which
    # silently sends requests to an old instance.  Only enable it elsewhere.
    allow_reuse_address = (os.name != "nt")

    def handle_error(self, request, client_address):
        """吞掉「客户端断开」类噪音，只把真错误打出来。

        浏览器刷新 / 关标签 / 预连接取消都会在 readline 阶段抛
        ConnectionResetError/ConnectionAbortedError，socketserver 默认会把整段
        堆栈打到 stderr —— 实测 9 小时日志被这种噪音淹没，真正的故障反而看不见。
        """
        import sys as _sys
        exc = _sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError,
                            BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def serve(cfg, *, gateway: Optional[Gateway] = None) -> Gateway:
    gw = gateway or Gateway(cfg)
    gw.start()

    handler = type("BoundHandler", (Handler,), {"gateway": gw})
    httpd = Server((str(cfg["host"]), int(cfg["port"])), handler)
    gw.log(f"loomy2api 已启动 / listening → http://{cfg['host']}:{cfg['port']}"
           f"  (OpenAI: /v1/chat/completions · Anthropic: /v1/messages)"
           f"  账号 {len(gw.pool.accounts)} 个，可用 {len(gw.pool.usable())} 个")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        gw.log("收到中断，退出 / interrupted, shutting down")
    finally:
        gw.pool.stop()
        gw.pool.flush()
        httpd.server_close()
    return gw
