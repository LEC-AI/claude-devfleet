"""Unit tests for Google Antigravity CLI (agy) engine support in DevFleet."""
from __future__ import annotations

import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import agy_engine
import engine_loader


SAMPLE_USAGE_OK = (
    "Gemini Models\tWeekly Limit Remaining\t80%\t2026-12-12T22:00:34Z\n"
    "Gemini Models\tFive Hour Limit Remaining\t97%\t2026-12-06T08:00:34Z\n"
    "Claude and GPT models\tWeekly Limit Remaining\t96%\t2026-12-12T15:15:34Z\n"
    "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
)

SAMPLE_USAGE_LOW_5H = (
    "Gemini Models\tWeekly Limit Remaining\t70%\t2026-12-12T22:00:34Z\n"
    "Gemini Models\tFive Hour Limit Remaining\t4%\t2026-12-06T08:00:34Z\n"
    "Claude and GPT models\tWeekly Limit Remaining\t96%\t2026-12-12T15:15:34Z\n"
    "Claude and GPT models\tFive Hour Limit Remaining\t100%\t1970-01-01T00:00:00Z\n"
)


class TestAgyUsageParsing(unittest.TestCase):
    def test_parse_usage_both_buckets(self):
        parsed = agy_engine.parse_agy_usage(SAMPLE_USAGE_OK)
        self.assertEqual(parsed["gemini"]["five_hour"]["pct"], 97)
        self.assertEqual(parsed["gemini"]["five_hour"]["reset"], "2026-12-06T08:00:34Z")
        self.assertEqual(parsed["gemini"]["weekly"]["pct"], 80)
        self.assertEqual(parsed["claude_gpt"]["five_hour"]["pct"], 100)
        self.assertEqual(parsed["claude_gpt"]["weekly"]["pct"], 96)

    def test_infer_bucket(self):
        self.assertEqual(agy_engine.infer_quota_bucket(""), "gemini")
        self.assertEqual(agy_engine.infer_quota_bucket("gemini-4-neon-high"), "gemini")
        self.assertEqual(agy_engine.infer_quota_bucket("claude-sonnet-5-5-high"), "claude_gpt")

    def test_check_quota_blocks_low_five_hour(self):
        fake_proc = AsyncMock()
        fake_proc.communicate.return_value = (SAMPLE_USAGE_LOW_5H.encode(), b"")
        with patch("asyncio.create_subprocess_exec", return_value=fake_proc):
            ok_gem, msg_gem = asyncio.run(agy_engine.check_agy_quota("gemini-4-neon-high"))
            ok_cl, _ = asyncio.run(agy_engine.check_agy_quota("claude-sonnet-5-5-high"))
        self.assertFalse(ok_gem)
        self.assertIn("2026-12-06T08:00:34Z", msg_gem)
        self.assertTrue(ok_cl)


class TestAgyCommandAndEvents(unittest.TestCase):
    def test_resolve_model_ignores_legacy_claude_placeholder(self):
        m, eff = agy_engine._resolve_model_and_effort({"model": "claude-opus-4-6", "tags": ["effort:xhigh"]})
        self.assertEqual(m, agy_engine.DEFAULT_AGY_MODEL)
        self.assertEqual(eff, "xhigh")

        m2, eff2 = agy_engine._resolve_model_and_effort({"model": "claude-opus-4-6", "tags": ["model:gemini-4-neon-high", "effort:medium"]})
        self.assertEqual(m2, "gemini-4-neon-high")
        self.assertEqual(eff2, "medium")

    def test_build_cmd_with_resume_and_model(self):
        cmd = agy_engine._build_agy_cmd(
            prompt="Fix tests",
            model="gemini-4-neon-high",
            effort="high",
            conversation_id="conv-123",
        )
        self.assertIn("--output-format", cmd)
        self.assertIn("stream-json", cmd)
        self.assertIn("--mode", cmd)
        self.assertIn("auto", cmd)
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertIn("--conversation", cmd)
        self.assertIn("conv-123", cmd)
        self.assertIn("--model", cmd)
        self.assertIn("gemini-4-neon-high", cmd)

    def test_parse_stream_line_and_usage_limit_detection(self):
        evt = agy_engine._parse_stream_line(
            '{"event":"step_update","step_update":{"text_delta":"hello","state":"ACTIVE"}}'
        )
        self.assertEqual(evt["event"], "step_update")
        self.assertIsNone(agy_engine._parse_stream_line("not json"))
        self.assertTrue(agy_engine._hit_usage_limit("Error: Five Hour Limit reached"))
        self.assertFalse(agy_engine._hit_usage_limit("All 14 unit tests passed"))

    def test_engine_loader_selects_agy(self):
        prev = os.environ.get("DEVFLEET_ENGINE")
        try:
            os.environ["DEVFLEET_ENGINE"] = "agy"
            name, mod = engine_loader.get_engine()
            self.assertEqual(name, "agy")
            self.assertIs(mod, agy_engine)
        finally:
            if prev is None:
                os.environ.pop("DEVFLEET_ENGINE", None)
            else:
                os.environ["DEVFLEET_ENGINE"] = prev


if __name__ == "__main__":
    unittest.main()
