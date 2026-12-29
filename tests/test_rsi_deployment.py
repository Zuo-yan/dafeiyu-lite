"""有限审批全流程，使用临时数据库、真实回归子进程和可回滚的测试代码。"""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from dafeiyu_lite.rsi import (
    CodeEvaluator, PatrolLock, PatrolLockError, RsiLedger, RsiWebService, generate_limited_proposals,
)
from dafeiyu_lite.rsi import revisions
from dafeiyu_lite.rsi.deployment import infer_regression_tests
from dafeiyu_lite.self_updater import SelfUpdater

CALC = "dafeiyu_lite/calc.py"
SECOND = "dafeiyu_lite/second.py"
SMOKE = """import unittest
from dafeiyu_lite.calc import value
class Demo(unittest.TestCase):
    def test_range(self): self.assertTrue(0 <= value() <= 10)
"""


class ApprovalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = tmp / "app"
        self.out = tmp / "runtime" / "rsi_lab"
        self.target = self.repo / CALC
        self.target.parent.mkdir(parents=True)
        self.target.parent.joinpath("__init__.py").touch()
        self.target.write_bytes(b"def value():\r\n    return 0\r\n")
        self.test_file = self.repo / "tests" / "test_calc.py"
        self.test_file.parent.mkdir()
        self.test_file.write_text(SMOKE, encoding="utf-8")
        self.hub = SimpleNamespace(self_updater=SelfUpdater(app_root=self.repo, runtime_dir=tmp / "runtime"))
        self.service = self.open_service()
        self.ledger = RsiLedger(self.service.db_path)
        self.store = self.service.proposal_store

    def open_service(self):
        return RsiWebService(self.hub, repo_root=self.repo, out_dir=self.out)

    async def propose(self, old=0, new=1, *, also_second=False):
        edits = [{"path": CALC, "search": f"return {old}", "replace": f"return {new}"}]
        if also_second:
            (self.repo / SECOND).write_bytes(b"def second():\n    return 0\n")
            (self.test_file.parent / "test_second.py").write_text(SMOKE, encoding="utf-8")
            edits.append(dict(edits[0], path=SECOND))

        async def fake_model(prompt, purpose):
            return json.dumps({"proposals": [{"edits": edits, "plain_title": "调整返回值"}]}), "fixture"

        props = await generate_limited_proposals(repo_root=self.repo, store=self.store, llm_call=fake_model)
        self.assertEqual(len(props), 1)
        return props[0].proposal_id

    async def approve(self, pid):
        return await self.service.approve_and_deploy_proposal(pid, allow_restart=False)

    async def rollback(self, pid):
        return await self.service.rollback_deployed_proposal(pid, allow_restart=False)

    async def test_dry_run_never_writes_and_expires(self):
        pid = await self.propose()
        original = self.target.read_bytes()
        with self.assertRaises(ValueError):
            await self.service.review_proposal(pid, preview=False)
        result = await self.service.review_proposal(pid, preview=True)
        self.assertTrue(result["ok"], result["error"])
        token = result["proposal"]["verification"]["id"]
        self.assertEqual(self.target.read_bytes(), original)
        self.assertEqual(self.ledger.count_activations_last_24h(), 0)
        self.assertFalse((self.out / "deploy_backups").exists())
        self.test_file.write_text(SMOKE + "# updated", encoding="utf8")
        with self.assertRaises(ValueError):
            await self.service.review_proposal(pid, preview=False, verification_id=token)
        self.assertEqual(self.target.read_bytes(), original)

    async def test_preview_diagnostic_is_safe(self):
        pid = await self.propose(new=12)
        self.test_file.write_text(SMOKE.replace("<= 10)", "<= 10, 'PRIVATE_MARKER')"), encoding="utf8")
        result = await self.service.review_proposal(pid, preview=True)
        self.assertFalse(result["ok"])
        check = result["proposal"]["test_checks"][-1]
        self.assertTrue(check["baseline"][0]["ok"])
        self.assertEqual(check["candidate"][0]["cases"], ["test_range"])
        self.assertEqual(check["comparison"]["kind"], "new_failure")
        self.assertNotIn("PRIVATE_MARKER", json.dumps(result))
        history = self.open_service().proposal_store.get(pid).review_history
        self.assertEqual(history[-1]["status"], "test_failed")
        self.assertEqual(history[-1]["stage"], "仅提案版新增失败")
        self.assertEqual(self.ledger.count_activations_last_24h(), 0)

    async def test_tampered_and_expired_verification_rejected_and_cleared(self):
        pid = await self.propose()
        original = self.target.read_bytes()
        result = await self.service.review_proposal(pid, preview=True)
        self.assertTrue(result["ok"], result["error"])
        token = result["proposal"]["verification"]["id"]

        # 篡改 verification_id 必须被拒绝且不改源码
        with self.assertRaisesRegex(ValueError, "不匹配"):
            await self.service.review_proposal(pid, preview=False, verification_id=token + "x")
        self.assertEqual(self.target.read_bytes(), original)
        self.assertEqual(self.ledger.count_activations_last_24h(), 0)

        # 模拟超过 24h 有效期：状态接口标记 verification_expired，批准时拒绝并清空旧验证
        prop = self.store.get(pid)
        assert prop is not None
        prop.verification["at"] = time.time() - 90_000
        self.store.upsert(prop)
        self.service.invalidate_status_cache()
        st = self.service.get_status(use_cache=False)
        item = next(p for p in st["proposals"] if p["proposal_id"] == pid)
        self.assertTrue(item["verification_expired"])
        with self.assertRaisesRegex(ValueError, "过期"):
            await self.service.review_proposal(pid, preview=False, verification_id=token)
        self.assertEqual(self.store.get(pid).verification, {})
        self.assertEqual(self.target.read_bytes(), original)

    def test_compare_runs_classifies_all_failure_modes(self):
        from dafeiyu_lite.rsi.test_report import compare_runs, describe, not_run

        ok_run = describe("tests.test_a", 0, "Ran 3 tests in 0.01s\n\nOK\n", 10, True)
        fail_a = describe("tests.test_a", 1, "FAIL: test_one (T)\nAssertionError: x\nRan 3 tests in 0.01s\n", 10, False)
        fail_b = describe("tests.test_a", 1, "ERROR: test_two (T)\nValueError: y\nRan 3 tests in 0.01s\n", 10, False)
        tout = describe("tests.test_a", 124, "", 90_000, False)
        dep = describe("tests.test_a", 1, "ModuleNotFoundError: No module named 'foo'\n", 5, False)
        empty = describe("tests.test_a", 0, "Ran 2 tests in 0.01s\n\nOK (skipped=2)\n", 5, False)

        self.assertEqual(compare_runs([ok_run], [ok_run])["kind"], "passed")
        self.assertEqual(compare_runs([ok_run], [fail_a])["kind"], "new_failure")
        self.assertEqual(compare_runs([fail_a], [fail_a])["kind"], "shared_failure")
        self.assertEqual(compare_runs([fail_a], [fail_b])["kind"], "different_failure")
        self.assertEqual(compare_runs([fail_a], [ok_run])["kind"], "baseline_only_failure")
        self.assertEqual(compare_runs([ok_run], [tout])["kind"], "timeout")
        self.assertEqual(compare_runs([ok_run], [dep])["kind"], "missing_dependency")
        self.assertEqual(compare_runs([ok_run], [empty])["kind"], "empty_or_skipped")
        self.assertEqual(compare_runs([not_run("tests.test_a")], [ok_run])["kind"], "not_run")
        self.assertEqual(compare_runs([], [])["kind"], "missing_report")

    def test_incomplete_report_and_invalid_verification(self):
        from dafeiyu_lite.rsi.test_report import compare_runs, describe, not_run, verify_preview_token
        bad = describe("tests.test_a", 1, "", 5, False)
        self.assertEqual(compare_runs([bad], [bad])["kind"], "missing_report")
        self.assertEqual(compare_runs([not_run("tests.test_a")], [bad])["kind"], "not_run")
        for ts, token in ((float("nan"), "a"), (10, "非 ASCII")):
            ok, _ = verify_preview_token({"at": ts, "id": "a", "binding": "b"},
                                         verification_id=token, expected_binding="b", now=10)
            self.assertFalse(ok)

    def test_shared_deadline_includes_sandbox_setup(self):
        evaluator = CodeEvaluator()
        evaluator.regression_deadline = 0
        ok, _, _ = evaluator.run_regression_suite(self.repo, regression_tests=("tests.test_calc",))
        self.assertFalse(ok)
        self.assertEqual(evaluator.regression_checks[0]["kind"], "timeout")

    async def test_rolling_cap_and_out_of_order_rollback(self):
        original = self.target.read_bytes()
        ids = []
        for index in range(5):
            pid = await self.propose(index, index + 1)
            result = await self.approve(pid)
            ids.append(pid)
            self.assertEqual(result["ok"], index < 4, result["error"])
        self.assertIn("限额", result["error"])
        self.assertEqual(result["proposal"]["status"], "test_failed")
        self.assertEqual(result["status"]["ledger"]["activations_24h"], 4)
        self.assertEqual(len(self.ledger.list_experiments()), 4)
        self.assertIn("return 4", self.target.read_text())
        with self.assertRaisesRegex(ValueError, "后续修改"):
            await self.rollback(ids[0])
        self.assertIn("return 4", self.target.read_text())
        self.service.save_settings({"enabled": False})
        for pid in reversed(ids[:4]):
            self.assertTrue((await self.rollback(pid))["ok"])
        self.assertEqual(self.target.read_bytes(), original)
        self.assertEqual(self.ledger.count_activations_last_24h(), 4)
        with self.assertRaises(ValueError):
            await self.rollback(ids[0])

    async def test_rollback_validates_all_backups_before_any_write(self):
        pid = await self.propose(also_second=True)
        self.assertTrue((await self.approve(pid))["ok"])
        prop = self.store.get(pid)
        folder = self.out / prop.backup_rel_dir
        missing = folder / SECOND
        expected = missing.read_bytes()
        missing.unlink()
        for tamper in (False, True):
            if tamper:
                missing.write_bytes(b"def second(): return 12\n")
            with self.assertRaises(ValueError):
                await self.rollback(pid)
            for path in (self.target, self.repo / SECOND):
                self.assertIn("return 1", path.read_text())
            self.assertEqual(self.store.get(pid).status, "deployed")
        missing.write_bytes(expected)
        manifest = folder / "manifest.json"
        data = json.loads(manifest.read_text())
        data["files"].pop()
        manifest.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "清单不完整"):
            await self.rollback(pid)
        self.assertIn("return 1", self.target.read_text())

    async def test_existing_v0530_proposal_and_backup(self):
        pid = await self.propose()
        prop = self.store.get(pid)
        prop.base_hashes = {}
        self.store.upsert(prop)
        self.assertTrue((await self.approve(pid))["ok"])
        prop = self.store.get(pid)
        folder = self.out / prop.backup_rel_dir
        data = json.loads((folder / "manifest.json").read_text())
        data.pop("patch_sha256")
        data["files"][0].pop("applied_sha256")
        (folder / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
        old = folder.with_name(pid)
        folder.rename(old)
        prop.backup_rel_dir = f"deploy_backups/{pid}"
        self.store.upsert(prop)
        self.assertTrue((await self.rollback(pid))["ok"])
        self.assertIn("return 0", self.target.read_text())

    async def test_missing_empty_and_failed_tests_block_then_allow_retry(self):
        pid = await self.propose()
        self.test_file.unlink()
        for contents in (None, "import unittest\n", SMOKE.replace("<= 10", "<= 0")):
            if contents is not None:
                self.test_file.write_text(contents, encoding="utf-8")
            res = await self.approve(pid)
            self.assertFalse(res["ok"])
            self.assertTrue(res["error"])
            self.assertEqual(self.store.get(pid).status, "test_failed")
            self.assertEqual(self.ledger.count_activations_last_24h(), 0)
            self.assertIn("return 0", self.target.read_text())
        self.test_file.write_text(SMOKE, encoding="utf-8")
        self.assertTrue((await self.approve(pid))["ok"])

    async def test_failed_verification_exception_and_restart_recovery(self):
        pid = await self.propose()
        with patch.object(CodeEvaluator, "run_regression_suite", side_effect=TimeoutError):
            self.assertFalse((await self.approve(pid))["ok"])
        prop = self.store.get(pid)
        self.assertEqual(prop.status, "test_failed")
        prop.status = "testing"
        self.store.upsert(prop)
        self.assertEqual(self.open_service().proposal_store.get(pid).status, "test_failed")
        self.assertTrue((await self.approve(pid))["ok"])

    async def test_declined_disabled_and_deployed_cannot_be_reapproved(self):
        pid = await self.propose()
        self.service.save_settings({"enabled": False})
        with self.assertRaises(ValueError):
            await self.approve(pid)
        self.service.save_settings({"enabled": True})
        self.service.dismiss_proposal(pid)
        with self.assertRaises(ValueError):
            await self.approve(pid)
        new_pid = await self.propose(new=2)
        self.assertTrue((await self.approve(new_pid))["ok"])
        with self.assertRaises(ValueError):
            await self.approve(new_pid)
        with self.assertRaises(ValueError):
            self.service.dismiss_proposal(new_pid)
        self.assertEqual(self.ledger.count_activations_last_24h(), 1)

    async def test_edit_during_test_and_cross_request_serialization(self):
        pid = await self.propose()
        entered, finish = threading.Event(), threading.Event()
        original = CodeEvaluator.run_regression_suite

        def delayed(*args, **kwargs):
            entered.set()
            if not finish.wait(8):
                raise TimeoutError
            return original(*args, **kwargs)

        with patch.object(CodeEvaluator, "run_regression_suite", delayed):
            task = asyncio.create_task(self.approve(pid))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 6))
                self.assertTrue(self.service.get_status()["running"])
                self.assertTrue(self.hub.self_updater.get_snapshot()["running"])
                with self.assertRaises(PatrolLockError):
                    await self.approve(pid)
                with self.assertRaises(PatrolLockError):
                    self.service.dismiss_proposal(pid)
                with self.assertRaises(PatrolLockError):
                    await self.rollback(pid)
                with self.assertRaises(PatrolLockError):
                    self.service.save_settings({"enabled": False})
                with self.assertRaises(PatrolLockError):
                    with PatrolLock(self.out / "patrol.lock"):
                        self.fail("锁被双重获取")
                self.target.write_bytes(b"# concurrent edit\n" + self.target.read_bytes())
            finally:
                finish.set()
            res = await task
        self.assertFalse(res["ok"])
        self.assertIn("concurrent edit", self.target.read_text())
        self.assertIn("return 0", self.target.read_text())
        self.assertFalse(self.service.is_running())
        self.assertFalse((await self.approve(pid))["ok"])
        self.assertEqual(self.ledger.count_activations_last_24h(), 0)

    async def test_commit_failure_reverts_write_and_counters(self):
        pid = await self.propose()
        original = RsiLedger.activation

        @contextmanager
        def fail_commit(*args, **kwargs):
            with original(*args, **kwargs) as key:
                yield key
                raise sqlite3.OperationalError("fixture")

        with patch.object(RsiLedger, "activation", fail_commit):
            self.assertFalse((await self.approve(pid))["ok"])
        self.assertIn("return 0", self.target.read_text())
        self.assertEqual(self.ledger.count_activations_last_24h(), 0)
        self.assertEqual(self.ledger.list_experiments(), [])
        self.assertTrue((await self.approve(pid))["ok"])

    async def test_activation_is_not_published_until_commit(self):
        pid = await self.propose()
        original = self.store.upsert

        def interrupt_final_save(prop):
            if prop.status == "deployed":
                self.assertEqual(self.store.get(pid).status, "testing")
                self.assertTrue(self.ledger.has_activation(pid))
                raise OSError("模拟提交后无法保存最终状态")
            return original(prop)

        with patch.object(self.store, "upsert", interrupt_final_save), self.assertRaisesRegex(ValueError, "勿重复审批"):
            await self.approve(pid)
        self.assertEqual(self.ledger.count_activations_last_24h(), 1)
        recovered = self.open_service().proposal_store.get(pid)
        self.assertEqual(recovered.status, "deployed")
        self.assertEqual(recovered.deployed_at, self.ledger.limited_activation_times()[pid, recovered.patch_sha256])
        self.assertIn("return 1", self.target.read_text())

    async def test_uncommitted_v0531_activation_blocks_new_writes(self):
        pid = await self.propose()
        self.assertTrue((await self.approve(pid))["ok"])
        with closing(sqlite3.connect(self.service.db_path)) as db, db:
            db.execute("DELETE FROM activations")
        self.assertEqual(self.open_service().proposal_store.get(pid).status, "recovery_failed")
        with self.assertRaisesRegex(ValueError, "恢复"):
            await self.approve(await self.propose(1, 2))
        self.assertIn("return 1", self.target.read_text())

    async def test_interrupted_rollback_checks_all_files_without_writing(self):
        pid = await self.propose(also_second=True)
        self.assertTrue((await self.approve(pid))["ok"])
        prop = self.store.get(pid)
        paths = [self.repo / name for name in prop.target_files]
        for n, status in ((0, "deployed"), (1, "recovery_failed"), (2, "rolled_back")):
            with self.subTest(restored=n):
                self.ledger.begin_rollback(idempotency_key=f"limited_{pid}_{n}", from_ref=pid,
                                           to_ref=prop.backup_rel_dir, reason="模拟中断")
                if n:
                    paths[n-1].write_bytes((self.out / prop.backup_rel_dir / prop.target_files[n-1]).read_bytes())
                snapshot = [p.read_bytes() for p in paths]
                for _ in range(2):
                    self.assertEqual(self.open_service().proposal_store.get(pid).status, status)
                    self.assertEqual([p.read_bytes() for p in paths], snapshot)
                self.assertFalse(self.ledger.unfinished_limited_rollbacks())
                self.assertEqual(self.ledger.count_activations_last_24h(), 1)

    async def test_partial_write_failure_is_compensated_in_both_directions(self):
        pid = await self.propose(also_second=True)
        original = revisions._replace

        def fail_second(path, expected, data):
            if path.name == "second.py":
                raise OSError("fixture")
            original(path, expected, data)

        with patch.object(revisions, "_replace", fail_second):
            self.assertFalse((await self.approve(pid))["ok"])
        self.assertIn("return 0", self.target.read_text())
        self.assertEqual(self.ledger.count_activations_last_24h(), 0)
        self.assertTrue((await self.approve(pid))["ok"])
        with patch.object(revisions, "_replace", fail_second), self.assertRaises(ValueError):
            await self.rollback(pid)
        self.assertIn("return 1", self.target.read_text())
        self.assertEqual(self.store.get(pid).status, "deployed")
        self.assertTrue((await self.rollback(pid))["ok"])

    def test_real_test_coverage_mapping(self):
        root = Path(__file__).resolve().parents[1]
        for backend in ("agy_acp", "codex_app_server"):
            tests = infer_regression_tests([f"dafeiyu_lite/backends/{backend}.py"], root)
            self.assertIn("tests.test_quota_parsing", tests)
        self.assertFalse(infer_regression_tests([CALC, "dafeiyu_lite/untested.py"], self.repo))

    async def test_corrupt_ledger_or_settings_never_silently_enable_approval(self):
        pid = await self.propose()
        self.service.settings_path.write_text('{"enabled":"false"}', encoding="utf-8")
        self.assertFalse(self.service.load_settings()["enabled"])
        self.assertFalse(self.service.load_settings()["collect_from_chat"])
        with self.assertRaises(ValueError):
            await self.approve(pid)
        self.service.save_settings({"enabled": True})
        self.service.db_path.write_bytes(b"not a database")
        summary = self.service.get_status()["ledger"]
        self.assertTrue(summary["error"])
        self.assertIsNone(summary["activations_24h"])
        with self.assertRaisesRegex(ValueError, "账本"):
            await self.approve(pid)
        self.assertIn("return 0", self.target.read_text())
        self.assertEqual(self.store.get(pid).status, "pending_review")

    async def test_first_cycle_persists_across_boot_and_obeys_pause(self):
        start = 1_700_000_000
        with patch("dafeiyu_lite.rsi.webui_service.time", SimpleNamespace(time=lambda: start)):
            self.service.start_scheduler()
            await self.service.close()
        service = self.open_service()
        self.assertEqual(service.get_status()["limited_cycle"]["next_cycle_at"], start + 86400)
        with patch.object(service, "start_limited_proposal_cycle") as trigger:
            clock = SimpleNamespace(time=lambda: start + 86399)
            with patch("dafeiyu_lite.rsi.webui_service.time", clock):
                service._run_due_cycle()
                trigger.assert_not_called()
                clock.time = lambda: start + 86400
                service._run_due_cycle()
                trigger.assert_called_once_with(source="daily_24h")
                service.save_settings({"enabled": False})
                self.assertEqual(service.get_status()["limited_cycle"]["next_cycle_at"], 0)
                service.save_settings({"enabled": True, "interval_hours": 48})
                self.assertEqual(service.get_status()["limited_cycle"]["next_cycle_at"], start + 3 * 86400)
