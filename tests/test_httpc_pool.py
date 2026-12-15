"""流式连接复用：open_stream + release_stream 的池化行为。

2026-12-03 实测：华为 → loomyad 全新 HTTPS 连接 1.35–1.98s/次，
而流式调用每次都建新连接。修法：open_stream 也走连接池，
只有读到 EOF 的流才回池（clean=True），半读/异常/取消一律关闭，
否则下次捞出来会读到残留字节。

2026-12-06 补充：1017 流式两次在 119s/127s 内零字节。池子里躺了
很久的连接可能被中间设备悄悄丢掉而不发 FIN，探针看不出来——加
闲置上限（60s）+ 首字节探测时限（first_timeout）。
"""
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from loomy2api import httpc
from loomy2api.upstream import ModelGateway, UpstreamError


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    connections = 0
    requests = 0

    def log_message(self, *a):  # noqa: D102
        pass

    def handle_error(self, request, client_address):  # noqa: D102
        # /slow 测试里客户端 0.5s 就断开了，handler 3 秒后写回会 BrokenPipe，
        # 是预期内的噪音，不打印 traceback
        pass

    def handle(self):
        type(self).connections += 1
        super().handle()

    def _send(self, body: bytes):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        type(self).requests += 1
        self._send(b'{"ok": true}')

    def do_POST(self):
        type(self).requests += 1
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            self.rfile.read(n)
        if self.path == "/slow":
            # 首字节故意拖 3 秒：探测时限必须比它先到
            time.sleep(3)
        if self.path == "/slow-chunk":
            # 响应头立刻发，首块拖 2 秒：模拟慢 prefill（头快、首字慢）。
            # stream_probed 的首块等待必须用稳态时限，不能用 first_timeout 砍。
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            time.sleep(2)
            self.wfile.write(b'data: {"x": 1}\n\ndata: [DONE]\n\n')
            self.wfile.flush()
            return
        if self.path == "/empty":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/busy":
            self.send_response(429)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        self._send(b'data: {"x": 1}\n\ndata: [DONE]\n\n')


