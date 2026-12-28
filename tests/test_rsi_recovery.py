"""模拟固定 systemd 单元的请求传递，绝不对宿主机发起重启。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from dafeiyu_lite import update_recovery
from dafeiyu_lite.rsi import PatrolLockError, RsiWebService, generate_limited_proposals
from dafeiyu_lite.self_updater import SelfUpdater


class RestartChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.repo = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (self.repo / "VERSION").write_text("0.0.1")
        self.target = self.repo / "dafeiyu_lite" / "example.py"
        self.target.parent.mkdir()
        self.target.write_bytes(b"value = 1\n")
        (self.target.parent / "__init__.py").touch()
        (self.repo / "tests").mkdir()
        (self.repo / "tests/test_example.py").write_text(
            "import unittest\nfrom dafeiyu_lite.example import value\n"
            "class Test(unittest.TestCase):\n    def test_value(self): self.assertEqual(value, 2)\n",
            encoding="utf-8")
        self.updater = SelfUpdater(app_root=self.repo, runtime_dir=self.repo / "runtime")
        self.updater._restart_ready = AsyncMock(return_value=True)
        self.service = RsiWebService(SimpleNamespace(self_updater=self.updater), repo_root=self.repo)

        async def generate(prompt, purpose):
            patch_data = {"path": "dafeiyu_lite/example.py", "search": "value = 1", "replace": "value = 2"}
            return json.dumps({"proposals": [{"edits": [patch_data]}]}), "offline"

        proposal, = await generate_limited_proposals(
            repo_root=self.repo, store=self.service.proposal_store, llm_call=generate)
        self.pid = proposal.proposal_id

    def watchdog(self, healthy, expected=0):
        folder = self.updater.updater_dir
        (folder / "restart.request").replace(folder / "active.json")
        with patch.object(update_recovery, "poll_health", return_value=healthy) as health:
            self.assertEqual(update_recovery.run_watchdog(self.repo), expected)
            health.assert_called_once_with(18080, "0.0.1", self.updater.boot_id)

    async def test_healthy_apply_and_manual_rollback(self):
        res = await self.service.approve_and_deploy_proposal(self.pid)
        self.assertTrue(res["restarting"])
        self.assertTrue(self.updater.get_snapshot()["running"])
        with self.assertRaises(PatrolLockError):
            await self.service.rollback_deployed_proposal(self.pid)
        self.watchdog(True)
        self.assertEqual(self.service.get_status()["restart"]["state"], "verified")
        self.assertEqual(self.target.read_bytes(), b"value = 2\n")
        res = await self.service.rollback_deployed_proposal(self.pid)
        self.assertTrue(res["restarting"])
        self.watchdog(True)
        self.assertEqual(self.service.get_status()["restart"]["state"], "verified")
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")

    async def test_unhealthy_apply_is_restored_then_checked_again(self):
        await self.service.approve_and_deploy_proposal(self.pid)
        self.watchdog(False)
        self.assertEqual(self.target.read_bytes(), b"value = 1\n")
        self.assertEqual(self.service.get_status()["restart"]["state"], "recovering")
        self.watchdog(True)
        self.assertEqual(self.service.get_status()["proposals"][0]["status"], "rolled_back")
        self.assertEqual(self.service.get_status()["ledger"]["activations_24h"], 1)

    async def test_second_failure_stops_and_blocks_future_approvals(self):
        await self.service.approve_and_deploy_proposal(self.pid)
        self.watchdog(False)
        self.watchdog(False, expected=1)
        self.assertFalse((self.updater.updater_dir / "restart.request").exists())
        self.assertEqual(self.service.get_status()["restart"]["state"], "recovery_failed")
        with self.assertRaisesRegex(ValueError, "健康检查"):
            await self.service.approve_and_deploy_proposal(self.pid)

    async def test_no_overwrite_of_post_restart_edits(self):
        await self.service.approve_and_deploy_proposal(self.pid)
        self.target.write_bytes(b"value = 3\n")
        self.watchdog(False, expected=1)
        self.assertEqual(self.target.read_bytes(), b"value = 3\n")
        self.assertEqual(self.service.get_status()["restart"]["state"], "recovery_failed")

    async def test_no_restart_when_chat_busy(self):
        self.updater.chat_busy = lambda: True
        res = await self.service.approve_and_deploy_proposal(self.pid)
        self.assertTrue(res["ok"])
        self.assertFalse(res["restarting"])
        self.assertFalse((self.updater.updater_dir / "restart.request").exists())
