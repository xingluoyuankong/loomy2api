"""Thin HTTP helpers (stdlib only) with explicit proxy support.

``urllib`` reads ``http_proxy`` / ``https_proxy`` implicitly, which is usually
the opposite of what you want here: the upstreams are domestic Chinese
endpoints, so the default is *direct* and a proxy must be configured on
purpose.
"""

from __future__ import annotations

import json
import select
import socket
import ssl
import time
from http.client import HTTPConnection, HTTPSConnection
import threading
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

__all__ = ["request", "open_stream", "release_stream", "HttpResult",
           "ClientGone"]


class ClientGone(Exception):
    """heartbeat 回调报告下游客户端已断开：放弃本次打开，不再重试。"""

_SSL_CTX = None
_SSL_LOCK = threading.Lock()

def _ssl_context():
    global _SSL_CTX
    if _SSL_CTX is None:
        with _SSL_LOCK:
            if _SSL_CTX is None:
                _SSL_CTX = ssl.create_default_context()
    return _SSL_CTX

_POOL_LOCK = threading.Lock()
_POOL = {}  # key -> [(conn, checked_in_monotonic), ...]
_POOL_MAX_PER_HOST = 8
# 池内连接闲置超过这个时间不再复用。2026-12-06 实锤：1017 流式两次在
# 119s/127s 内零字节、客户端先断开——最可疑的就是池子里躺了很久的连接
# 被中间设备悄悄丢掉而不发 FIN，_sock_dead 探针看不出来，请求发进去就
# 石沉大海。流量稀疏时池子基本是空的（本来也复用不上），高峰突发时连接
# 都是新鲜的，所以这个上限几乎不损失复用收益。
_POOL_MAX_IDLE_SECONDS = 60

def _pool_key(url, proxy):
    u = _split(url)
    return (u.scheme, u.hostname, u.port or (443 if u.scheme == "https" else 80), proxy or "")

def _sock_dead(sock) -> bool:
    """True if the peer has already closed this connection.

    Non-blocking probe: readable + ``recv(MSG_PEEK)`` returning ``b""``
    means the peer sent FIN. No data pending and not readable means alive.
    Any error means unusable. Used to keep dead keep-alive connections
    out of the pool (they used to pile up as CLOSE-WAIT and fail once
    on reuse before the retry path kicked in).
    """
    if sock is None:
        return True
    try:
        r, _, _ = select.select([sock], [], [], 0)
        if not r:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except Exception:
        return True


def _checkout(key, timeout):
    with _POOL_LOCK:
        lst = _POOL.get(key)
        while lst:
            conn, checked_in = lst.pop()
            if time.monotonic() - checked_in > _POOL_MAX_IDLE_SECONDS:
                # 闲置太久：中间设备可能已悄悄丢掉这条连接而不发 FIN，
                # 探针看不出来；直接丢掉，别拿它发请求。
                try:
                    conn.close()
                except Exception:
                    pass
                continue
            if not _sock_dead(getattr(conn, "sock", None)):
                break
            try:
                conn.close()
            except Exception:
                pass
        else:
            return None
    try:
        if getattr(conn, "sock", None) is not None:
            conn.sock.settimeout(timeout)
    except Exception:
        pass
    return conn

def _checkin(key, conn, resp_headers):
    try:
        if getattr(conn, "sock", None) is None:
            return
        if _sock_dead(conn.sock):
            # 对端已关：别放回池子，否则下次捞出来先失败一次再重试。
            conn.close()
            return
        if "close" in str(resp_headers.get("Connection", "")).lower():
            conn.close()
            return
        with _POOL_LOCK:
            lst = _POOL.setdefault(key, [])
            if len(lst) >= _POOL_MAX_PER_HOST:
                conn.close()
            else:
                lst.append((conn, time.monotonic()))
    except Exception:
        try:
            conn.close()
        except Exception:
            pass

HttpResult = Tuple[int, Dict[str, str], bytes]


