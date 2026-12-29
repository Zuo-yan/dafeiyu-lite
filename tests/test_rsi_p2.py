"""Step 5 (P2) 单元测试：控制台/RSI 状态查询减负、缓存失效、真实状态复核与失效提案 UX。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from dafeiyu_lite.config import AppConfig  # noqa: E402
from dafeiyu_lite.rsi import (  # noqa: E402
    LimitedProposal,
    RsiLedger,
    RsiWebService,
    clear_git_meta_cache,
    evaluate_proposal_applicability,
    generate_limited_proposals,
)
from dafeiyu_lite.rsi.patcher import compute_patch_sha256, render_unified_diff  # noqa: E402
from dafeiyu_lite.rsi.revisions import fingerprints, read_sources  # noqa: E402
from dafeiyu_lite.runtime_hub import RuntimeHub  # noqa: E402
from dafeiyu_lite.webui import WebUIServer  # noqa: E402


class _SqliteCounter:
    """无侵入统计 sqlite3.connect 次数、DDL 检查次数与 SELECT 次数。"""

    def __init__(self) -> None:
        self.conns = 0
        self.ddls = 0
        self.selects = 0

    def wrap_connect(self, orig_connect):
        counter = self

        class _CountingConnection(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                counter._record_sql(sql)
                return super().execute(sql, *args, **kwargs)

            def executescript(self, sql_script):
                counter._record_sql(sql_script)
                return super().executescript(sql_script)

        def _factory(*args, **kwargs):
            counter.conns += 1
            kwargs.setdefault("factory", _CountingConnection)
            return orig_connect(*args, **kwargs)

        return _factory

    def _record_sql(self, sql: str) -> None:
        text = str(sql or "")
        upper = text.upper()
        # executescript 可能含多条 DDL 语句
        for raw_stmt in upper.split(";"):
            stmt = raw_stmt.strip()
            if not stmt:
                continue
            if stmt.startswith("CREATE TABLE") or stmt.startswith("CREATE INDEX"):
                self.ddls += 1
            elif stmt.startswith("SELECT"):
                self.selects += 1


class StatusAndRsiQueryOptimizationTests(unittest.IsolatedAsyncioTestCase):
    def _make_hub(self, tmp: Path) -> RuntimeHub:
        cfg = AppConfig(
            runtime_dir=tmp / "runtime",
            db_path=tmp / "runtime" / "dafeiyu.sqlite3",
            settings_path=tmp / "runtime" / "settings.json",
            data_dir=PACKAGE_ROOT / "data",
            persona_path=tmp / "persona_v2.md",
            stickers_dir=tmp / "stickers",
            stickers_manifest_path=tmp / "empty_manifest.json",
            agy_sandbox_dir=tmp / "agy",
            codex_sandbox_dir=tmp / "codex",
            codex_bin=None,
            agy_bin=None,
            embedding_enabled=False,
            decision_enabled=False,
        )
        (tmp / "persona_v2.md").write_text("# 大肥鱼\n测试人设\n", encoding="utf-8")
        (tmp / "empty_manifest.json").write_text('{"stickers":[]}\n', encoding="utf-8")
        return RuntimeHub(cfg, load_persisted=False)

    def test_normal_status_query_reduces_sqlite_churn_and_invalidates_on_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            hub = self._make_hub(tmp)
            hub.store.add_memory("group:test", "主人喜欢猫猫", source="learned")
            hub.store.upsert_sticker(
                alias="摸鱼",
                file_name="moyu.png",
                fmt="png",
                tags="摸鱼",
                scene="日常",
                description="摸鱼图",
                enabled=True,
            )
            hub.store.upsert_special_day(
                name="测试节日",
                calendar="solar",
                month=12,
                day=29,
                enabled=True,
            )

            # 1) 冷查询：相对基线 (4 conns, 10 SELECTs) 严格大幅下降 (1 conn, 3 SELECTs)
            orig_connect = sqlite3.connect
            cold = _SqliteCounter()
            with patch("sqlite3.connect", side_effect=cold.wrap_connect(orig_connect)):
                snap1 = hub.get_status_snapshot()
            self.assertEqual(cold.conns, 1, f"冷查询应仅开 1 条 SQLite 连接，实际 {cold.conns}")
            self.assertLessEqual(cold.selects, 3, f"冷查询 SELECT 应 <= 3，实际 {cold.selects}")
            self.assertLess(cold.conns, 4)
            self.assertLess(cold.selects, 10)
            self.assertEqual(snap1["stickers_total"], 1)
            self.assertEqual(snap1["stickers_enabled"], 1)
            self.assertEqual(snap1["vectors"]["memories_total"], 1)
            self.assertEqual(snap1["vectors"]["stickers_total"], 1)
            self.assertTrue(any(sc["scope_key"] == "group:test" and sc["memories"] == 1 for sc in snap1["scopes"]))

            # 2) 短时缓存热命中：0 SQLite 连接、0 SELECT
            warm = _SqliteCounter()
            with patch("sqlite3.connect", side_effect=warm.wrap_connect(orig_connect)):
                snap2 = hub.get_status_snapshot()
            self.assertEqual(warm.conns, 0)
            self.assertEqual(warm.selects, 0)
            self.assertEqual(snap2["stickers_total"], 1)

            # 3) 数据变更后显式失效立即读取最新真实值
            hub.store.upsert_sticker(
                alias="开心",
                file_name="happy.png",
                fmt="png",
                tags="开心",
                scene="日常",
                description="开心图",
                enabled=False,
            )
            hub.invalidate_status_cache()
            after_mut = _SqliteCounter()
            with patch("sqlite3.connect", side_effect=after_mut.wrap_connect(orig_connect)):
                snap3 = hub.get_status_snapshot()
            self.assertEqual(after_mut.conns, 1)
            self.assertEqual(snap3["stickers_total"], 2)
            self.assertEqual(snap3["stickers_enabled"], 1)

    def test_rsi_status_query_reduces_sqlite_ddl_select_and_git_subprocesses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            pkg = repo / "dafeiyu_lite"
            pkg.mkdir(parents=True)
            (pkg / "__init__.py").write_text('__version__ = "0.53.3"\n', encoding="utf-8")
            (pkg / "sample.py").write_text("def x():\n    return 1\n", encoding="utf-8")

            # 初始化真实 git 仓库以验证纯 Python .git/HEAD 解析（0 Git 子进程）
            for cmd in (
                ["git", "init", "-b", "main"],
                ["git", "add", "."],
                ["git", "-c", "user.name=t", "-c", "user.email=t@local", "commit", "-m", "init"],
            ):
                subprocess.run(cmd, cwd=str(repo), capture_output=True, check=True)

            out_dir = tmp / "rsi_lab"
            RsiLedger.clear_schema_cache()
            clear_git_meta_cache()

            # 预先建立账本并写入一条实验记录（对应生产已存在 ledger.sqlite3 的常规轮询场景）
            ledger = RsiLedger(out_dir / "ledger.sqlite3")
            exp_id = ledger.start_experiment(
                ticket_id="T1",
                category="bugfix",
                title="demo",
                base_sha="abc",
                model_id="m",
                meta_policy_id="m1_structured_surgical",
            )
            ledger.finish_experiment(experiment_id=exp_id, status="accepted", rounds_used=1)

            svc = RsiWebService(SimpleNamespace(), repo_root=repo, out_dir=out_dir)

            orig_connect = sqlite3.connect
            orig_subproc = subprocess.run
            git_calls = {"n": 0}

            def _track_run(args, *a, **kw):
                if isinstance(args, (list, tuple)) and args and str(args[0]).lower() == "git":
                    git_calls["n"] += 1
                return orig_subproc(args, *a, **kw)

            # 1) 冷查询：基线为 5 conns, 8 DDL, 6 SELECTs, 2 Git subprocesses
            cold = _SqliteCounter()
            with (
                patch("sqlite3.connect", side_effect=cold.wrap_connect(orig_connect)),
                patch("subprocess.run", side_effect=_track_run),
            ):
                st1 = svc.get_status()

            self.assertEqual(cold.conns, 1, f"RSI 冷查询应仅开 1 条连接，实际 {cold.conns}")
            self.assertEqual(cold.ddls, 0, f"已初始化账本不应再执行 DDL 检查，实际 {cold.ddls}")
            self.assertLessEqual(cold.selects, 2, f"RSI 冷查询 SELECT 应 <= 2，实际 {cold.selects}")
            self.assertEqual(git_calls["n"], 0, f"普通 git 仓库应零子进程解析 HEAD，实际 {git_calls['n']}")
            self.assertEqual(st1["git_branch"], "main")
            self.assertEqual(len(st1["git_head"]), 12)
            self.assertEqual(st1["ledger"]["experiments_count"], 1)
            self.assertEqual(st1["ledger"]["m1_stats"]["experiments_accepted"], 1)

            # 2) 热缓存命中：0 conns, 0 DDL, 0 SELECTs, 0 Git
            warm = _SqliteCounter()
            git_calls["n"] = 0
            with (
                patch("sqlite3.connect", side_effect=warm.wrap_connect(orig_connect)),
                patch("subprocess.run", side_effect=_track_run),
            ):
                st2 = svc.get_status()
            self.assertEqual(warm.conns, 0)
            self.assertEqual(warm.ddls, 0)
            self.assertEqual(warm.selects, 0)
            self.assertEqual(git_calls["n"], 0)
            self.assertEqual(st2["git_head"], st1["git_head"])

            # 3) 变更设置后立即失效缓存
            svc.save_settings({"enabled": False})
            st3 = svc.get_status()
            self.assertFalse(st3["settings"]["enabled"])

    async def test_approve_activate_rollback_always_reverify_ground_truth(self) -> None:
        """缓存命中期间若磁盘源码或账本发生变化，审批与回滚必须忽略缓存并重新核实真实状态。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            pkg = repo / "dafeiyu_lite"
            pkg.mkdir(parents=True)
            (pkg / "__init__.py").touch()
            target = pkg / "calc.py"
            target.write_text("def value():\n    return 0\n", encoding="utf-8")
            tests_dir = repo / "tests"
            tests_dir.mkdir()
            (tests_dir / "test_calc.py").write_text(
                "import unittest\nfrom dafeiyu_lite.calc import value\n"
                "class T(unittest.TestCase):\n    def test_v(self): self.assertIn(value(), (0, 1))\n",
                encoding="utf-8",
            )
            out_dir = tmp / "rsi_lab"
            svc = RsiWebService(SimpleNamespace(), repo_root=repo, out_dir=out_dir)

            async def fake_model(prompt, purpose):
                return json.dumps({
                    "proposals": [{
                        "change_type": "bugfix",
                        "plain_title": "返回值改 1",
                        "edits": [{"path": "dafeiyu_lite/calc.py", "search": "return 0", "replace": "return 1"}],
                    }]
                }), "sim"

            props = await generate_limited_proposals(repo_root=repo, store=svc.proposal_store, llm_call=fake_model)
            pid = props[0].proposal_id

            # 预热状态缓存（此时缓存中该提案为 applicable）
            cached_st = svc.get_status()
            self.assertFalse(cached_st["proposals"][0]["stale"])
            self.assertTrue(cached_st["proposals"][0]["hash_verified"])
            # 默认状态查询不内联大段 diff_text（按需加载）
            self.assertNotIn("diff_text", cached_st["proposals"][0])
            self.assertTrue(cached_st["proposals"][0]["has_diff"])
            diff_res = svc.get_proposal_diff(pid)
            self.assertIn("+    return 1", diff_res["diff_text"])

            # 在缓存 TTL 内篡改磁盘账本为损坏文件：审批必须绕过缓存并拒绝
            svc.db_path.parent.mkdir(parents=True, exist_ok=True)
            svc.db_path.write_bytes(b"corrupted-ledger")
            with self.assertRaisesRegex(ValueError, "账本"):
                await svc.approve_and_deploy_proposal(pid, allow_restart=False)
            self.assertIn("return 0", target.read_text(encoding="utf-8"))

            # 恢复健康账本，再在缓存 TTL 内直接修改目标源码：审批必须绕过缓存检测源码漂移并拒绝覆盖
            svc.db_path.unlink()
            RsiLedger.clear_schema_cache(svc.db_path)
            RsiLedger(svc.db_path)
            svc.get_status()  # 重新预热
            target.write_text("# manual edit\ndef value():\n    return 0\n", encoding="utf-8")
            res = await svc.approve_and_deploy_proposal(pid, allow_restart=False)
            self.assertFalse(res["ok"])
            self.assertIn("已变化", res["error"])
            self.assertIn("# manual edit", target.read_text(encoding="utf-8"))

            # 重新生成新提案并批准上线，然后在缓存 TTL 内手动改源码再尝试回滚：回滚也必须重检真实磁盘并拒绝覆盖
            target.write_text("def value():\n    return 0\n", encoding="utf-8")
            props2 = await generate_limited_proposals(repo_root=repo, store=svc.proposal_store, llm_call=fake_model)
            # 同一 patch hash 去重：换一个替换值生成新提案
            async def fake_model2(prompt, purpose):
                return json.dumps({
                    "proposals": [{
                        "change_type": "bugfix",
                        "plain_title": "返回值改 2",
                        "edits": [{"path": "dafeiyu_lite/calc.py", "search": "return 0", "replace": "return 1  # v2"}],
                    }]
                }), "sim"

            props2 = await generate_limited_proposals(repo_root=repo, store=svc.proposal_store, llm_call=fake_model2)
            pid2 = props2[0].proposal_id
            ok_res = await svc.approve_and_deploy_proposal(pid2, allow_restart=False)
            self.assertTrue(ok_res["ok"])
            svc.get_status()  # 预热已上线缓存
            target.write_text("def value():\n    return 999  # later manual edit\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "后续修改"):
                await svc.rollback_deployed_proposal(pid2, allow_restart=False)
            self.assertIn("999", target.read_text(encoding="utf-8"))


class StaleProposalUxAndSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_codex_patch_reason_regenerate_preserves_history_and_missing_hash_not_verified(self) -> None:
        """覆盖 codex_app_server.py 失效旧补丁、缺历史哈希不误标已验证、重新生成保留旧记录且绝不自动审批。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo = tmp / "repo"
            rel = "dafeiyu_lite/backends/codex_app_server.py"
            target = repo / rel
            target.parent.mkdir(parents=True)
            (repo / "dafeiyu_lite" / "__init__.py").touch()
            (repo / "dafeiyu_lite" / "backends" / "__init__.py").touch()
            target.write_text("def parse_quota(raw):\n    return float(raw)  # refactored_v2\n", encoding="utf-8")

            out_dir = tmp / "rsi_lab"

            async def fake_regen_llm(**kw):
                self.assertIn("旧补丁已过时", kw["prompt_text"])
                return json.dumps({
                    "proposals": [{
                        "change_type": "bugfix",
                        "plain_title": "重新生成：修复配额浮点解析",
                        "plain_what": "基于新版 codex_app_server.py 增加有限数检查。",
                        "plain_why": "避免 NaN/Inf 污染配额。",
                        "plain_impact": "异常数值安全返回 None。",
                        "edits": [{
                            "path": rel,
                            "search": "def parse_quota(raw):\n    return float(raw)  # refactored_v2",
                            "replace": "import math\ndef parse_quota(raw):\n    v = float(raw)\n    return v if math.isfinite(v) else None",
                        }],
                    }]
                }, ensure_ascii=False), "sim-neon", 0.01, {}

            svc = RsiWebService(
                SimpleNamespace(backend=SimpleNamespace(complete_text=fake_regen_llm)),
                repo_root=repo,
                out_dir=out_dir,
            )

            # 1) 构造 1 条触碰 backends/codex_app_server.py 且不再适用的旧补丁（类似巡检中的失效提案）
            old_before = {rel: "def parse_quota(raw):\n    return float(raw)  # old_v1\n"}
            old_after = {rel: "def parse_quota(raw):\n    return max(0.0, float(raw))  # old_v1\n"}
            old_diff = render_unified_diff(old_before, old_after)
            stale_prop = LimitedProposal(
                proposal_id="prop_stale_codex",
                change_type="bugfix",
                plain_title="旧版 codex 配额边界修复",
                plain_what="旧补丁",
                plain_why="旧代码",
                plain_impact="旧影响",
                risk_level="low",
                target_files=[rel],
                edits=[{"path": rel, "search": "return float(raw)  # old_v1", "replace": "return max(0.0, float(raw))  # old_v1"}],
                diff_text=old_diff,
                diff_lines=2,
                patch_sha256=compute_patch_sha256(old_diff),
                model_id="legacy-model",
                base_hashes={},  # 同时模拟缺少历史哈希
                status="pending_review",
                created_at=1000.0,
                updated_at=1000.0,
            )
            svc.proposal_store.upsert(stale_prop)

            # 2) 构造 1 条缺少历史哈希但仍可在内存重建的旧提案：绝不能误标为已验证！
            rel2 = "dafeiyu_lite/ok_mod.py"
            (repo / rel2).write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
            leg_diff = render_unified_diff({rel2: "def greet():\n    return 'hi'\n"}, {rel2: "def greet():\n    return 'hello'\n"})
            legacy_no_hash = LimitedProposal(
                proposal_id="prop_legacy_no_hash",
                change_type="improvement",
                plain_title="无基线哈希的历史提案",
                plain_what="历史提案",
                plain_why="测试未验证标记",
                plain_impact="无",
                risk_level="low",
                target_files=[rel2],
                edits=[{"path": rel2, "search": "return 'hi'", "replace": "return 'hello'"}],
                diff_text=leg_diff,
                diff_lines=2,
                patch_sha256=compute_patch_sha256(leg_diff),
                model_id="legacy-model",
                base_hashes={},
                status="pending_review",
                created_at=900.0,
                updated_at=900.0,
            )
            svc.proposal_store.upsert(legacy_no_hash)

            # 校验 applicability 状态
            st = svc.get_status(use_cache=False)
            by_id = {p["proposal_id"]: p for p in st["proposals"]}

            p_stale = by_id["prop_stale_codex"]
            self.assertTrue(p_stale["stale"])
            self.assertEqual(p_stale["applicability_state"], "stale")
            self.assertEqual(p_stale["stale_code"], "patch_not_applicable")
            self.assertIn("codex_app_server.py", p_stale["stale_reason"])
            self.assertFalse(p_stale["hash_verified"])
            self.assertEqual(p_stale["base_hash_status"], "missing")
            self.assertTrue(p_stale["can_regenerate"])

            p_legacy = by_id["prop_legacy_no_hash"]
            self.assertFalse(p_legacy["stale"])
            self.assertEqual(p_legacy["applicability_state"], "unverified_legacy")
            self.assertEqual(p_legacy["base_hash_status"], "missing")
            self.assertFalse(p_legacy["hash_verified"], "缺少历史哈希的记录绝不可误标为已验证")
            self.assertTrue(p_legacy["can_regenerate"])

            self.assertEqual(st["limited_cycle"]["stale_count"], 1)
            self.assertEqual(st["limited_cycle"]["unverified_legacy_count"], 1)

            # 3) 触发重新生成：保留旧记录、不自动审批、生成的新提案带有最新基线哈希且处于 pending_review
            res = svc.start_regenerate_proposal("prop_stale_codex")
            self.assertTrue(res["started"])
            await svc._active_task
            self.assertEqual(svc._last_error, "")

            all_props = svc.proposal_store.list_proposals()
            self.assertEqual(len(all_props), 3, "重新生成必须保留旧提案记录，不得自动删除")
            old_still = svc.proposal_store.get("prop_stale_codex")
            self.assertIsNotNone(old_still)
            self.assertEqual(old_still.status, "pending_review")

            new_props = [p for p in all_props if p.regenerated_from == "prop_stale_codex"]
            self.assertEqual(len(new_props), 1)
            new_p = new_props[0]
            self.assertEqual(new_p.status, "pending_review", "重新生成的新提案绝不可自动审批上线")
            self.assertTrue(bool(new_p.base_hashes))
            self.assertEqual(new_p.base_hashes, fingerprints(read_sources(repo, [rel])))
            new_eval = evaluate_proposal_applicability(repo, new_p)
            self.assertFalse(new_eval["stale"])
            self.assertTrue(new_eval["hash_verified"])
            self.assertEqual(new_eval["applicability_state"], "applicable")
            # 确认磁盘源码未被自动修改
            self.assertIn("refactored_v2", target.read_text(encoding="utf-8"))

            # 4) 验证模拟候选绝不被计作生产修复
            cand_dir = out_dir / "candidates"
            cand_dir.mkdir(parents=True, exist_ok=True)
            (cand_dir / "sim_c1.json").write_text(
                json.dumps({"candidate_id": "sim_c1", "ticket_id": "H1_SIM", "diff_lines": 5}),
                encoding="utf-8",
            )
            (cand_dir / "prod_c1.json").write_text(
                json.dumps({"candidate_id": "prod_c1", "ticket_id": "REAL_T1", "diff_lines": 3}),
                encoding="utf-8",
            )
            with patch.object(
                svc,
                "_load_tickets_cached",
                return_value=([], {"H1_SIM": {"a.py": "x"}}),
            ):
                st_sim = svc.get_status(use_cache=False)
            self.assertEqual(st_sim["ledger"]["simulation_candidates_count"], 1)
            self.assertEqual(st_sim["ledger"]["production_candidates_count"], 1)

    async def test_webui_proposal_diff_and_regenerate_routes_and_csp_hygiene(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            cfg = AppConfig(
                runtime_dir=tmp / "runtime",
                db_path=tmp / "runtime" / "test.sqlite3",
                data_dir=PACKAGE_ROOT / "data",
                stickers_dir=PACKAGE_ROOT / "data" / "stickers",
                stickers_manifest_path=PACKAGE_ROOT / "data" / "stickers_manifest.json",
            )
            hub = RuntimeHub(cfg, load_persisted=False)
            server = WebUIServer(hub)
            # 写入一条提案测试懒加载 Diff 接口与路径校验
            prop = LimitedProposal(
                proposal_id="prop_lazy_diff",
                change_type="improvement",
                plain_title="测试懒加载",
                plain_what="测试",
                plain_why="测试",
                plain_impact="测试",
                risk_level="low",
                target_files=["dafeiyu_lite/reminder_text.py"],
                edits=[],
                diff_text="--- a/x\n+++ b/x\n+demo\n",
                diff_lines=1,
                patch_sha256=compute_patch_sha256("--- a/x\n+++ b/x\n+demo\n"),
                model_id="sim",
                status="pending_review",
                created_at=100.0,
                updated_at=100.0,
            )
            server.rsi_service.proposal_store.upsert(prop)

            async with TestClient(TestServer(server.app)) as client:
                r_st = await client.get("/api/rsi/status")
                self.assertEqual(r_st.status, 200)
                st = await r_st.json()
                p_item = next(p for p in st["proposals"] if p["proposal_id"] == "prop_lazy_diff")
                self.assertNotIn("diff_text", p_item)
                self.assertTrue(p_item["has_diff"])

                r_diff = await client.get("/api/rsi/proposals/prop_lazy_diff/diff")
                self.assertEqual(r_diff.status, 200)
                diff_body = await r_diff.json()
                self.assertIn("+demo", diff_body["diff_text"])

                r_bad = await client.get("/api/rsi/proposals/..%2Fbad/diff")
                self.assertIn(r_bad.status, (400, 404))

                # 校验控制台 HTML 包含安全默认（关闭）的静默模型预读控件，且满足 CSP/CSS 红线
                r_idx = await client.get("/")
                html = await r_idx.text()
                self.assertIn('id="gr-window-local-prep"', html)
                self.assertIn('id="gr-window-silent-prewarm"', html)
                self.assertIn('id="window-prewarm-status-box"', html)
                self.assertNotIn("onclick=", html.lower())

            await server.stop()

        # 静态检查修改的前端资产无 CSP 违禁项与 transition: all
        assets = PACKAGE_ROOT / "dafeiyu_lite" / "web_assets"
        for name in ("index.html", "app.js", "rsi.js", "styles.css"):
            content = (assets / name).read_text(encoding="utf-8")
            self.assertNotIn("createObjectURL", content, name)
            self.assertNotIn("transition: all", content, name)
            self.assertNotIn("onclick=", content.lower(), name)


if __name__ == "__main__":
    unittest.main()
