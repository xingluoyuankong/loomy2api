import unittest
from loomy2api.server import _compress_messages, _estimate_tokens


def msg(role, text, tool_calls=None):
    m = {"role": role, "content": text}
    if tool_calls:
        m["tool_calls"] = tool_calls
    return m


class CompressTestCase(unittest.TestCase):
    def test_small_unchanged(self):
        msgs = [msg("system", "sys"), msg("user", "hi"), msg("assistant", "hello"), msg("user", "calc 7*8")]
        out, info = _compress_messages(msgs, None, 1048576, 131072)
        self.assertIsNone(info)
        self.assertEqual(out, msgs)

    def test_drops_oldest_blocks_keeps_system_last_and_tool_pair(self):
        msgs = [msg("system", "sys")]
        for i in range(10):
            msgs.append(msg("user", f"q{i} " + "x" * 200))
            msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"call_{i}", "type": "function", "function": {"name": "calc", "arguments": "{}"}}]})
            msgs.append(msg("tool", f"result{i}"))
        msgs.append(msg("user", "final question"))
        # context 10000, output reserve 0: total far over 8500, target 7000
        out, info = _compress_messages(msgs, None, 800, 0)
        self.assertIsNotNone(info)
        self.assertEqual(out[0]["role"], "system")
        self.assertEqual(out[-1]["content"], "final question")
        # tool pairs must not be split: every tool msg follows its assistant
        for j, m in enumerate(out):
            if m["role"] == "tool":
                self.assertEqual(out[j - 1]["role"], "assistant")
                self.assertTrue(out[j - 1].get("tool_calls"))
        self.assertLess(info["compressed_tokens"], info["original_tokens"])

    def test_single_huge_block_unchanged(self):
        msgs = [msg("user", "x" * 100000)]
        out, info = _compress_messages(msgs, None, 800, 0)
        self.assertIsNone(info)
        self.assertEqual(out, msgs)

    def test_unknown_context_unchanged(self):
        msgs = [msg("user", "x" * 100000)]
        out, info = _compress_messages(msgs, None, 0, 0)
        self.assertIsNone(info)

    def test_chinese_estimate_higher_than_ascii(self):
        self.assertGreater(_estimate_tokens([msg("user", "你好世界")], None),
                            _estimate_tokens([msg("user", "hi")], None))

    def test_chinese_estimate_calibrated(self):
        # 2026-12-06 实测：9240 字中文正文上游实计 6003 prompt token
        # （0.65 token/字），估算器取 0.7（留余量）。9240 字样本的估算
        # 必须落在 [0.6, 0.8]×字数 之间——旧的 1.0/字高估约 1.5 倍，
        # 曾导致 12-03 一次 1,086,020 估算误触发压缩、丢了 958 条消息。
        text = "中文测试" * 2310  # 9240 字
        self.assertEqual(len(text), 9240)
        est = _estimate_tokens([msg("user", text)], None)
        self.assertGreaterEqual(est, int(9240 * 0.6))
        self.assertLessEqual(est, int(9240 * 0.8))


if __name__ == "__main__":
    unittest.main()