def _split(url: str):
    u = urlparse(url)
    if u.scheme not in ("http", "https"):
        raise ValueError(f"unsupported URL scheme: {url}")
    return u


def _connect(url: str, timeout: float, proxy: str = "") -> HTTPConnection:
    """Open a connection, honouring ``proxy`` (``http://host:port``)."""
    u = _split(url)
    if proxy:
        p = _split(proxy)
        if u.scheme == "https":
            # CONNECT tunnel
            conn = HTTPSConnection(u.hostname, u.port or 443, timeout=timeout,
                                   context=_ssl_context())
            conn.set_tunnel(u.hostname, u.port or 443,
                            headers={"Proxy-Connection": "keep-alive"})
            return conn
        return HTTPConnection(p.hostname, p.port or 80, timeout=timeout)
    if u.scheme == "https":
        return HTTPSConnection(u.hostname, u.port or 443, timeout=timeout,
                               context=_ssl_context())
    return HTTPConnection(u.hostname, u.port or 80, timeout=timeout)


def _path_with_query(url: str) -> str:
    u = _split(url)
    return u.path + (f"?{u.query}" if u.query else "")


def _proxy_scheme_ok(url: str, proxy: str) -> bool:  # pragma: no cover - helper
    return bool(proxy)


def request(url: str, *, method: str = "GET", headers: Optional[dict] = None,
            body: Optional[bytes] = None, timeout: float = 30,
            proxy: str = "") -> HttpResult:
    """Blocking request, reusing a pooled keep-alive connection when possible."""
    key = _pool_key(url, proxy) if not proxy else None
    conn = _checkout(key, timeout) if key else None
    pooled = conn is not None
    if conn is None:
        conn = _connect(url, timeout, proxy)
    try:
        conn.request(method, _path_with_query(url), body=body,
                     headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        hdrs = {k: v for k, v in resp.getheaders()}
        if key:
            _checkin(key, conn, hdrs)
        else:
            conn.close()
        return resp.status, hdrs, data
    except Exception:
        try:
            conn.close()
        except Exception:
            pass
        if pooled:
            conn = _connect(url, timeout, proxy)
            conn.request(method, _path_with_query(url), body=body,
                         headers=headers or {})
            resp = conn.getresponse()
            data = resp.read()
            hdrs = {k: v for k, v in resp.getheaders()}
            if key:
                _checkin(key, conn, hdrs)
            else:
                conn.close()
            return resp.status, hdrs, data
        raise


def open_stream(url: str, *, method: str = "POST", headers: Optional[dict] = None,
                body: Optional[bytes] = None, timeout: float = 120,
                first_timeout: Optional[float] = None, proxy: str = "",
                force_fresh: bool = False, heartbeat=None,
                ping_interval: float = 15.0,
                write_timeout: Optional[float] = None):
    """Open a connection without consuming the body → ``(conn, response)``.

    Reuses a pooled keep-alive connection when one is available (no proxy),
    so streamed calls skip the ~1.4s fresh TLS handshake (2026-12-03 实测：
    华为 → loomyad 全新连接 1.35–1.98s/次）。The caller owns both objects
    and must finish them with :func:`release_stream` — clean EOF pools the
    connection again, anything else closes it.

    三段时限分开算（2026-12-15 实锤：旧版一段 20s 统管连接+上传+等头，
    大 prompt 上传停顿或上游迟迟不回头就全砍成 504，72 小时 stream
    44 次尝试 0 成功、非流式却能通）：

    - 连接/握手：``min(first_timeout, 30s)``，失败自动换一条新连接重试
      一次（握手超时是链路抖动，与账号无关）；
    - 上传请求体：``write_timeout``（默认等于 ``first_timeout``）的
      per-send 停顿上限；
    - 等响应头：``first_timeout`` 总预算。``heartbeat`` 不为空时用
      select 等待、每 ``ping_interval`` 秒回调一次（调用方借此向已发头
      的下游客户端发保活字节）；回调返回 False 抛 :class:`ClientGone`。
      池化连接的等头预算封顶 45s——死连接要尽快发现并换新连接重试，
      不能陪它等满大 prompt 的长预算。

    返回的连接上挂 ``_loomy_pooled``（这次是否用了池化连接），供调用方
    在日志和重试决策里用。返回时 socket 超时停在等头预算的剩余值，
    调用方读首块前应改成稳态时限（``timeout``）。
    """
    key = _pool_key(url, proxy) if not proxy else None
    header_budget = (float(first_timeout) if first_timeout is not None
                     else float(timeout))
    write_budget = (float(write_timeout) if write_timeout is not None
                    else header_budget)
    connect_budget = min(header_budget, 30.0)
    path = _path_with_query(url)

    def fresh_conn():
        last: Optional[Exception] = None
        for _ in range(2):
            conn = _connect(url, connect_budget, proxy)
            try:
                conn.connect()
                return conn
            except Exception as exc:                    # noqa: BLE001
                last = exc
                try:
                    conn.close()
                except Exception:                       # noqa: BLE001
                    pass
        raise last  # type: ignore[misc]

    def attempt(conn, pooled: bool):
        sock = getattr(conn, "sock", None)
        if sock is not None:
            try:
                sock.settimeout(write_budget)
            except Exception:                           # noqa: BLE001
                pass
        conn.request(method, path, body=body, headers=headers or {})
        budget = min(header_budget, 45.0) if pooled else header_budget
        if heartbeat is not None and sock is not None:
            deadline = time.monotonic() + budget
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"上游响应头 {budget:.0f}s 未到 / header wait timed out")
                r, _, _ = select.select([sock], [], [],
                                        min(float(ping_interval), remaining))
                if r:
                    break
                if heartbeat() is False:
                    raise ClientGone("client disconnected during header wait")
            try:
                sock.settimeout(max(1.0, deadline - time.monotonic()))
            except Exception:                           # noqa: BLE001
                pass
        elif sock is not None:
            try:
                sock.settimeout(budget)
            except Exception:                           # noqa: BLE001
                pass
        return conn.getresponse()

    conn = None
    pooled = False
    if key and not force_fresh:
        conn = _checkout(key, write_budget)
        pooled = conn is not None
    if conn is None:
        conn = fresh_conn()
    try:
        resp = attempt(conn, pooled)
    except ClientGone:
        try:
            conn.close()
        except Exception:                               # noqa: BLE001
            pass
        raise
    except Exception:
        try:
            conn.close()
        except Exception:                               # noqa: BLE001
            pass
        if not pooled:
            raise
        # 池子里捞出来的死连接：换一条新的再试一次（与 request 同款；
        # _sock_dead 探针已拦住大多数，漏网的在这里兜底）。
        conn = fresh_conn()
        pooled = False
        resp = attempt(conn, False)
    try:
        conn._loomy_pooled = pooled
    except Exception:                                   # noqa: BLE001
        pass
    return conn, resp

def release_stream(conn, url: str, proxy: str, clean: bool,
                   resp_headers: Optional[Dict[str, str]] = None) -> None:
    """Finish a stream connection: pool it again, or close it.

    Only pass ``clean=True`` when the response body was read to EOF
    (``resp.read()`` returned ``b""``). A half-read stream still has
    unread bytes buffered and must never be pooled — the next checkout
    would read stale SSE data. Errors, cancels and client disconnects
    are all ``clean=False``.
    """
    if conn is None:
        return
    if not clean or proxy:
        try:
            conn.close()
        except Exception:
            pass
        return
    try:
        _checkin(_pool_key(url, proxy), conn, resp_headers or {})
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def json_body(obj) -> Tuple[bytes, Dict[str, str]]:
    payload = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return payload, {"Content-Type": "application/json; charset=utf-8",
                     "Content-Length": str(len(payload))}