class PoolTest(unittest.TestCase):
    def setUp(self):
        _Handler.connections = 0
        _Handler.requests = 0
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.port}/stream"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_request_reuses_pooled_connection(self):
        httpc.request(self.url, method="GET")
        httpc.request(self.url, method="GET")
        self.assertEqual(_Handler.connections, 1)
        self.assertEqual(_Handler.requests, 2)

    def test_stream_reuses_after_clean_release(self):
        conn, resp = httpc.open_stream(self.url, method="POST", body=b"{}")
        self.assertEqual(resp.read(), b'data: {"x": 1}\n\ndata: [DONE]\n\n')
        httpc.release_stream(conn, self.url, "", True,
                             dict(resp.getheaders()))
        conn2, resp2 = httpc.open_stream(self.url, method="POST", body=b"{}")
        body2 = resp2.read()
        httpc.release_stream(conn2, self.url, "", True,
                             dict(resp2.getheaders()))
        self.assertEqual(_Handler.connections, 1)
        self.assertEqual(_Handler.requests, 2)
        self.assertEqual(body2, b'data: {"x": 1}\n\ndata: [DONE]\n\n')

    def test_stream_no_reuse_after_dirty_release(self):
        conn, resp = httpc.open_stream(self.url, method="POST", body=b"{}")
        resp.read(5)  # 只读一半：连接里还有残留字节
        httpc.release_stream(conn, self.url, "", False,
                             dict(resp.getheaders()))
        conn2, resp2 = httpc.open_stream(self.url, method="POST", body=b"{}")
        body2 = resp2.read()
        httpc.release_stream(conn2, self.url, "", True,
                             dict(resp2.getheaders()))
        self.assertEqual(_Handler.connections, 2)
        self.assertEqual(body2, b'data: {"x": 1}\n\ndata: [DONE]\n\n')

    def test_stream_reuses_when_server_closes(self):
        # 上游已发 FIN：_checkin 探针会丢弃，不回池，下次建新连接也不报错
        conn, resp = httpc.open_stream(self.url, method="POST", body=b"{}")
        resp.read()
        conn.close()  # 模拟对端已关
        httpc.release_stream(conn, self.url, "", True,
                             dict(resp.getheaders()))
        conn2, resp2 = httpc.open_stream(self.url, method="POST", body=b"{}")
        self.assertEqual(resp2.read(), b'data: {"x": 1}\n\ndata: [DONE]\n\n')
        httpc.release_stream(conn2, self.url, "", True,
                             dict(resp2.getheaders()))

    def test_pool_drops_idle_connection(self):
        # 池内连接闲置超过上限：不再复用，直接建新连接
        conn, resp = httpc.open_stream(self.url, method="POST", body=b"{}")
        resp.read()
        httpc.release_stream(conn, self.url, "", True,
                             dict(resp.getheaders()))
        key = httpc._pool_key(self.url, "")
        with httpc._POOL_LOCK:
            old = httpc._POOL[key]
            httpc._POOL[key] = [(c, t - 3600) for c, t in old]
        conn2, resp2 = httpc.open_stream(self.url, method="POST", body=b"{}")
        resp2.read()
        httpc.release_stream(conn2, self.url, "", True,
                             dict(resp2.getheaders()))
        self.assertEqual(_Handler.connections, 2)
        self.assertEqual(_Handler.requests, 2)

    def test_force_fresh_bypasses_pool(self):
        conn, resp = httpc.open_stream(self.url, method="POST", body=b"{}")
        resp.read()
        httpc.release_stream(conn, self.url, "", True,
                             dict(resp.getheaders()))
        conn2, resp2 = httpc.open_stream(self.url, method="POST", body=b"{}",
                                          force_fresh=True)
        resp2.read()
        httpc.release_stream(conn2, self.url, "", True,
                             dict(resp2.getheaders()))
        self.assertEqual(_Handler.connections, 2)

    def test_open_stream_first_timeout_fires_early(self):
        # /slow 3 秒才回响应头：first_timeout=0.5 必须 1.5 秒内就报错，
        # 而不是等满 timeout（120s）——2026-12-06 故障就是等满了才动
        slow = self.url.replace("/stream", "/slow")
        started = time.time()
        with self.assertRaises(Exception):
            httpc.open_stream(slow, method="POST", body=b"{}",
                              timeout=120, first_timeout=0.5)
        self.assertLess(time.time() - started, 1.5)

    def test_open_stream_heartbeat_pings_during_header_wait(self):
        # /slow 3 秒才回响应头：heartbeat 模式下等头期间每 0.5s 回调
        # 一次（调用方借此给下游发保活），头到后正常返回。
        slow = self.url.replace("/stream", "/slow")
        pings = []
        conn, resp = httpc.open_stream(
            slow, method="POST", body=b"{}", timeout=120, first_timeout=10,
            heartbeat=lambda: pings.append(time.time()) or True,
            ping_interval=0.5)
        self.assertEqual(resp.status, 200)
        self.assertGreaterEqual(len(pings), 3)
        resp.read()
        conn.close()

    def test_open_stream_heartbeat_client_gone_aborts(self):
        slow = self.url.replace("/stream", "/slow")
        started = time.time()
        with self.assertRaises(httpc.ClientGone):
            httpc.open_stream(slow, method="POST", body=b"{}", timeout=120,
                              first_timeout=30, heartbeat=lambda: False,
                              ping_interval=0.3)
        self.assertLess(time.time() - started, 2.0)

    def test_stream_probed_returns_first_chunk_and_restores_timeout(self):
        gw = ModelGateway({"upstream": f"http://127.0.0.1:{self.port}",
                           "stream_idle_timeout": 120,
                           "stream_first_chunk_timeout": 20})
        conn, resp, first = gw.stream_probed("sess", "stream", {"m": 1})
        # 本地假上游一次发完整个体：首块就是全部内容
        self.assertEqual(first, b'data: {"x": 1}\n\ndata: [DONE]\n\n')
        self.assertEqual(resp.read(), b"")
        # 首块到手后 socket 超时恢复成稳态时限
        self.assertEqual(conn.sock.gettimeout(), 120)
        gw.release_stream(conn, resp, "stream", None, clean=True)

    def test_stream_probed_slow_first_byte_raises_504_fast(self):
        gw = ModelGateway({"upstream": f"http://127.0.0.1:{self.port}",
                           "stream_idle_timeout": 120,
                           "stream_first_chunk_timeout": 0.5})
        slow = "slow"
        started = time.time()
        with self.assertRaises(UpstreamError) as ctx:
            gw.stream_probed("sess", slow, {"m": 1})
        self.assertEqual(ctx.exception.status, 504)
        self.assertLess(time.time() - started, 2.0)

    def test_stream_probed_patient_first_chunk(self):
        # /slow-chunk 头立刻到、首块拖 2 秒：first_timeout=0.5 只约束
        # 响应头，首块用 idle=5 耐心等，必须成功（2026-12-06 实测：
        # 32K prompt 首字超 30s，旧的 20s 首块探测把慢 prefill 全砍了）。
        gw = ModelGateway({"upstream": f"http://127.0.0.1:{self.port}",
                           "stream_idle_timeout": 5,
                           "stream_first_chunk_timeout": 0.5})
        conn, resp, first = gw.stream_probed("sess", "slow-chunk", {"m": 1})
        self.assertEqual(first, b'data: {"x": 1}\n\ndata: [DONE]\n\n')
        self.assertEqual(resp.read(), b"")
        gw.release_stream(conn, resp, "slow-chunk", None, clean=True)

    def test_stream_probed_first_chunk_idle_timeout_raises_504(self):
        # 首块 2 秒才来，idle=1 等不到：抛 504（池化连接会先在同一账号
        # 上用新连接再试一次，所以总耗时约 2 秒）。
        gw = ModelGateway({"upstream": f"http://127.0.0.1:{self.port}",
                           "stream_idle_timeout": 1,
                           "stream_first_chunk_timeout": 0.5})
        with self.assertRaises(UpstreamError) as ctx:
            gw.stream_probed("sess", "slow-chunk", {"m": 1})
        self.assertEqual(ctx.exception.status, 504)

    def test_stream_probed_empty_stream_raises_504(self):
        gw = ModelGateway({"upstream": f"http://127.0.0.1:{self.port}"})
        with self.assertRaises(UpstreamError) as ctx:
            gw.stream_probed("sess", "empty", {"m": 1})
        self.assertEqual(ctx.exception.status, 504)
        self.assertIn("空流", str(ctx.exception))

    def test_stream_probed_non_200_returns_without_probe(self):
        gw = ModelGateway({"upstream": f"http://127.0.0.1:{self.port}"})
        conn, resp, first = gw.stream_probed("sess", "busy", {"m": 1})
        self.assertEqual(resp.status, 429)
        self.assertEqual(first, b"")
        conn.close()


if __name__ == "__main__":
    unittest.main()
