"""用合成响应验证两个后端，不访问账户或启动 CLI。"""
import json
import unittest
from unittest.mock import AsyncMock

from dafeiyu_lite.backends.agy_acp import _parse_usage_json, _parse_usage_text
from dafeiyu_lite.backends.codex_app_server import CodexAppServerBackend
from dafeiyu_lite.config import AppConfig


INVALID = (None, True, False, "NaN", "Infinity", "-inf", float("nan"), float("inf"), "", "missing", {}, [], 10**400)


class QuotaParsingTests(unittest.IsolatedAsyncioTestCase):
    async def test_codex_windows_are_independent(self):
        backend = CodexAppServerBackend(AppConfig(codex_bin=None, agy_bin=None))
        backend._ensure_started = AsyncMock()
        for value, expected in [(x, 0) for x in INVALID] + [(-7, 100), (110, 0), (0, 100), ("32.5", 67.5)]:
            for short in (True, False):
                buckets = {
                    "primary": {"windowDurationMins": 300, "usedPercent": value if short else 30},
                    "secondary": {"windowDurationMins": 10080, "usedPercent": 20 if short else value},
                }
                backend._rpc_simple = AsyncMock(return_value={"rateLimitsByLimitId": {"codex": buckets}})
                _, snap = await backend.check_quota(force=True)
                self.assertEqual((snap.five_hour_remaining_pct, snap.weekly_remaining_pct),
                                 (expected, 80) if short else (70, expected))
                json.dumps(snap.to_dict(), allow_nan=False)

    async def test_codex_unknown_windows_leave_the_valid_window_intact(self):
        backend = CodexAppServerBackend(AppConfig(codex_bin=None, agy_bin=None))
        backend._ensure_started = AsyncMock()
        for duration in (*INVALID, 300.9, 60):
            backend._rpc_simple = AsyncMock(return_value={"rateLimits": {
                "primary": {"windowDurationMins": duration, "usedPercent": 10},
                "secondary": {"windowDurationMins": 10080, "usedPercent": 95},
            }})
            _, snap = await backend.check_quota(force=True)
            self.assertEqual((snap.five_hour_remaining_pct, snap.weekly_remaining_pct), (0, 5))

    def test_agy_does_not_turn_malformed_values_into_full_quota(self):
        def group(name, value):
            return {"name": name, "buckets": [
                {"window": "5h", "remaining_fraction": value}, {"window": "weekly", "remaining_fraction": 0.3}
            ]}

        for invalid in INVALID:
            response = {"command": {"data": {"groups": [
                group("Gemini Models", invalid), group("Claude and GPT models", 0.25),
            ]}}}
            parsed = _parse_usage_json(json.dumps(response))
            self.assertEqual([(p.key, p.five_hour_remaining_pct, p.weekly_remaining_pct) for p in parsed],
                             [("claude", 25, 30)])
        self.assertIsNone(_parse_usage_json('{"command":[] }'))
        for bad in ("NaN", "Inf", "999", "9" * 500):
            self.assertEqual(_parse_usage_text(
                f"Gemini Models Five Hour Limit Remaining {bad}%\nGemini Models Weekly Limit Remaining 25%"), [])
