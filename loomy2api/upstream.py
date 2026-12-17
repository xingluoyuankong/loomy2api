"""Client for the Loomy model gateway (OpenAI-compatible upstream)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from . import constants as C
from .httpc import json_body, open_stream, release_stream as http_release_stream, request as http_request

__all__ = ["ModelGateway", "UpstreamError", "build_model_headers"]


class UpstreamError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def build_model_headers(session: str, *, version: str = "",
                        extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Headers the model gateway requires.

    * ``Authorization`` **and** ``token`` — the client's provider uses
      ``useSessionAuth``, and the gateway accepts either, so both are sent.
    * ``traceparent`` — without it the upstream hangs until timeout (measured
      by the client authors, documented in their source).
    * ``loomy-version`` — presence-checked only.
    """
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {session}",
        "token": session,
        "traceparent": f"00-{uuid.uuid4().hex}-{uuid.uuid4().hex[:16]}-01",
    }
    if version:
        headers["loomy-version"] = str(version)
    for key, value in (extra or {}).items():
        if value:
            headers[key] = str(value)
    return headers


class ModelGateway:
    """Thin wrapper around the upstream HTTP API."""

    def __init__(self, cfg):
        self.cfg = cfg

    # -- helpers --------------------------------------------------------

    @property
    def base(self) -> str:
        return str(self.cfg["upstream"]).rstrip("/")

    def _url(self, suffix: str) -> str:
        return f"{self.base}/{suffix.lstrip('/')}"

    def _headers(self, session: str, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        return build_model_headers(session, version=str(self.cfg.get("loomy_version") or ""),
                                   extra=extra)

    @property
    def workspace_base(self) -> str:
        return str(self.cfg.get("workspace_base")
                   or C.DEFAULT_WORKSPACE_BASE).rstrip("/")

    def _workspace_url(self, suffix: str) -> str:
        return f"{self.workspace_base}/{suffix.lstrip('/')}"

    @staticmethod
    def _workspace_headers(session: str) -> Dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "token": session,
        }

    def _proxy(self, proxy: Optional[str] = None) -> str:
        """账号级代理优先，其次全局 proxy，最后直连。"""
        if proxy is not None:
            return str(proxy)
        return str(self.cfg.get("proxy") or "")

    # -- read-only ------------------------------------------------------

    def models(self, session: str, proxy: Optional[str] = None) -> Dict[str, Any]:
        status, _h, data = http_request(
            self._url("models"), method="GET", headers=self._headers(session),
            timeout=float(self.cfg.get("timeout") or 60),
            proxy=self._proxy(proxy))
        if status != 200:
            raise UpstreamError(f"/models HTTP {status}: "
                                f"{data[:200].decode('utf-8', 'replace')}", status)
        return json.loads(data.decode("utf-8"))

    def points_records(self, session: str, page_size: int = 100,
                       page_no: int = 1,
                       proxy: Optional[str] = None) -> Dict[str, Any]:
        # 注意：上游只认 **camelCase 的 pageSize**（实测 page_size 被静默忽略，
        # 回落默认 20；pageSize=100 真回 100 条）。pageNo 同理用 camelCase。
        url = self._url(f"points/records?record_type=all&pageNo={page_no}"
                        f"&pageSize={page_size}")
        status, _h, data = http_request(
            url, method="GET", headers=self._headers(session),
            # 之前写死 30s：高峰期 read operation timed out 反复出现
            # （额度查询/累计消耗汇总全走这里）。改可配 panel_timeout，默认 60s。
            timeout=float(self.cfg.get("panel_timeout") or 60),
            proxy=self._proxy(proxy))
        if status != 200:
            raise UpstreamError(f"/points/records HTTP {status}", status)
        return json.loads(data.decode("utf-8"))

    def points_totals(self, session: str, *, max_pages: int = 6,
                      proxy: Optional[str] = None) -> Dict[str, Any]:
        """翻页汇总流水：上游**权威**的累计消耗（本地计数重启会丢，以此自愈）。

        返回 ``{points_used, credits, debits, pages, total_records}``。
        每页 100 条，默认最多 6 页（600 条流水，足够覆盖一个账号的日常）。
        """
        used = credits = debits = 0
        pages = 0
        seen: set = set()
        # 分页期间上游可能新增记录导致 total 漂移、条目跨页重复——
        # 必须按 ledgerId 去重，并用「整页读完」作为终止条件（实测踩过）
        for page_no in range(1, max_pages + 1):
            payload = self.points_records(session, page_size=100,
                                          page_no=page_no, proxy=proxy)
            data = payload.get("data") or {}
            records = (data.get("list") or data.get("records")
                       or data.get("items")) or []
            pages += 1
            for item in records:
                if not isinstance(item, dict):
                    continue
                lid = item.get("ledgerId")
                if lid in seen:
                    continue
                seen.add(lid)
                pts = item.get("pointsActual") or 0
                if item.get("direction") == "debit":
                    debits += pts
                    used += pts
                elif item.get("direction") == "credit":
                    credits += pts
            if len(records) < 100:
                break
        return {"points_used": used, "credits": credits, "debits": debits,
                "pages": pages, "records": len(seen)}

    def points_summary(self, session: str,
                       proxy: Optional[str] = None) -> Dict[str, Any]:
        """GET the official workspace points summary."""
        status, _headers, raw = http_request(
            self._workspace_url("auth/points-summary"), method="GET",
            headers=self._workspace_headers(session),
            timeout=float(self.cfg.get("panel_timeout") or 60),
            proxy=self._proxy(proxy))
        payload = self._json("/api/workspace/auth/points-summary", status, raw)
        if payload.get("success") is False:
            error = payload.get("error")
            message = error.get("message") if isinstance(error, dict) else error
            raise UpstreamError(f"/api/workspace/auth/points-summary: {message}", status)
        return payload

    def points_daily_checkin(self, session: str, business_date: str,
                             proxy: Optional[str] = None) -> Dict[str, Any]:
        """POST the official daily check-in for an Asia/Shanghai date."""
        body = json.dumps({"businessDate": str(business_date)},
                          ensure_ascii=False).encode("utf-8")
        status, _headers, raw = http_request(
            self._workspace_url("points/daily-check-in"), method="POST",
            headers=self._workspace_headers(session), body=body,
            timeout=float(self.cfg.get("panel_timeout") or 60),
            proxy=self._proxy(proxy))
        payload = self._json("/api/workspace/points/daily-check-in", status, raw)
        if payload.get("success") is False:
            error = payload.get("error")
            message = error.get("message") if isinstance(error, dict) else error
            raise UpstreamError(f"/api/workspace/points/daily-check-in: {message}", status)
        return payload

    def quota(self, session: str, proxy: Optional[str] = None) -> Dict[str, Any]:
        """→ ``{balance, daily_balance, available}``."""
        payload = self.points_records(session, page_size=1, proxy=proxy)
        data = payload.get("data") or {}
        out = {
            "balance": data.get("balance"),
            "daily_balance": data.get("dailyBalance"),
            "available": data.get("availableBalance"),
        }
        # 业务码级登录失效（HTTP 仍 200，实测 code=100002 desc=登录已失效）：
        # 透传给 refresh_quota_light 做面板红牌，**不抛异常**——签到等其它
        # 端点可能仍可用，不能按 401 清 session（2026-10-18 loomy-6579 实锤）。
        code, desc = payload.get("code"), str(payload.get("desc") or "")
        if code == 100002 or "登录已失效" in desc:
            out["_biz_code"] = code
            out["_biz_desc"] = desc
        return out

    def points_breakdown(self, session: str, proxy: Optional[str] = None,
                         max_pages: int = 10) -> Dict[str, Any]:
        """积分构成：额度分桶 + 最近流水 + 各模型实测单价。

        上游 ``points/records`` 的真实字段（实测）::

            ledgerId / modelName / direction(debit|credit) / description /
            createdAt / pointsActual / consumeSource / balanceBefore /
            balanceAfter / dailyCycleDate

        ``modelName + pointsActual`` 正好能统计每个模型的**实际积分单价**，
        比 multiplier 档位更贴近用户账单。

        注意：上游只认 **camelCase 的 pageSize** —— 旧代码传下划线
        ``page_size`` 被静默忽略、回落默认 20（实测踩坑）。正确传
        ``pageSize=100`` 一页能拿 100 条，翻页聚合覆盖最近 500 条，
        否则默认模型一直被面板轮询刷屏，会把其他模型的扣费记录全部
        挤出窗口，前端就全显示「暂无流水」。
        """
        out_records: List[Dict[str, Any]] = []
        by_model: Dict[str, List[int]] = {}
        seen: set = set()
        total: Any = None
        first_data: Dict[str, Any] = {}
        for page_no in range(1, max_pages + 1):
            payload = self.points_records(session, page_size=100,
                                          page_no=page_no, proxy=proxy)
            data = payload.get("data") or {}
            if page_no == 1:
                first_data = data
                total = data.get("total")
            records = (data.get("list") or data.get("records")
                       or data.get("items")) or []
            for item in records:
                if not isinstance(item, dict):
                    continue
                lid = item.get("ledgerId")
                key = lid if lid is not None else (
                    item.get("createdAt"), item.get("modelName"),
                    item.get("pointsActual"))
                if key in seen:                      # 翻页期间的重复条目
                    continue
                seen.add(key)
                out_records.append({
                    "direction": item.get("direction") or "",
                    "source": item.get("consumeSource") or "",
                    "model": item.get("modelName") or "",
                    "points": item.get("pointsActual") or 0,
                    "balance_after": item.get("balanceAfter"),
                    "time": item.get("createdAt") or "",
                    "desc": (item.get("description") or "")[:80],
                })
                if item.get("direction") == "debit" and item.get("modelName"):
                    by_model.setdefault(item["modelName"], []).append(
                        item.get("pointsActual") or 0)
            # 终止：整页读完 / 已抓完全部（total 为上游权威条数）
            if len(records) < 100:
                break
            if isinstance(total, int) and len(out_records) >= total:
                break
        pricing = {
            m: {"calls": len(v), "min": min(v), "max": max(v),
                "avg": round(sum(v) / len(v), 2)}
            for m, v in sorted(by_model.items())
        }
        data = first_data
        return {
            "balance": data.get("balance"),
            "daily_balance": data.get("dailyBalance"),
            "available": data.get("availableBalance"),
            "total": data.get("totalBalance"),
            "expiring": data.get("expiringBalance"),
            "daily_quota": data.get("dailyQuota"),
            "daily_consumed": data.get("dailyConsumed"),
            "records": out_records,
            "records_total": total,
            "model_pricing": pricing,
        }

    # -- 每日签到（每天首次登录发放奖励；重复调用幂等返回 alreadyProcessed） --

    def points_first_login(self, session: str, proxy: Optional[str] = None,
                           invite_code: str = "",
                           device_id: str = "") -> Dict[str, Any]:
        """触发 ``POST /points/first-login``。

        客户端语义：带 ``inviteCode`` 时**必须**同时带 ``deviceId``
        （校园风控设备号），两者成对出现。

        成功响应的 ``data``（实测）::

            alreadyProcessed   今天是否已处理（true = 已经领过）
            currentBalance / permanentBalance / dailyBalance / dailyQuota
            dailyConsumed / dailyCycleDate
            registerReward / inviteeReward / inviterReward / invitationCodes
        """
        body: Dict[str, Any] = {}
        if str(invite_code or "").strip():
            body["inviteCode"] = str(invite_code).strip()
            if str(device_id or "").strip():
                body["deviceId"] = str(device_id).strip()
        code, _headers, raw = self.call(session, "points/first-login", body,
                                        method="POST", proxy=proxy)
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise UpstreamError(f"/points/first-login 响应不是 JSON: {raw[:120]!r}",
                                code) from exc
        if code != 200:
            raise UpstreamError(f"/points/first-login HTTP {code}", code)
        return payload

    # -- 平台任务（来源：客户端 points-service.js） ----------------------

    def redeem_code(self, session: str, code: str,
                    proxy: Optional[str] = None) -> Dict[str, Any]:
        """兑换积分码：``POST /points/redemption-codes/redeem`` body={code}。"""
        code, _h, raw = self.call(session, "points/redemption-codes/redeem",
                                  {"code": str(code or "").strip()},
                                  method="POST", proxy=proxy)
        return self._json("/points/redemption-codes/redeem", code, raw)

    def bind_invite_code(self, session: str, invite_code: str,
                         device_id: str = "",
                         proxy: Optional[str] = None) -> Dict[str, Any]:
        """绑定邀请码：``POST /points/activation`` body={inviteCode, deviceId?}。

        客户端 ``bindInviteCode`` 在有 campus device id 时会一并上报。"""
        body: Dict[str, Any] = {"inviteCode": str(invite_code or "").strip()}
        if str(device_id or "").strip():
            body["deviceId"] = str(device_id).strip()
        code, _h, raw = self.call(session, "points/activation", body,
                                  method="POST", proxy=proxy)
        return self._json("/points/activation", code, raw)

    def query_activation(self, session: str,
                         proxy: Optional[str] = None) -> Dict[str, Any]:
        """激活状态：``GET /points/activation``。"""
        code, _h, raw = self.call(session, "points/activation", None,
                                  method="GET", proxy=proxy)
        return self._json("/points/activation", code, raw)

    def _json(self, what: str, code: int, raw: bytes) -> Dict[str, Any]:
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except ValueError as exc:
            raise UpstreamError(f"{what} 响应不是 JSON: {raw[:120]!r}", code) from exc
        if code != 200:
            raise UpstreamError(f"{what} HTTP {code}", code)
        return payload

    # -- request passthrough -------------------------------------------

    def call(self, session: str, suffix: str, payload: Dict[str, Any],
             extra_headers: Optional[Dict[str, str]] = None,
             method: str = "POST", proxy: Optional[str] = None,
             timeout: Optional[float] = None) -> Tuple[int, Dict[str, str], bytes]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload else None
        return http_request(
            self._url(suffix), method=method, headers=self._headers(session, extra_headers),
            body=body,
            # 默认保持 3600s：非流式是单次回包，sock timeout 就是总时长，
            # 改默认等于给所有没传超时的调用方加总时限——那是新增限制，
            # 不许顺手加。需要短时限的调用方显式传（聊天 core 已传
            # request_timeout 120s；生图与 _messages 非流式显式传 3600）。
            timeout=float(timeout if timeout is not None
                          else (self.cfg.get("timeout") or 3600)),
            proxy=self._proxy(proxy))

    def stream(self, session: str, suffix: str, payload: Dict[str, Any],
               extra_headers: Optional[Dict[str, str]] = None,
               proxy: Optional[str] = None,
               timeout: Optional[float] = None,
               first_timeout: Optional[float] = None,
               force_fresh: bool = False, heartbeat=None,
               ping_interval: float = 15.0,
               write_timeout: Optional[float] = None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        return open_stream(
            self._url(suffix), method="POST",
            headers=self._headers(session, extra_headers), body=body,
            # sock timeout 沿用到后续每次 resp.read() —— 默认
            # stream_idle_timeout（120s）即「单次 read 无数据 120s 判死」，
            # 上游流中途卡死/断流不再挂 3600s；数据持续流动时总时长不限，
            # 长任务不受影响。之前默认 3600s。
            timeout=float(timeout if timeout is not None
                          else (self.cfg.get("stream_idle_timeout") or 120)),
            # 等响应头的总预算（调用方按 prompt 大小缩放，见 server
            # _open_budget）；heartbeat 不为空时等头期间回调保活。
            first_timeout=first_timeout,
            force_fresh=force_fresh,
            heartbeat=heartbeat, ping_interval=ping_interval,
            write_timeout=write_timeout,
            proxy=self._proxy(proxy))

    @staticmethod
    def live_socket(conn, resp=None):
        """流连接正在用的 socket（读块 / select 用）。

        上游 keep-alive 时是 ``conn.sock``；上游回了 ``Connection: close``
        时 CPython 的 ``getresponse()`` 会把 socket 从 conn 上摘掉
        （``conn.sock`` 为 None），socket 只剩 ``resp.fp.raw._sock``
        这一条引用。两条都取不到时返回 None。
        """
        sock = getattr(conn, "sock", None)
        if sock is None and resp is not None:
            raw = getattr(getattr(resp, "fp", None), "raw", None)
            sock = getattr(raw, "_sock", None)
        return sock

    @staticmethod
    def set_stream_timeout(conn, seconds: float, resp=None) -> None:
        """把流连接的 socket 超时改成给定秒数（心跳循环用短时限轮询）。

        socket 有两条引用，取哪条看上游回了什么（见 ``live_socket``）。
        2026-12-06 实测：只改 ``conn.sock`` 时，``Connection: close``
        的上游会让设置静默失败，首块等待仍用 first_timeout（0.5s）
        超时，而不是 idle（5s），慢 prefill 照样被砍。
        """
        sock = ModelGateway.live_socket(conn, resp)
        try:
            if sock is not None:
                sock.settimeout(float(seconds))
        except Exception:                           # noqa: BLE001
            pass

    def stream_open(self, session: str, suffix: str, payload: Dict[str, Any],
                    extra_headers: Optional[Dict[str, str]] = None,
                    proxy: Optional[str] = None,
                    timeout: Optional[float] = None,
                    first_timeout: Optional[float] = None, heartbeat=None,
                    ping_interval: float = 15.0,
                    write_timeout: Optional[float] = None):
        """只打开流、等响应头，不读首块——供直通式流式路用。

        等头预算由调用方按 prompt 大小缩放（大 prompt 上游回头慢是
        prefill，不是连接已死）；200 一到，首块等待由调用方接管
        （发头 + 心跳），不在这里砍掉慢 prefill。
        """
        return self.stream(
            session, suffix, payload, extra_headers,
            proxy=proxy, timeout=timeout, first_timeout=first_timeout,
            heartbeat=heartbeat, ping_interval=ping_interval,
            write_timeout=write_timeout)

    def stream_probed(self, session: str, suffix: str, payload: Dict[str, Any],
                      extra_headers: Optional[Dict[str, str]] = None,
                      proxy: Optional[str] = None,
                      timeout: Optional[float] = None,
                      first_timeout: Optional[float] = None):
        """打开流并读到首块才算成功（聚合路专用：非流式长任务内部转流式取数）。

        两段时限，分开算——2026-12-06 15:48 实测推翻了上一版的 20s 首块
        探测：6K prompt 的首字在好账号上约 10s，但 32K prompt 的首字
        在三个账号上全超 30s（上游 504 + 读超时），20s 探测把“慢 prefill”
        全砍成了 502，根本等不到首字。正确的分法：
        - 响应头用短时限（默认 20s，``stream_first_chunk_timeout``）：头
          不到 = 连接已死，立即 failover；
        - 首块用稳态时限（``stream_idle_timeout``，默认 120s）：头到了说
          明请求已被接受，慢 prefill 是合法的，耐心等；聚合路的客户端
          由 ``_run_with_keepalive`` 的空白保活顶着，不会断开。
        直通式流式路（chat / Anthropic）不用这个方法，改走
        ``stream_open`` + 心跳循环：发头后每 15s 发 ``: ping``，首块
        等满 120s 预算，客户端不断开。

        成功返回 ``(conn, resp, first_chunk)``，socket 超时已是稳态时限；
        非 200 时返回 ``(conn, resp, b"")``（不探测，调用方按状态码走
        现有重试）；失败时连接已关闭，抛 UpstreamError（504），调用方
        按现有逻辑换账号。
        """
        idle = float(timeout if timeout is not None
                     else (self.cfg.get("stream_idle_timeout") or 120))
        first = float(first_timeout if first_timeout is not None
                      else (self.cfg.get("stream_first_chunk_timeout") or 20))
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            try:
                conn, resp = self.stream(
                    session, suffix, payload, extra_headers,
                    proxy=proxy, timeout=idle, first_timeout=first,
                    force_fresh=(attempt == 1))
            except Exception as exc:                    # noqa: BLE001
                # 打开就失败：池化连接在 getresponse 时超时/断开，
                # open_stream 内部已用新连接重试过一次；再失败就是上游
                # 真有问题，交给调用方换账号。
                raise UpstreamError(f"stream 连接异常：{exc}", 504) from exc
            if resp.status != 200:
                return conn, resp, b""
            pooled = bool(getattr(conn, "_loomy_pooled", False))
            # 首块用稳态时限等：响应头已到，慢 prefill 合法，不砍。
            self.set_stream_timeout(conn, idle, resp)
            try:
                first_chunk = resp.read(4096)
            except (TimeoutError, ConnectionError, OSError) as exc:
                try:
                    conn.close()
                except Exception:                       # noqa: BLE001
                    pass
                last_exc = exc
                if attempt == 0 and pooled:
                    continue  # 同一账号换新连接再试一次
                raise UpstreamError(f"stream 首字节超时/异常：{exc}", 504) from exc
            if not first_chunk:
                try:
                    conn.close()
                except Exception:                       # noqa: BLE001
                    pass
                last_exc = RuntimeError("stream empty")
                if attempt == 0 and pooled:
                    continue
                raise UpstreamError("stream 空流", 504)
            return conn, resp, first_chunk
        raise UpstreamError(f"stream 首字节超时/异常：{last_exc}", 504)


    def release_stream(self, conn, resp, suffix: str,
                       proxy: Optional[str] = None, clean: bool = False):
        """Finish a stream connection: pool it again on clean EOF, else close.

        ``clean`` must only be True when the body was read to EOF — see
        :func:`httpc.release_stream`. Callers pass it from the read loop's
        EOF break, never from error/cancel paths.
        """
        try:
            hdrs = dict(resp.getheaders()) if resp is not None else {}
        except Exception:                                   # noqa: BLE001
            hdrs = {}
        http_release_stream(conn, self._url(suffix), self._proxy(proxy),
                            clean, hdrs)


def extract_usage(obj: Any) -> Dict[str, Any]:
    """Usage/points accounting that tolerates missing fields."""
    if not isinstance(obj, dict):
        return {}
    usage = obj.get("usage")
    return usage if isinstance(usage, dict) else {}


def sse_usage(line: bytes, sink: Dict[str, Any]) -> None:
    """Fold ``usage`` out of one SSE line into ``sink`` (last write wins)."""
    if not line.startswith(b"data:"):
        return
    chunk = line[5:].strip()
    if not chunk or chunk == b"[DONE]":
        return
    try:
        obj = json.loads(chunk)
    except Exception:                                   # noqa: BLE001
        return
    usage = extract_usage(obj)
    if usage:
        sink.update(usage)


def human_usage(usage: Dict[str, Any]) -> str:
    parts = []
    if usage.get("prompt_tokens") is not None or usage.get("completion_tokens") is not None:
        parts.append(f"tok={usage.get('prompt_tokens')}/{usage.get('completion_tokens')}")
    reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    if reasoning:
        parts.append(f"think={reasoning}")
    if usage.get("points_consumed") is not None:
        parts.append(f"points={usage['points_consumed']}")
    return " ".join(parts)


def now() -> int:
    return int(time.time())
