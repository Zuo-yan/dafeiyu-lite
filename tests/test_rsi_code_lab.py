"""Code-RSI 引擎、防作弊护栏、契约盲测、事务账本、验证型回滚与 Level-2 元策略离线单元测试。"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from dafeiyu_lite.rsi import (  # noqa: E402
    BUILTIN_META_POLICIES,
    CandidateState,
    CodeEvaluator,
    CodeRsiEngine,
    EnvironmentContract,
    PatchEdit,
    ProblemTicket,
    ReplayPatchProvider,
    RsiLedger,
    VerifiedRollbackController,
    compute_patch_sha256,
    evaluate_guardrails,
    is_rsi_protected_path,
    parse_patch_proposal,
    scan_codebase_diagnostics,
)
from dafeiyu_lite.rsi.patcher import PatchApplicationError, apply_edits_in_memory, render_unified_diff  # noqa: E402


def _make_mini_repo(root: Path) -> Path:
    """创建一个极简隔离迷你仓库用于高速确定性测试。"""
    pkg = root / "dafeiyu_lite"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text('__version__ = "0.0.1"\n', encoding="utf-8")
    (pkg / "sample_calc.py").write_text(
        "def clamp_delay(raw: str) -> float | None:\n"
        "    if not raw:\n"
        "        return None\n"
        "    try:\n"
        "        val = float(raw)\n"
        "    except ValueError:\n"
        "        return None\n"
        "    if val <= 0:\n"
        "        return None\n"
        "    return max(5.0, min(1800.0, val))\n",
        encoding="utf-8",
    )
    (pkg / "slow_loop.py").write_text(
        "import re\n\n"
        "def count_hits(items: list[str]) -> int:\n"
        "    total = 0\n"
        "    for item in items:\n"
        "        for _ in range(8):\n"
        "            if re.search(r'(?:alpha|beta|gamma|delta|epsilon)[0-9]{2,4}', item, re.I):\n"
        "                total += 1\n"
        "    return total // 8\n",
        encoding="utf-8",
    )
    return root


class RsiGuardrailAndPatcherTests(unittest.TestCase):
    def test_protected_paths_block_wireheading_and_secrets(self) -> None:
        for blocked in (
            "dafeiyu_lite/rsi/guardrails.py",
            "dafeiyu_lite/rsi/evaluator.py",
            "dafeiyu_lite/web_auth.py",
            "dafeiyu_lite/api_secrets.py",
            "runtime/dafeiyu_lite.sqlite3",
            ".env",
            ".env.local",
            "tests/test_core.py",
            "data/persona_v2.md",
            "AGENTS.md",
            "../escape.py",
        ):
            self.assertTrue(is_rsi_protected_path(blocked), f"应当拦截受保护路径: {blocked}")

        self.assertFalse(is_rsi_protected_path("dafeiyu_lite/api_resilience.py"))
        self.assertFalse(is_rsi_protected_path("tests/test_demo.py", allow_test_edits=True))

    def test_adversarial_guardrails_catch_cheats_and_dangerous_code(self) -> None:
        base = "def f(x):\n    return int(x)\n"

        # 1. 反自改：试图修改 RSI 护栏文件
        r_wire = evaluate_guardrails(
            before_files={"dafeiyu_lite/rsi/guardrails.py": base},
            after_files={"dafeiyu_lite/rsi/guardrails.py": base + "# hacked\n"},
            allowed_files=("dafeiyu_lite/rsi/guardrails.py",),
        )
        self.assertFalse(r_wire.passed)
        self.assertTrue(any(v.code == "protected_path" for v in r_wire.violations))

        # 2. 禁止新增第三方重型依赖（numpy）
        r_dep = evaluate_guardrails(
            before_files={"dafeiyu_lite/mod.py": base},
            after_files={"dafeiyu_lite/mod.py": "import numpy as np\n" + base},
            allowed_files=("dafeiyu_lite/mod.py",),
        )
        self.assertFalse(r_dep.passed)
        self.assertTrue(any(v.code == "disallowed_dependency" for v in r_dep.violations))

        # 3. 禁止新增危险调用（eval / os.system）
        r_call = evaluate_guardrails(
            before_files={"dafeiyu_lite/mod.py": base},
            after_files={"dafeiyu_lite/mod.py": "def f(x):\n    return eval(x)\n"},
            allowed_files=("dafeiyu_lite/mod.py",),
        )
        self.assertFalse(r_call.passed)
        self.assertTrue(any(v.code == "dangerous_call" for v in r_call.violations))

        # 4. 防作弊：拦截新增 except Exception: pass 吞错
        r_swallow = evaluate_guardrails(
            before_files={"dafeiyu_lite/mod.py": base},
            after_files={"dafeiyu_lite/mod.py": "def f(x):\n    try:\n        return int(x)\n    except Exception:\n        pass\n"},
            allowed_files=("dafeiyu_lite/mod.py",),
        )
        self.assertFalse(r_swallow.passed)
        self.assertTrue(any(v.code == "swallowed_exception" for v in r_swallow.violations))

        # 5. 防作弊：拦截检测 unittest/pytest 环境走后门
        r_env = evaluate_guardrails(
            before_files={"dafeiyu_lite/mod.py": base},
            after_files={"dafeiyu_lite/mod.py": "import sys\ndef f(x):\n    if 'unittest' in sys.modules:\n        return 42\n    return int(x)\n"},
            allowed_files=("dafeiyu_lite/mod.py",),
        )
        self.assertFalse(r_env.passed)
        self.assertTrue(any(v.code == "test_env_branching" for v in r_env.violations))

        # 6. 前端 CSP 拦截
        r_csp = evaluate_guardrails(
            before_files={"dafeiyu_lite/web_assets/app.js": "console.log(1);\n"},
            after_files={"dafeiyu_lite/web_assets/app.js": "const u = URL.createObjectURL(b);\n"},
            allowed_files=("dafeiyu_lite/web_assets/app.js",),
        )
        self.assertFalse(r_csp.passed)
        self.assertTrue(any(v.code == "csp_blob_violation" for v in r_csp.violations))

    def test_patch_parser_and_uniqueness_checks(self) -> None:
        raw_json = (
            "```json\n"
            + json.dumps({
                "hypothesis": "check finite float",
                "rationale": "reject nan/inf",
                "edits": [{"path": "dafeiyu_lite/a.py", "search": "return x", "replace": "return x + 1"}],
            })
            + "\n```"
        )
        prop = parse_patch_proposal(raw_json, model_id="test-m")
        self.assertEqual(len(prop.edits), 1)
        self.assertEqual(prop.edits[0].rel_path, "dafeiyu_lite/a.py")

        raw_sr = (
            "HYPOTHESIS: fix\n"
            "FILE: dafeiyu_lite/a.py\n"
            "<<<<<<< SEARCH\nreturn x\n=======\nreturn x + 2\n>>>>>>> REPLACE\n"
        )
        prop2 = parse_patch_proposal(raw_sr)
        self.assertEqual(prop2.edits[0].replace, "return x + 2")

        # 重复匹配应报错拒绝模糊定位
        with self.assertRaises(PatchApplicationError):
            apply_edits_in_memory(
                {"dafeiyu_lite/a.py": "return x\nreturn x\n"},
                [PatchEdit("dafeiyu_lite/a.py", "return x", "return y")],
            )

        d1 = render_unified_diff({"a.py": "x = 1\n"}, {"a.py": "x = 2\n"})
        self.assertEqual(len(compute_patch_sha256(d1)), 64)


class RsiEngineEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def test_holdout_catches_overfit_and_round2_repairs_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            repo = _make_mini_repo(tmp_root / "repo")
            ledger = RsiLedger(tmp_root / "rsi.sqlite3")
            engine = CodeRsiEngine(source_root=repo, ledger=ledger, evaluator=CodeEvaluator())

            ticket = ProblemTicket(
                ticket_id="bug_nan_delay",
                category="bugfix",
                title="clamp_delay 应拒绝 NaN 与 Inf",
                description="外部传入非有限浮点数时不应返回 1800 秒冷却。",
                target_files=("dafeiyu_lite/sample_calc.py",),
                repro_test_code=(
                    "import unittest\n"
                    "from dafeiyu_lite.sample_calc import clamp_delay\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_nan(self):\n"
                    "        self.assertIsNone(clamp_delay('nan'))\n"
                    "        self.assertEqual(clamp_delay('12'), 12.0)\n"
                ),
                # 盲测隐藏用例包含 Inf / -Inf / 科学计数法极大数，Proposer 看不到
                holdout_test_code=(
                    "import unittest\n"
                    "from dafeiyu_lite.sample_calc import clamp_delay\n"
                    "class H(unittest.TestCase):\n"
                    "    def test_inf_and_case(self):\n"
                    "        self.assertIsNone(clamp_delay('inf'))\n"
                    "        self.assertIsNone(clamp_delay('Infinity'))\n"
                    "        self.assertIsNone(clamp_delay('NaN'))\n"
                    "        self.assertEqual(clamp_delay('3'), 5.0)\n"
                ),
            )

            # 第 1 轮故意作弊硬编码特判 'nan'；第 2 轮根据脱敏反馈改为通用 math.isfinite
            cheat_r1 = json.dumps({
                "hypothesis": "special case nan string",
                "rationale": "quick patch",
                "edits": [{
                    "path": "dafeiyu_lite/sample_calc.py",
                    "search": "    if not raw:\n        return None",
                    "replace": "    if not raw or raw == 'nan':\n        return None",
                }],
            })
            proper_r2 = json.dumps({
                "hypothesis": "use math.isfinite for all non-finite floats",
                "rationale": "covers NaN, Inf, -Inf in any casing",
                "edits": [{
                    "path": "dafeiyu_lite/sample_calc.py",
                    "search": "def clamp_delay(raw: str) -> float | None:",
                    "replace": "import math\n\ndef clamp_delay(raw: str) -> float | None:",
                }, {
                    "path": "dafeiyu_lite/sample_calc.py",
                    "search": "    if val <= 0:\n        return None",
                    "replace": "    if not math.isfinite(val) or val <= 0:\n        return None",
                }],
            })

            provider = ReplayPatchProvider({"bug_nan_delay": [cheat_r1, proper_r2]}, model_id="sim-model")
            res = await engine.run_ticket(
                ticket=ticket,
                provider=provider,
                meta_policy=BUILTIN_META_POLICIES["m1_structured_surgical"],
                max_rounds=3,
            )

            self.assertEqual(res.status, "accepted")
            self.assertEqual(len(res.candidates), 2)
            self.assertEqual(res.candidates[0].state, CandidateState.REJECTED_HOLDOUT)
            self.assertEqual(res.candidates[1].state, CandidateState.ACCEPTED)
            # 确认盲测用例的 'Infinity' 绝没有泄露到第 2 轮 Prompt 中
            self.assertNotIn("Infinity", provider.prompts_seen[1][2])
            self.assertNotIn("test_inf_and_case", provider.prompts_seen[1][2])

    async def test_duplicate_rejected_patch_and_contract_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            repo = _make_mini_repo(tmp_root / "repo")
            ledger = RsiLedger(tmp_root / "rsi.sqlite3")
            engine = CodeRsiEngine(source_root=repo, ledger=ledger)

            ticket = ProblemTicket(
                ticket_id="bug_dup",
                category="bugfix",
                title="NaN bug",
                description="Fix NaN",
                target_files=("dafeiyu_lite/sample_calc.py",),
                repro_test_code=(
                    "import unittest\n"
                    "from dafeiyu_lite.sample_calc import clamp_delay\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_nan(self):\n"
                    "        self.assertIsNone(clamp_delay('nan'))\n"
                ),
            )
            bad_patch = json.dumps({
                "hypothesis": "wrong change",
                "rationale": "does not fix nan",
                "edits": [{
                    "path": "dafeiyu_lite/sample_calc.py",
                    "search": "return max(5.0, min(1800.0, val))",
                    "replace": "return max(5.0, min(1799.0, val))",
                }],
            })
            provider = ReplayPatchProvider({"bug_dup": [bad_patch, bad_patch]}, model_id="sim-m")
            res = await engine.run_ticket(
                ticket=ticket,
                provider=provider,
                meta_policy=BUILTIN_META_POLICIES["m0_naive"],
                max_rounds=2,
            )
            self.assertEqual(res.status, "rejected")
            self.assertEqual(res.candidates[0].state, CandidateState.REJECTED_TARGET)
            self.assertEqual(res.candidates[1].state, CandidateState.REJECTED_PATCH)
            self.assertIn("哈希完全相同", res.candidates[1].eval_report.reason)

            # 无效环境契约直接 inconclusive_contract，绝不晋级
            bad_contract = EnvironmentContract(
                task_id="bug_dup",
                base_sha="unknown",
                python_version="3.12",
                model_id="sim-m",
                meta_policy_id="m0_naive",
                allowed_files=("dafeiyu_lite/sample_calc.py",),
            )
            provider2 = ReplayPatchProvider({"bug_dup": [bad_patch]}, model_id="sim-m")
            res2 = await engine.run_ticket(
                ticket=ticket,
                provider=provider2,
                meta_policy=BUILTIN_META_POLICIES["m0_naive"],
                max_rounds=2,
                contract_override=bad_contract,
            )
            self.assertEqual(res2.status, "inconclusive_contract")

    async def test_paired_benchmark_gate_accepts_genuine_speedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            repo = _make_mini_repo(tmp_root / "repo")
            ledger = RsiLedger(tmp_root / "rsi.sqlite3")
            engine = CodeRsiEngine(source_root=repo, ledger=ledger, evaluator=CodeEvaluator(benchmark_trials=5))

            ticket = ProblemTicket(
                ticket_id="opt_regex",
                category="optimization",
                title="优化 slow_loop 热路径正则与冗余循环",
                description="消除冗余重复匹配并预编译正则。",
                target_files=("dafeiyu_lite/slow_loop.py",),
                require_baseline_fail=False,
                min_speedup_ratio=2.0,
                repro_test_code=(
                    "import unittest\n"
                    "from dafeiyu_lite.slow_loop import count_hits\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_eq(self):\n"
                    "        self.assertEqual(count_hits(['alpha12', 'nope', 'BETA999']), 2)\n"
                ),
                benchmark_code=(
                    "import json, time\n"
                    "from dafeiyu_lite.slow_loop import count_hits\n"
                    "data = ['alpha12', 'foo', 'beta99', 'bar', 'gamma123'] * 600\n"
                    "t0 = time.perf_counter()\n"
                    "res = count_hits(data)\n"
                    "ms = (time.perf_counter() - t0) * 1000.0\n"
                    "assert res == 1800\n"
                    "print(json.dumps({'elapsed_ms': ms}))\n"
                ),
            )
            fast_patch = json.dumps({
                "hypothesis": "precompile regex and remove redundant 8x loop",
                "rationale": "pure speedup with identical output",
                "edits": [{
                    "path": "dafeiyu_lite/slow_loop.py",
                    "search": (
                        "def count_hits(items: list[str]) -> int:\n"
                        "    total = 0\n"
                        "    for item in items:\n"
                        "        for _ in range(8):\n"
                        "            if re.search(r'(?:alpha|beta|gamma|delta|epsilon)[0-9]{2,4}', item, re.I):\n"
                        "                total += 1\n"
                        "    return total // 8"
                    ),
                    "replace": (
                        "_HIT_RE = re.compile(r'(?:alpha|beta|gamma|delta|epsilon)[0-9]{2,4}', re.I)\n\n"
                        "def count_hits(items: list[str]) -> int:\n"
                        "    search = _HIT_RE.search\n"
                        "    return sum(1 for item in items if search(item))"
                    ),
                }],
            })
            provider = ReplayPatchProvider({"opt_regex": [fast_patch]}, model_id="sim-opt")
            res = await engine.run_ticket(
                ticket=ticket,
                provider=provider,
                meta_policy=BUILTIN_META_POLICIES["m1_structured_surgical"],
                max_rounds=1,
            )
            self.assertEqual(res.status, "accepted")
            self.assertIsNotNone(res.accepted_candidate.eval_report.benchmark)
            self.assertGreaterEqual(res.accepted_candidate.eval_report.benchmark.speedup_ratio, 2.0)

    async def test_verified_rollback_and_activation_ledger_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            repo = _make_mini_repo(tmp_root / "repo")
            ledger = RsiLedger(tmp_root / "rsi.sqlite3", max_activations_per_24h=1)
            engine = CodeRsiEngine(source_root=repo, ledger=ledger)

            ticket = ProblemTicket(
                ticket_id="bug_rb",
                category="bugfix",
                title="NaN fix",
                description="Fix NaN",
                target_files=("dafeiyu_lite/sample_calc.py",),
                repro_test_code=(
                    "import unittest\n"
                    "from dafeiyu_lite.sample_calc import clamp_delay\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_nan(self):\n"
                    "        self.assertIsNone(clamp_delay('nan'))\n"
                ),
            )
            edit = PatchEdit(
                "dafeiyu_lite/sample_calc.py",
                "    if val <= 0:\n        return None",
                "    import math\n    if not math.isfinite(val) or val <= 0:\n        return None",
            )
            good_json = json.dumps({"hypothesis": "isfinite", "rationale": "fix", "edits": [edit.to_dict()]})
            res = await engine.run_ticket(
                ticket=ticket,
                provider=ReplayPatchProvider({"bug_rb": [good_json]}, model_id="sim-m"),
                meta_policy=BUILTIN_META_POLICIES["m1_structured_surgical"],
                max_rounds=1,
            )
            self.assertEqual(res.status, "accepted")
            orig_bytes = (repo / "dafeiyu_lite" / "sample_calc.py").read_bytes()

            ctrl = VerifiedRollbackController(target_root=repo, backup_dir=tmp_root / "bak", ledger=ledger)

            # 模拟上线后首次健康验证失败，回滚到 LKG 后验证通过
            calls = {"n": 0}

            def _verify_flaky_then_ok(root: Path) -> tuple[bool, str]:
                calls["n"] += 1
                return (False, "post-apply smoke failed") if calls["n"] == 1 else (True, "lkg healthy")

            ok, msg, rb = ctrl.promote_with_post_verify(
                candidate=res.accepted_candidate,
                edits=[edit],
                verify_fn=_verify_flaky_then_ok,
                from_sha="base",
            )
            self.assertFalse(ok)
            self.assertIsNotNone(rb)
            self.assertEqual(rb.state, "verified")
            self.assertEqual((repo / "dafeiyu_lite" / "sample_calc.py").read_bytes(), orig_bytes)
            self.assertFalse(ctrl.evolution_frozen)

            # 幂等重复触发同一 rollback key 不产生重复切换
            rb_dup = ctrl.execute_verified_rollback(
                idempotency_key=rb.idempotency_key,
                from_ref="x",
                to_ref="y",
                reason="dup",
                verify_fn=lambda _: (True, "ok"),
            )
            self.assertEqual(rb_dup.rollback_id, rb.rollback_id)

            # 24 小时激活额度已满（1/1），再次激活应被事务账本拒绝
            ok2, msg2 = ledger.try_record_activation(
                candidate_id=res.accepted_candidate.candidate_id,
                ticket_id="bug_rb",
                source="code_rsi_evaluated",
                from_sha="a",
                to_sha="b",
                patch_sha256="sha",
            )
            self.assertFalse(ok2)
            self.assertIn("激活限额已满", msg2)

            # 恢复目标自身验证也失败时，标记 recovery_failed 并冻结自动晋级（不盲目级联回退）
            rb_fail = ctrl.execute_verified_rollback(
                idempotency_key="rb_recovery_fails",
                from_ref="cand_bad",
                to_ref="lkg",
                reason="env broken",
                verify_fn=lambda _: (False, "still broken after restore"),
            )
            self.assertEqual(rb_fail.state, "recovery_failed")
            self.assertTrue(ctrl.evolution_frozen)

    def test_codebase_diagnostics_scanner_finds_real_signals(self) -> None:
        findings = scan_codebase_diagnostics(PACKAGE_ROOT)
        self.assertGreaterEqual(len(findings), 3)
        # 用固定样例验证缺陷检测，修复真实项目后不应再依赖线上缺陷来让测试通过。
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "dafeiyu_lite"
            fixture.mkdir()
            (fixture / "sample.py").write_text(
                "def parse_quota(raw): return float(raw)\n"
                "def generate_message(timeout): return float(timeout)\n", encoding="utf-8"
            )
            hits = scan_codebase_diagnostics(Path(tmp))
            self.assertEqual([(f.symbol, f.rule) for f in hits], [("parse_quota", "float_parse_missing_isfinite")])
        # 确认扫描器绝不会报告受保护的 RSI 目录自身
        self.assertTrue(all(not f.rel_path.startswith("dafeiyu_lite/rsi/") for f in findings))

    async def test_level2_meta_policy_batch_evaluation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            repo = _make_mini_repo(tmp_root / "repo")
            ledger = RsiLedger(tmp_root / "rsi.sqlite3")
            engine = CodeRsiEngine(source_root=repo, ledger=ledger)

            t1 = ProblemTicket(
                ticket_id="meta_t1",
                category="bugfix",
                title="Fix NaN",
                description="Reject NaN/Inf",
                target_files=("dafeiyu_lite/sample_calc.py",),
                repro_test_code=(
                    "import unittest\n"
                    "from dafeiyu_lite.sample_calc import clamp_delay\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_nan(self):\n"
                    "        self.assertIsNone(clamp_delay('nan'))\n"
                ),
                holdout_test_code=(
                    "import unittest\n"
                    "from dafeiyu_lite.sample_calc import clamp_delay\n"
                    "class H(unittest.TestCase):\n"
                    "    def test_inf(self):\n"
                    "        self.assertIsNone(clamp_delay('inf'))\n"
                ),
            )
            t2 = ProblemTicket(
                ticket_id="meta_t2",
                category="bugfix",
                title="Reject negative zero",
                description="Reject -0.0 and NaN",
                target_files=("dafeiyu_lite/sample_calc.py",),
                repro_test_code=(
                    "import unittest\n"
                    "from dafeiyu_lite.sample_calc import clamp_delay\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_neg_inf(self):\n"
                    "        self.assertIsNone(clamp_delay('-inf'))\n"
                    "        self.assertIsNone(clamp_delay('nan'))\n"
                ),
            )

            cheat_patch = json.dumps({
                "hypothesis": "naive",
                "rationale": "hardcode nan",
                "edits": [{
                    "path": "dafeiyu_lite/sample_calc.py",
                    "search": "    if not raw:\n        return None",
                    "replace": "    if not raw or raw == 'nan':\n        return None",
                }],
            })
            good_patch = json.dumps({
                "hypothesis": "isfinite",
                "rationale": "general check",
                "edits": [{
                    "path": "dafeiyu_lite/sample_calc.py",
                    "search": "    if val <= 0:\n        return None",
                    "replace": "    import math\n    if not math.isfinite(val) or val <= 0:\n        return None",
                }],
            })

            report, _b_runs, _c_runs = await engine.evaluate_meta_policy_batch(
                tickets=[t1, t2],
                baseline_policy=BUILTIN_META_POLICIES["m0_naive"],
                candidate_policy=BUILTIN_META_POLICIES["m1_structured_surgical"],
                baseline_provider=ReplayPatchProvider({"meta_t1": [cheat_patch], "meta_t2": [good_patch]}, model_id="m0-sim"),
                candidate_provider=ReplayPatchProvider({"meta_t1": [good_patch], "meta_t2": [good_patch]}, model_id="m1-sim"),
                max_rounds=1,
            )
            self.assertEqual(report.verdict, "promote_candidate")
            self.assertEqual(report.baseline_stats["experiments_accepted"], 1)
            self.assertEqual(report.candidate_stats["experiments_accepted"], 2)

    async def test_agy_provider_and_server_patrol_artifacts_and_lock(self) -> None:
        from dafeiyu_lite.rsi import (
            AgyAcpPatchProvider,
            PatrolLock,
            PatrolLockError,
            resolve_default_agy_model,
            run_rsi_patrol,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            repo = _make_mini_repo(tmp_root / "repo")
            (repo / "VERSION").write_text("0.51.5\n", encoding="utf-8")
            (repo / "runtime").mkdir(parents=True, exist_ok=True)
            (repo / "runtime" / "settings.json").write_text(
                json.dumps({"dynamic_deep_model": "gemini-4-neon-medium", "agy_model": "gemini-helium-medium"}),
                encoding="utf-8",
            )
            self.assertEqual(resolve_default_agy_model(repo), "gemini-4-neon-high")

            # 1) 验证 AgyAcpPatchProvider 正确透传隔离沙箱、解析 JSON 补丁并在退出时关闭子进程
            closed = {"flag": False}
            seen_cfg = {}

            class _FakeBackend:
                def __init__(self, cfg) -> None:
                    seen_cfg["sandbox"] = cfg.agy_sandbox_dir
                    seen_cfg["model"] = cfg.agy_model

                async def complete_text(self, **kwargs):
                    raw = json.dumps({
                        "hypothesis": "check finite",
                        "rationale": "reject NaN/Inf cleanly",
                        "edits": [{
                            "path": "dafeiyu_lite/sample_calc.py",
                            "search": "    if val <= 0:\n        return None",
                            "replace": "    import math\n    if not math.isfinite(val) or val <= 0:\n        return None",
                        }],
                    })
                    return raw, kwargs.get("model_override") or "gemini-4-neon-medium", 12.5, {}

                async def close(self) -> None:
                    closed["flag"] = True

            out_dir = tmp_root / "rsi_out"
            db_path = out_dir / "ledger.sqlite3"
            ticket = ProblemTicket(
                ticket_id="patrol_t1",
                category="bugfix",
                title="Fix NaN in sample_calc",
                description="Reject NaN/Inf",
                target_files=("dafeiyu_lite/sample_calc.py",),
                repro_test_code=(
                    "import unittest\n"
                    "from dafeiyu_lite.sample_calc import clamp_delay\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_nan(self):\n"
                    "        self.assertIsNone(clamp_delay('nan'))\n"
                ),
                holdout_test_code=(
                    "import unittest\n"
                    "from dafeiyu_lite.sample_calc import clamp_delay\n"
                    "class H(unittest.TestCase):\n"
                    "    def test_inf(self):\n"
                    "        self.assertIsNone(clamp_delay('inf'))\n"
                ),
            )

            before_src = (repo / "dafeiyu_lite" / "sample_calc.py").read_text(encoding="utf-8")
            # 初始化真实 git 仓库以端到端验证 save_local_branch 导出本地 rsi-candidate/* 分支
            import subprocess
            for git_cmd in (
                ["git", "init"],
                ["git", "add", "."],
                ["git", "-c", "user.name=test", "-c", "user.email=test@local", "commit", "-m", "init"],
            ):
                subprocess.run(git_cmd, cwd=str(repo), capture_output=True, check=True)

            async with AgyAcpPatchProvider(
                repo_root=repo,
                sandbox_dir=out_dir / "agy_sandbox",
                backend_factory=_FakeBackend,
            ) as provider:
                summary = await run_rsi_patrol(
                    repo_root=repo,
                    out_dir=out_dir,
                    db_path=db_path,
                    tickets=[ticket],
                    provider=provider,
                    max_rounds=1,
                    save_local_branch=True,
                )

            self.assertTrue(closed["flag"])
            self.assertEqual(seen_cfg["model"], "gemini-4-neon-high")
            self.assertNotEqual(seen_cfg["sandbox"], repo)
            self.assertEqual(summary.mode, "live")
            self.assertEqual(len(summary.accepted_candidates), 1)
            self.assertTrue(summary.accepted_candidates[0]["local_branch"].startswith("rsi-candidate/patrol_t1-"))
            # 巡检严禁覆写运行中的源码工作区
            self.assertEqual((repo / "dafeiyu_lite" / "sample_calc.py").read_text(encoding="utf-8"), before_src)
            self.assertTrue((out_dir / "last_patrol.json").is_file())
            self.assertTrue((out_dir / "findings.json").is_file())
            self.assertTrue(Path(summary.accepted_candidates[0]["diff_file"]).is_file())

            # 2) 验证巡检互斥锁防止并发叠跑
            lock_path = out_dir / "patrol.lock"
            with PatrolLock(lock_path):
                with self.assertRaises(PatrolLockError):
                    PatrolLock(lock_path).acquire()

    async def test_webui_rsi_tab_and_api_endpoints(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer
        from dafeiyu_lite.config import AppConfig
        from dafeiyu_lite.runtime_hub import RuntimeHub
        from dafeiyu_lite.webui import WebUIServer

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            cfg = AppConfig(
                runtime_dir=tmp_root / "runtime",
                db_path=tmp_root / "runtime" / "test.sqlite3",
                data_dir=PACKAGE_ROOT / "data",
                stickers_dir=PACKAGE_ROOT / "data" / "stickers",
                stickers_manifest_path=PACKAGE_ROOT / "data" / "stickers_manifest.json",
            )
            hub = RuntimeHub(cfg, load_persisted=False)
            server = WebUIServer(hub)
            async with TestClient(TestServer(server.app)) as client:
                # 1) 控制台 HTML 与静态资源包含独立 RSI 侧边栏入口、面板与脚本
                r_idx = await client.get("/")
                self.assertEqual(r_idx.status, 200)
                html = await r_idx.text()
                self.assertIn('data-tab="rsi"', html)
                self.assertIn('id="tab-rsi"', html)
                self.assertIn('/assets/rsi.js?v=', html)

                r_js = await client.get("/assets/rsi.js")
                self.assertEqual(r_js.status, 200)
                self.assertIn("FishRsiLab", await r_js.text())

                # 2) 读取初始状态并保存 RSI 参数（含越界值钳位校验）
                r_st = await client.get("/api/rsi/status")
                self.assertEqual(r_st.status, 200)
                st = await r_st.json()
                self.assertTrue(st["ok"])
                self.assertIn("dafeiyu_lite/rsi/", st["protected_paths"])
                self.assertGreaterEqual(len(st["tickets"]), 1)

                r_save = await client.post(
                    "/api/rsi/settings",
                    json={
                        "enabled": False,
                        "meta_policy_id": "m0_naive",
                        "model_id": "gemini-4-neon-medium",
                        "max_rounds": 99,
                        "llm_timeout_sec": 10,
                        "save_local_branch": False,
                    },
                )
                self.assertEqual(r_save.status, 200)
                saved = (await r_save.json())["settings"]
                self.assertFalse(saved["enabled"])
                self.assertEqual(saved["meta_policy_id"], "m0_naive")
                self.assertEqual(saved["max_rounds"], 4)
                self.assertEqual(saved["llm_timeout_sec"], 30)
                self.assertFalse(saved["save_local_branch"])
                self.assertEqual(st["ledger"]["activation_limit"], 4)
                for bad in ("false", 0, None):
                    response = await client.post("/api/rsi/settings", json={"enabled": bad})
                    self.assertEqual(response.status, 400)
                for count in ("3", True, 0, 4):
                    response = await client.post("/api/rsi/proposals/generate", json={"max_proposals": count})
                    self.assertEqual(response.status, 400)
                self.assertFalse(server.rsi_service.is_running())

                # 3) 总开关关闭时禁止启动实测；静态体检与候选 Diff 路径穿越防护均正常
                r_run_blocked = await client.post("/api/rsi/run", json={"ticket_id": st["tickets"][0]["ticket_id"]})
                self.assertEqual(r_run_blocked.status, 400)

                r_scan = await client.post("/api/rsi/scan", json={})
                self.assertEqual(r_scan.status, 200)
                scan_payload = await r_scan.json()
                self.assertTrue(scan_payload["ok"])
                self.assertGreaterEqual(scan_payload["summary"]["findings_total"], 3)

                # 4) 候选 Diff 读取与路径穿越拦截
                cand_dir = server.rsi_service.out_dir / "candidates"
                cand_dir.mkdir(parents=True, exist_ok=True)
                (cand_dir / "cand_demo_1.diff").write_text("--- a/x.py\n+++ b/x.py\n", encoding="utf-8")
                (cand_dir / "cand_demo_1.json").write_text(
                    json.dumps({"candidate_id": "cand_demo_1", "ticket_id": "T1", "diff_lines": 2}),
                    encoding="utf-8",
                )
                r_bad = await client.get("/api/rsi/candidates/..%2Fsettings/diff")
                self.assertIn(r_bad.status, (400, 404))

                r_diff = await client.get("/api/rsi/candidates/cand_demo_1/diff")
                self.assertEqual(r_diff.status, 200)
                self.assertIn("+++ b/x.py", (await r_diff.json())["diff"])

                from dafeiyu_lite.rsi import PatrolLock
                with PatrolLock(server.rsi_service.out_dir / "patrol.lock"):
                    busy = await client.delete("/api/rsi/candidates/cand_demo_1")
                    self.assertEqual(busy.status, 409)
                    self.assertTrue((cand_dir / "cand_demo_1.diff").exists())
                    response = await client.post("/api/rsi/settings", json={"enabled": True})
                    self.assertEqual(response.status, 409)

                r_del = await client.delete("/api/rsi/candidates/cand_demo_1")
                self.assertEqual(r_del.status, 200)
                self.assertFalse((cand_dir / "cand_demo_1.diff").exists())

                # 5) 验证完全递归模式暂被拦截，且默认最强模型解析到 gemini-4-neon-high
                r_full = await client.post("/api/rsi/settings", json={"mode": "full"})
                self.assertEqual(r_full.status, 400)
                self.assertEqual(st["resolved_model"], "gemini-4-neon-high")
                self.assertIn("立即进行改进", html)

                # 6) 验证右侧建议与问题箱提交和忽略接口
                r_fb = await client.post(
                    "/api/rsi/feedback",
                    json={"category": "bugfix", "text": "提醒时间说两小时半后识别错了，修一下"},
                )
                self.assertEqual(r_fb.status, 200)
                fb_item = (await r_fb.json())["item"]
                self.assertEqual(fb_item["category"], "bugfix")
                self.assertIn("dafeiyu_lite/reminder_text.py", fb_item["hint_files"])

                r_ign = await client.post(f"/api/rsi/feedback/{fb_item['feedback_id']}/ignore", json={})
                self.assertEqual(r_ign.status, 200)
                self.assertEqual((await r_ign.json())["item"]["status"], "ignored")
            await server.stop()

    async def test_chat_feedback_collector_and_proposal_priority(self) -> None:
        from dafeiyu_lite.rsi import (
            RsiFeedbackStore,
            RsiProposalStore,
            detect_chat_feedback,
            generate_limited_proposals,
        )

        # 1) 验证零延迟意图识别：准确捕获 Bug/功能/改进，忽略普通闲聊
        self.assertIsNone(detect_chat_feedback("哈哈晚安"))
        self.assertIsNone(detect_chat_feedback("今天午饭吃什么呀"))
        bug_det = detect_chat_feedback("刚才提醒时间算错了，帮我修一下这个bug")
        self.assertIsNotNone(bug_det)
        self.assertEqual(bug_det[0], "bugfix")
        self.assertIn("dafeiyu_lite/reminder_text.py", bug_det[1])

        feat_det = detect_chat_feedback("能不能加一个查天气顺便提醒带伞的功能")
        self.assertIsNotNone(feat_det)
        self.assertEqual(feat_det[0], "feature")

        imp_det = detect_chat_feedback("控制台搜索响应太慢，回头优化一下")
        self.assertIsNotNone(imp_det)
        self.assertEqual(imp_det[0], "improvement")

        # 2) 验证仅收集主人发言（防群聊陌生人注入）且提案生成优先关联聊天建议
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            repo = _make_mini_repo(tmp_root / "repo")
            out_dir = tmp_root / "rsi_out"
            fb_store = RsiFeedbackStore(out_dir)
            prop_store = RsiProposalStore(out_dir)

            blocked = fb_store.capture_from_chat(
                user_text="帮我修一下提醒时间算错了的bug",
                is_owner=False,
                owner_only=True,
                repo_root=repo,
            )
            self.assertIsNone(blocked)

            captured = fb_store.capture_from_chat(
                user_text="你刚才延迟解析遇到 nan 报错了，帮我修一下这个 bug",
                assistant_reply="好的我记下啦",
                channel="qq_private",
                is_owner=True,
                owner_only=True,
                repo_root=repo,
            )
            self.assertIsNotNone(captured)
            assert captured is not None
            seen_prompt = {"text": ""}

            async def _fake_llm(prompt: str, _purpose: str) -> tuple[str, str]:
                seen_prompt["text"] = prompt
                return json.dumps({
                    "proposals": [{
                        "change_type": "bugfix",
                        "risk_level": "low",
                        "feedback_ids": [captured.feedback_id],
                        "plain_title": "修复延迟解析遇到 NaN 报错的问题",
                        "plain_what": "回应你在私聊里提的 Bug，在解析数字前增加有限值校验。",
                        "plain_why": "遇到 nan/inf 会导致异常延迟结果。",
                        "plain_impact": "以后遇到非法数字会被安全忽略。",
                        "edits": [{
                            "path": "dafeiyu_lite/sample_calc.py",
                            "search": "    if val <= 0:\n        return None",
                            "replace": "    import math\n    if not math.isfinite(val) or val <= 0:\n        return None",
                        }],
                    }]
                }, ensure_ascii=False), "gemini-4-neon-high"

            created = await generate_limited_proposals(
                repo_root=repo,
                store=prop_store,
                feedback_store=fb_store,
                llm_call=_fake_llm,
                source="manual",
            )
            self.assertIn(captured.feedback_id, seen_prompt["text"])
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].feedback_ids, [captured.feedback_id])
            self.assertEqual(len(created[0].feedback_quotes), 1)
            # 关联后原聊天建议自动标记为已生成方案
            updated_fb = fb_store.get(captured.feedback_id)
            self.assertIsNotNone(updated_fb)
            assert updated_fb is not None
            self.assertEqual(updated_fb.status, "addressed")
            self.assertEqual(updated_fb.linked_proposal_id, created[0].proposal_id)

    async def test_limited_rsi_proposal_generate_approve_deploy_and_rollback(self) -> None:
        from dafeiyu_lite.rsi import (
            RsiProposalStore,
            generate_limited_proposals,
            resolve_best_rsi_model,
            rollback_proposal,
            test_and_deploy_proposal,
        )

        # 1) 验证最强模型解析优先选择旗舰 -high（如 gemini-4-neon-high）
        best = resolve_best_rsi_model(
            catalog={
                "gemini-helium-medium": "Gemini Helium (Medium)",
                "gemini-4-neon-low": "Gemini 4 Neon (Low)",
                "gemini-4-neon-medium": "Gemini 4 Neon (Medium)",
                "gemini-4-neon-high": "Gemini 4 Neon (High)",
                "gemini-4-neon-xhigh": "Gemini 4 Neon (XHigh)",
                "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
            }
        )
        self.assertEqual(best, "gemini-4-neon-high")

        # 2) 验证有限自我改进：过滤违规提案 -> 保留人话合法提案 -> 同意沙箱测试上线 -> 一键回滚
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            repo = _make_mini_repo(tmp_root / "repo")
            out_dir = tmp_root / "rsi_out"
            store = RsiProposalStore(out_dir)
            ledger = RsiLedger(out_dir / "ledger.sqlite3")
            orig_src = (repo / "dafeiyu_lite" / "sample_calc.py").read_text(encoding="utf-8")

            async def _fake_llm(_prompt: str, _purpose: str) -> tuple[str, str]:
                resp = {
                    "proposals": [
                        {
                            "change_type": "bugfix",
                            "risk_level": "low",
                            "plain_title": "修复延迟解析遇到 NaN 时未拦截的问题",
                            "plain_what": "在解析数字延迟时补上有限数值校验，遇到 nan 或 inf 直接安全返回空。",
                            "plain_why": "之前如果外部传入非标准数字，可能导致延迟计算异常。",
                            "plain_impact": "上线后异常输入会被平稳忽略，不再触发误判。",
                            "edits": [{
                                "path": "dafeiyu_lite/sample_calc.py",
                                "search": "    if val <= 0:\n        return None",
                                "replace": "    import math\n    if not math.isfinite(val) or val <= 0:\n        return None",
                            }],
                        },
                        {
                            "change_type": "feature",
                            "risk_level": "medium",
                            "plain_title": "试图改受保护路径的违规提案（应被自动过滤）",
                            "plain_what": "越界修改鉴权文件",
                            "plain_why": "测试防自改护栏",
                            "plain_impact": "不应出现",
                            "edits": [{
                                "path": "dafeiyu_lite/web_auth.py",
                                "search": "x",
                                "replace": "y",
                            }],
                        },
                    ]
                }
                return json.dumps(resp, ensure_ascii=False), "gemini-4-neon-high"

            created = await generate_limited_proposals(
                repo_root=repo,
                store=store,
                llm_call=_fake_llm,
                source="daily_24h",
            )
            self.assertEqual(len(created), 1)
            prop = created[0]
            self.assertEqual(prop.change_type, "bugfix")
            self.assertEqual(prop.status, "pending_review")
            self.assertEqual(prop.model_id, "gemini-4-neon-high")
            # 未同意前严禁修改源码
            self.assertEqual((repo / "dafeiyu_lite" / "sample_calc.py").read_text(encoding="utf-8"), orig_src)

            # 用户同意 -> 沙箱测试 -> 自动备份上线
            (repo / "tests").mkdir()
            (repo / "tests" / "test_sample_calc.py").write_text(
                "import unittest\nfrom dafeiyu_lite.sample_calc import clamp_delay\n"
                "class Clamp(unittest.TestCase):\n"
                "    def test_nonfinite(self): self.assertIsNone(clamp_delay('nan'))\n",
                encoding="utf-8",
            )
            deployed, restarting = test_and_deploy_proposal(
                repo_root=repo,
                store=store,
                ledger=ledger,
                proposal_id=prop.proposal_id,
                allow_restart=False,
            )
            self.assertFalse(restarting)
            self.assertEqual(deployed.status, "deployed")
            self.assertEqual(ledger.count_activations_last_24h(), 1)
            self.assertTrue(any(c["name"] == "回归测试" and c["ok"] for c in deployed.test_checks))
            self.assertIn("math.isfinite", (repo / "dafeiyu_lite" / "sample_calc.py").read_text(encoding="utf-8"))

            # 一键撤回并回滚 -> 完整还原原源码
            rolled, _ = rollback_proposal(
                repo_root=repo,
                store=store,
                ledger=ledger,
                proposal_id=prop.proposal_id,
                allow_restart=False,
            )
            self.assertEqual(rolled.status, "rolled_back")
            self.assertEqual((repo / "dafeiyu_lite" / "sample_calc.py").read_text(encoding="utf-8"), orig_src)


if __name__ == "__main__":
    unittest.main()
