"""流式连接复用：open_stream + release_stream 的池化行为。

2026-12-03 实测：华为 → loomyad 全新 HTTPS 连接 1.35–1.98s/次，
而流式调用每次都建新连接。修法：open_stream 也走连接池，
只有读到 EOF 的流才回池（clean=True），半读/异常/取消一律关闭，
否则下次捞出来会读到残留字节。
"""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from loomy2api import httpc


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    connections = 0
    requests = 0

    def log_message(self, *a):  # noqa: D102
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


if __name__ == "__main__":
    unittest.main()
