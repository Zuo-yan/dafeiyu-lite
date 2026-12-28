"""独立验证环境、模拟任务和候选分支发布的回归测试。"""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from dafeiyu_lite.rsi import (
    BUILTIN_META_POLICIES, CallablePatchProvider, CodeRsiEngine, ProblemTicket, ReplayPatchProvider,
    PatchEdit, RsiLedger, RsiWebService, VerifiedRollbackController, export_verified_candidate, run_rsi_patrol,
)
from dafeiyu_lite.rsi.evaluator import _run_python_subprocess, _tests_passed

TARGET = "dafeiyu_lite/fixture.py"
RESPONSE = json.dumps({"edits": [{"path": TARGET, "search": "return 0", "replace": "return 1"}]})
TICKET = ProblemTicket(
    ticket_id="fixture", category="bugfix", title="fixture", description="fixture", target_files=(TARGET,),
    repro_test_code="import unittest\nfrom dafeiyu_lite.fixture import value\n"
                    "class T(unittest.TestCase):\n    def test_it(self): self.assertEqual(value(), 1)\n",
)
POLICY = BUILTIN_META_POLICIES["m0_naive"]


class ContractTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "repo"
        self.out = root / "results"
        self.target = self.repo / TARGET
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(b"def value():\r\n    return 0\r\n")
        (self.target.parent / "__init__.py").touch()
        self.ledger = RsiLedger(self.out / "ledger.sqlite3")
        self.engine = CodeRsiEngine(source_root=self.repo, ledger=self.ledger)
        self.provider = ReplayPatchProvider({"fixture": [RESPONSE]})

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True, stderr=subprocess.PIPE).strip()

    def test_each_regression_module_must_run_a_passing_case(self):
        good = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n"
        (self.repo / "first.py").write_text(good)
        for bad in ("import unittest\n", good.replace("pass", "self.skipTest('fixture')"),
                    good.replace("def test_ok(self): pass", "@unittest.expectedFailure\n    def test_ok(self): self.fail()")):
            (self.repo / "second.py").write_text(bad)
            ok, detail, _ = self.engine.evaluator.run_regression_suite(self.repo, regression_tests=("first", "second"))
            self.assertFalse(ok)
            self.assertIn("second", detail)
        self.assertTrue(_tests_passed(0, "Ran 3 tests in 0.1s\n\nOK (skipped=1, expected failures=1)\n"))
        self.assertFalse(_tests_passed(0, "Ran 1 test in 0.1s\n\nFAILED (failures=1)\n"))

    def test_multiple_regression_modules_share_one_timeout(self):
        evaluator = self.engine.evaluator
        with patch("dafeiyu_lite.rsi.evaluator.time.perf_counter", side_effect=[0, 0, 2, 3]), \
                patch("dafeiyu_lite.rsi.evaluator._run_python_subprocess",
                      return_value=(0, "", "Ran 1 test in 0.1s\n\nOK\n", 10)) as run:
            self.assertTrue(evaluator.run_regression_suite(self.repo, regression_tests=("first", "second"))[0])
        self.assertEqual([c.kwargs["timeout_sec"] for c in run.call_args_list],
                         [evaluator.test_timeout_sec, evaluator.test_timeout_sec - 2])

    def test_benchmark_requires_finite_positive_measurements(self):
        for elapsed in (False, True, 0, -1, float("nan"), float("inf"), "1", 1.5):
            with patch("dafeiyu_lite.rsi.evaluator._run_python_subprocess",
                       return_value=(0, json.dumps({"elapsed_ms": elapsed}), "", 1)):
                ok, _, _ = self.engine.evaluator._run_benchmark_once(self.repo, "pass")
                self.assertEqual(ok, elapsed == 1.5)

    def init_repo(self):
        self.git("init", "-b", "main")
        self.git("config", "core.autocrlf", "false")
        self.git("add", ".")
        self.git("-c", "user.name=test", "-c", "user.email=test@local", "commit", "-m", "base")

    async def test_contract_mismatches_stop_before_model(self):
        contract = self.engine.evaluator.contract_for(
            self.repo, TICKET, model_id=self.provider.model_id, policy_id=POLICY.policy_id)
        for field, bad in (("task_id", "x"), ("base_sha", "different"), ("model_id", "stale"),
                           ("meta_policy_id", "z"), ("allowed_files", ("x",)), ("python_version", "0.1"),
                           ("source_digest", "bad"), ("simulation", True)):
            res = await self.engine.run_ticket(ticket=TICKET, provider=self.provider, meta_policy=POLICY,
                                               contract_override=replace(contract, **{field: bad}))
            self.assertEqual(res.status, "inconclusive_contract", field)
        self.assertEqual(self.provider.prompts_seen, [])

    async def test_drift_after_generation_and_unusable_reproduction(self):
        async def drift(prompt, purpose):
            self.target.write_text("def value():\n    return 0\n# local edit\n", encoding="utf-8")
            return RESPONSE, "other"

        result = await self.engine.run_ticket(
            ticket=TICKET, provider=CallablePatchProvider(drift, model_id="original"), meta_policy=POLICY)
        self.assertEqual(result.status, "inconclusive_contract")
        for script in ("import unittest\n", "raise ImportError('fixture')"):
            ticket = replace(TICKET, repro_test_code=script)
            res = await self.engine.run_ticket(ticket=ticket, provider=self.provider, meta_policy=POLICY)
            self.assertEqual(res.status, "inconclusive_precondition")
        self.assertFalse(self.provider.prompts_seen)

    async def test_simulation_is_a_report_only(self):
        self.init_repo()
        summary = await run_rsi_patrol(
            repo_root=self.repo, out_dir=self.out, db_path=self.ledger.db_path, tickets=[TICKET],
            overlays_by_ticket={"fixture": {TARGET: self.target.read_text()}}, provider=self.provider,
            save_local_branch=True)
        self.assertFalse(summary.errors)
        self.assertEqual(len(summary.simulations), 1)
        self.assertEqual(summary.accepted_candidates, [])
        self.assertFalse((self.out / "candidates").exists())
        self.assertFalse(self.git("branch", "--list", "rsi-candidate/*"))

    async def test_advanced_promotion_rejects_changed_content_and_corrupt_snapshot(self):
        result = await self.engine.run_ticket(ticket=TICKET, provider=self.provider, meta_policy=POLICY)
        candidate = result.accepted_candidate
        controller = VerifiedRollbackController(target_root=self.repo, backup_dir=self.out / "snap", ledger=self.ledger)
        edit = PatchEdit(TARGET, "return 0", "return 1")
        original = self.target.read_bytes()
        snapshot = controller.snapshot_files([TARGET])
        self.assertEqual((snapshot / TARGET).read_bytes(), original)
        args = dict(candidate=candidate, from_sha="base", verify_fn=lambda root: (True, "ok"))
        self.assertFalse(controller.promote_with_post_verify(edits=[replace(edit, replace="return 2")], **args)[0])
        self.assertEqual(self.target.read_bytes(), original)
        self.assertEqual(self.ledger.count_activations_last_24h(), 0)
        self.assertTrue(controller.promote_with_post_verify(edits=[edit], **args)[0])
        folder, = list(controller.backup_dir.glob("pre_*"))
        (folder / TARGET).write_bytes(b"# corrupt")
        op = controller.execute_verified_rollback(
            idempotency_key="corrupt", from_ref=candidate.candidate_id, to_ref=folder.name,
            verify_fn=lambda root: (True, "ok"), reason="test")
        self.assertEqual(op.state, "recovery_failed")
        self.assertTrue(controller.evolution_frozen)
        self.assertIn("return 1", self.target.read_text())

    async def test_health_exception_rolls_back_but_never_discards_a_later_edit(self):
        result = await self.engine.run_ticket(ticket=TICKET, provider=self.provider, meta_policy=POLICY)
        controller = VerifiedRollbackController(target_root=self.repo, backup_dir=self.out / "snap", ledger=self.ledger)

        def concurrent_change(root):
            self.target.write_bytes(b"# later\n" + self.target.read_bytes())
            raise RuntimeError("offline failure")

        success, _, op = controller.promote_with_post_verify(
            candidate=result.accepted_candidate, from_sha="base", verify_fn=concurrent_change,
            edits=[PatchEdit(TARGET, "return 0", "return 1")])
        self.assertFalse(success)
        self.assertEqual(op.state, "recovery_failed")
        self.assertTrue(controller.evolution_frozen)
        self.assertIn("# later", self.target.read_text())

    async def test_branch_must_match_verified_tree_even_on_retry(self):
        self.init_repo()
        res = await self.engine.run_ticket(ticket=TICKET, provider=self.provider, meta_policy=POLICY)
        record = res.accepted_candidate
        self.assertIsNotNone(record)
        args = dict(repo_root=self.repo, ticket=TICKET, out_dir=self.out, git_head=self.git("rev-parse", "HEAD"),
                    save_local_branch=True, record=record)
        first = export_verified_candidate(**args)
        branch = first["local_branch"]
        self.assertTrue(branch)
        self.assertEqual(self.git("show", f"{branch}:{TARGET}"), "def value():\n    return 1")
        self.assertEqual(export_verified_candidate(**args)["local_branch"], branch)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.git("branch", "--show-current"), "main")
        # 在这个一次性仓库里复现旧版遗留的同名空分支。
        self.git("branch", "-m", branch, "previous")
        self.git("branch", branch)
        self.assertEqual(export_verified_candidate(**args)["local_branch"], "")
        self.assertEqual(self.git("rev-parse", branch), args["git_head"])

    async def test_standalone_provider_keeps_workflow_specific_json(self):
        svc = RsiWebService(SimpleNamespace(), repo_root=self.repo, out_dir=self.out)
        call, provider = svc._build_llm_caller(eff_model="offline", llm_timeout=30)
        fake = SimpleNamespace(complete_text=AsyncMock(), close=AsyncMock())
        provider._backend = fake
        try:
            for response in (RESPONSE, '{"proposals":[]}'):
                fake.complete_text.return_value = (response, "offline", 1, {})
                self.assertEqual(await call("prompt", "test"), (response, "offline"))
        finally:
            await provider.close()
        fake.close.assert_awaited_once()

    def test_test_process_does_not_receive_parent_environment(self):
        with patch.dict(os.environ, {"RSI_PRIVATE_FIXTURE": "sentinel"}):
            rc, out, err, _ = _run_python_subprocess(
                python_exe=sys.executable, cwd=self.repo,
                args=["-c", "import os; assert 'RSI_PRIVATE_FIXTURE' not in os.environ"])
        self.assertEqual(rc, 0, (out, err))
