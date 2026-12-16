"""真流式 + 心跳 + Responses 流式：网关级端到端测试。

2026-12-06 第二轮优化：
- chat / Anthropic 直通流式：发头后立刻一个 ``: ping``，首块等待
  每 ping_interval 发一个保活，慢 prefill（头快、首字慢）不再被砍；
- Responses ``stream=true``：真流式，首帧一到就发事件，不再整条
  聚合完才回放；
- ``_use_keepalive_path``：大 prompt 小 cap 也走保活路。
"""
from __future__ import annotations

import http.client
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from loomy2api.server import (Gateway, Handler, Server, _open_budget,
                              _use_keepalive_path)
from tests.support import FakeUpstream, make_config, write_accounts


class _Harness:
    """Fake 上游 + 真网关，cfg 可注入流式时限（心跳间隔调小以便测试）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.upstream = FakeUpstream()
        base = self.upstream.start()
        write_accounts(self.dir / "accounts.json", [
            {"name": "a", "session": "s1",
             "expireAt": int(time.time()) + 14 * 86400},
            {"name": "b", "session": "s2",
             "expireAt": int(time.time()) + 14 * 86400},
        ])
        self.cfg = make_config(self.dir, base,
                               stream_ping_interval=0.5,
                               stream_first_chunk_timeout=5,
                               stream_idle_timeout=30)
        self.gateway = Gateway(self.cfg)
        self.gateway.pool.bootstrap()
        self.gateway.refresh_models()
        handler = type("Bound", (Handler,), {"gateway": self.gateway})
        self.httpd = Server(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.upstream.stop()
        self.tmp.cleanup()


class ChatStreamHeartbeatTestCase(_Harness, unittest.TestCase):
    """上游首块拖 2 秒时，客户端在第一个 data 帧之前就收到 : ping。"""

    def test_ping_arrives_before_first_data_chunk(self):
        self.upstream.stream_delay = 2.0
        import urllib.request
        request = urllib.request.Request(
            self.base + "/v1/chat/completions",
            data=json.dumps({
                "model": "fake-model", "stream": True,
                "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        body = urllib.request.urlopen(request, timeout=30).read().decode("utf-8")
        # 保活在第一个 data 帧之前就到了（发头后立刻一个，等待中每 0.5s 一个）
        self.assertIn(": ping", body)
        self.assertLess(body.index(": ping"), body.index("data: "))
        # 思考透传：reasoning_content 原样在流里
        self.assertIn('"reasoning_content": "think "', body)
        self.assertIn('"content": "hello"', body)
        self.assertTrue(body.rstrip().endswith("data: [DONE]"))


class ResponsesStreamTestCase(_Harness, unittest.TestCase):
    """Responses stream=true：首个事件在上游结束前就到达，且含思考增量。"""

    def test_first_event_before_upstream_done(self):
        self.upstream.stream_delay = 2.0
        self.upstream.stream_tool_calls = True
        # Include a tool call so the finalize path's function-call events are
        # covered too; Codex also expects their data.type to match event.name.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/v1/responses",
                     body=json.dumps({"model": "fake-model", "stream": True,
                                      "input": "hi",
                                      "tools": [{"type": "function", "name": "f",
                                                 "parameters": {"type": "object"}}]}),
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        started = time.time()
        first = resp.read1(4096)
        elapsed = time.time() - started
        # response.created 在上游首块（2 秒后）之前就到了：真流式
        self.assertIn(b"response.created", first)
        self.assertLess(elapsed, 1.5)
        rest = resp.read()
        conn.close()
        text = (first + rest).decode("utf-8")
        self.assertIn("response.reasoning_summary_text.delta", text)
        self.assertIn("response.output_text.delta", text)
        self.assertIn("response.completed", text)
        # Codex 从 data JSON 的顶层 type 识别 Responses 事件，不能只有
        # SSE event 行；逐帧校验防止再次发出无 type 的 completed。
        events = []
        for block in text.split("\n\n"):
            event_name = data = None
            for line in block.splitlines():
                if line.startswith("event: "):
                    event_name = line[7:]
                elif line.startswith("data: "):
                    data = line[6:]
            if event_name:
                events.append((event_name, json.loads(data)))
        self.assertTrue(events)
        for event_name, payload in events:
            self.assertEqual(payload["type"], event_name)
        completed = [payload for name, payload in events
                     if name == "response.completed"][-1]
        usage = completed["response"]["usage"]
        self.assertIsInstance(usage["input_tokens"], int)
        self.assertIsInstance(usage["output_tokens"], int)
        self.assertIsInstance(usage["total_tokens"], int)
        self.assertIsInstance(usage["input_tokens_details"]["cached_tokens"], int)
        self.assertIsInstance(usage["output_tokens_details"]["reasoning_tokens"], int)
        event_names = [name for name, _ in events]
        self.assertIn("response.function_call_arguments.delta", event_names)
        self.assertIn("response.function_call_arguments.done", event_names)
        function_done = [payload for name, payload in events
                         if name == "response.output_item.done"
                         and payload["item"].get("type") == "function_call"]
        self.assertTrue(function_done)
        # 思考增量内容确实发出来了（不是只发空壳事件）
        self.assertIn("think ", text)
        self.assertIn("hello", text)


class ResponsesStreamAccountingTestCase(unittest.TestCase):
    """Completed 帧写失败时，仍记录上游已经发生的消耗。"""

    def test_completed_write_failure_keeps_upstream_accounting(self):
        attempts = {"completed": 0}

        class FailCompletedWriter:
            def __init__(self):
                self.data = bytearray()

            def write(self, data):
                if b"event: response.completed\n" in data:
                    attempts["completed"] += 1
                    raise BrokenPipeError
                self.data.extend(data)

            def flush(self):
                pass

        class FakePool:
            def __init__(self):
                self.successes = []

            def acquire(self, exclude=None, model=""):
                return SimpleNamespace(name="a", proxy="", session="s")

            def release(self, acc):
                pass

            def report_success(self, acc, usage=None, model=""):
                self.successes.append((acc.name, dict(usage or {}), model))

        class FakeUsage:
            def __init__(self):
                self.entries = []

            def record(self, **kwargs):
                self.entries.append(kwargs)
                return kwargs

        class FakeModelsClient:
            def stream_open(self, *args, **kwargs):
                return (SimpleNamespace(close=lambda: None),
                        SimpleNamespace(status=200))

            def release_stream(self, *args, **kwargs):
                pass

        class FakeGateway:
            def __init__(self):
                self.cfg = {
                    "max_retries": 0,
                    "stream_idle_timeout": 1,
                    "stream_ping_interval": 1,
                    "stream_first_chunk_timeout": 1,
                    "stream_open_max_seconds": 2,
                }
                self.pool = FakePool()
                self.usage = FakeUsage()
                self.models_client = FakeModelsClient()
                self.logs = []

            def outward_model_id(self, requested):
                return requested or "fake-model"

            def display_model(self, requested, upstream):
                return upstream or requested or "fake-model"

            def log(self, message):
                self.logs.append(message)

        gw = FakeGateway()
        chunk = (
            b'data: {"id":"chatcmpl-fake","model":"fake-model","choices":'
            b'[{"index":0,"delta":{"content":"hi"}}],"usage":'
            b'{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3,'
            b'"points_consumed":1}}\n\n'
        )
        writer = FailCompletedWriter()

        class StubHandler(Handler):
            def send_response(self, *args, **kwargs):
                pass

            def send_header(self, *args, **kwargs):
                pass

            def end_headers(self):
                pass

            def _client_gone(self):
                return False

            def _read_stream_chunk(self, conn, resp, budget, ping_interval=15):
                return self._chunks.pop(0) if self._chunks else b""

        h = object.__new__(StubHandler)
        h.gateway = gw
        h.wfile = writer
        h.close_connection = False
        h._chunks = [chunk]
        h._responses_stream(
            {"messages": [{"role": "user", "content": "hi"}], "stream": True},
            "fake-model", "fake-model")

        self.assertEqual(attempts["completed"], 1)
        self.assertEqual(gw.pool.successes[0][1]["points_consumed"], 1)
        self.assertEqual(len(gw.usage.entries), 1)
        entry = gw.usage.entries[0]
        self.assertEqual(entry["status"], 0)
        self.assertEqual(entry["usage"]["points_consumed"], 1)
        self.assertIn("before response.completed", entry["error"])
        self.assertNotIn("http=200", "\n".join(gw.logs))


class KeepalivePathTestCase(unittest.TestCase):
    """_use_keepalive_path：输出上限大，或输入 prompt 大，任一触发。"""

    def test_large_output_triggers(self):
        self.assertTrue(_use_keepalive_path(1500, 100, {}))
        self.assertTrue(_use_keepalive_path(2000, 0, {}))

    def test_large_input_triggers(self):
        # 大 prompt 小 cap：prefill 约 600 tok/s，30K 约 50s，必超 CF 线
        self.assertTrue(_use_keepalive_path(0, 30000, {}))
        self.assertTrue(_use_keepalive_path(100, 50000, {}))

    def test_small_request_stays_short_path(self):
        self.assertFalse(_use_keepalive_path(0, 100, {}))
        self.assertFalse(_use_keepalive_path(100, 1000, {}))

    def test_thresholds_configurable(self):
        cfg = {"keepalive_min_tokens": 100, "keepalive_min_input_tokens": 500}
        self.assertTrue(_use_keepalive_path(100, 0, cfg))
        self.assertTrue(_use_keepalive_path(0, 500, cfg))
        self.assertFalse(_use_keepalive_path(99, 499, cfg))


class OpenBudgetTestCase(unittest.TestCase):
    """_open_budget：等头预算按 prompt 缩放，小 prompt 仍快失败。"""

    def test_small_prompt_base_budget(self):
        self.assertEqual(_open_budget(0, {}), 20.0)
        self.assertAlmostEqual(_open_budget(3000, {}), 30.0)

    def test_large_prompt_scales_and_caps(self):
        self.assertAlmostEqual(_open_budget(30000, {}), 120.0)
        self.assertEqual(_open_budget(1000000, {}), 180.0)

    def test_configurable(self):
        cfg = {"stream_first_chunk_timeout": 10,
               "stream_open_max_seconds": 60}
        self.assertEqual(_open_budget(0, cfg), 10.0)
        self.assertEqual(_open_budget(1000000, cfg), 60.0)


class EarlyFlushTestCase(_Harness, unittest.TestCase):
    """大 prompt + 上游迟迟不回头：客户端先收到头 + : ping 保活，
    不再静默等到被砍（2026-12-15 stream 全灭形态）。"""

    def test_ping_before_upstream_headers_for_large_prompt(self):
        self.upstream.header_delay = 2.0
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        started = time.time()
        conn.request("POST", "/v1/chat/completions",
                     body=json.dumps({
                         "model": "fake-model", "stream": True,
                         "messages": [{"role": "user",
                                       "content": "测" * 20000}]}),
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        first = resp.read1(4096)
        elapsed = time.time() - started
        # 上游头 2 秒后才到，客户端 1.5 秒内已收到保活字节
        self.assertIn(b": ping", first)
        self.assertLess(elapsed, 1.5)
        rest = resp.read()
        conn.close()
        text = (first + rest).decode("utf-8")
        self.assertIn('"content": "hello"', text)
        self.assertTrue(text.rstrip().endswith("data: [DONE]"))


if __name__ == "__main__":
    unittest.main()
