"""Regression: /v1/responses protocol shape and tool_calls."""
import unittest
from loomy2api.server import Handler


def make_handler():
    return object.__new__(Handler)


class ResponsesToolsTestCase(unittest.TestCase):
    def test_tool_calls_become_function_call_items(self):
        h = make_handler()
        obj = {"choices": [{"message": {
            "role": "assistant", "content": "",
            "reasoning_content": "think",
            "tool_calls": [{"id": "call_1", "type": "function",
                            "function": {"name": "calculator", "arguments": '{"a":7,"b":8}'}}],
        }, "finish_reason": "tool_calls"}]}
        resp = h._responses_from_chat(obj, "GLM-5.3-Flash")
        kinds = [o["type"] for o in resp["output"]]
        self.assertIn("function_call", kinds)
        fc = [o for o in resp["output"] if o["type"] == "function_call"][0]
        self.assertEqual(fc["name"], "calculator")
        self.assertEqual(fc["arguments"], '{"a":7,"b":8}')
        self.assertEqual(fc["call_id"], "call_1")
        self.assertNotIn("message", kinds)

    def test_plain_text_still_becomes_message(self):
        h = make_handler()
        obj = {"choices": [{"message": {
            "role": "assistant", "content": "hi", "tool_calls": [],
        }, "finish_reason": "stop"}]}
        resp = h._responses_from_chat(obj, "m")
        self.assertEqual(resp["output"][0]["content"][0]["text"], "hi")

    def test_completed_usage_accepts_null_detail_objects(self):
        """Upstream may send null for the whole token-details object."""
        h = make_handler()
        obj = {
            "choices": [{"message": {
                "role": "assistant", "content": "hi", "tool_calls": [],
            }, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 2,
                "completion_tokens": 4,
                "total_tokens": 6,
                "prompt_tokens_details": None,
                "completion_tokens_details": None,
            },
        }
        usage = h._responses_from_chat(obj, "m")["usage"]
        self.assertEqual(usage["input_tokens_details"]["cached_tokens"], 0)
        self.assertEqual(usage["output_tokens_details"]["reasoning_tokens"], 0)
        self.assertEqual(usage["total_tokens"], 6)

    def test_completed_usage_token_fields_are_never_null(self):
        """Codex deserializes these as i64; explicit null breaks the stream."""
        h = make_handler()
        obj = {
            "choices": [{"message": {
                "role": "assistant", "content": "hi", "tool_calls": [],
            }, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 2,
                "completion_tokens": 4,
                "total_tokens": 6,
                "prompt_tokens_details": {"cached_tokens": None},
                "completion_tokens_details": {"reasoning_tokens": None},
            },
        }
        usage = h._responses_from_chat(obj, "m")["usage"]
        self.assertEqual(usage["input_tokens_details"]["cached_tokens"], 0)
        self.assertEqual(usage["output_tokens_details"]["reasoning_tokens"], 0)
        for value in (usage["input_tokens"], usage["output_tokens"],
                      usage["total_tokens"]):
            self.assertIsInstance(value, int)


if __name__ == "__main__":
    unittest.main()
