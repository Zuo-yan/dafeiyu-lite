"""合成对话，不接入真实模型或 QQ。"""
import unittest
from dataclasses import replace

from dafeiyu_lite.persona import build_delta_turn_prompt, build_turn_prompt
from dafeiyu_lite.storage import EpisodeRecord


def episode(eid, text):
    return EpisodeRecord(eid, "private:sample", 1, 1, 1700000000, 1700000300, 1, text)


def render(*episodes, delta=False, expanded=False, known=None):
    args = dict(schema={}, scope_type="private", sender_label="主人", is_owner=True,
                current_text="说说之前的故事", expand_episodes=expanded)
    if delta:
        return build_delta_turn_prompt(**args, new_episodes=episodes, known_episodes=known)
    return build_turn_prompt(**args, persona_text="合成测试人设", scope_name="测试",
                             recent_turns=[], recalled_memories=[], recalled_episodes=episodes,
                             quoted_ref=None, quoted_raw_text="", image_status="none",
                             available_stickers=(), allow_memory_write=True)


class Coverage(unittest.TestCase):
    def test_full_and_delta_share_budget_including_timestamp(self):
        for delta in (True, False):
            for expanded in (True, False):
                bundle = render(episode(-1, "甲"*350), episode(2, "乙"*350), episode(3, "丙"),
                                delta=delta, expanded=expanded)
                self.assertEqual(set(bundle.episode_marks), {-1, 2})
                self.assertNotIn("丙", bundle.prompt_text)
                start = bundle.prompt_text.index("[2023-") - (0 if expanded else 2)
                stop = bundle.prompt_text.rindex("…") + 1
                self.assertLessEqual(stop - start, 700 if expanded else 190)
                for c in "甲乙":
                    self.assertIn(c*60, bundle.prompt_text)
        self.assertFalse(render(episode(4, "  ")).episode_marks)

    def test_same_id_can_expand_or_change_excerpt(self):
        ep = episode(-1, "奶盖" + "很"*100 + "喜欢看雪")
        short = render(ep)
        self.assertNotIn("喜欢看雪", short.prompt_text)
        self.assertFalse(render(ep, delta=True, known=short.episode_marks).episode_marks)
        long = render(ep, delta=True, expanded=True, known=short.episode_marks)
        self.assertIn("喜欢看雪", long.prompt_text)
        self.assertFalse(render(ep, delta=True, known=long.episode_marks).episode_marks)
        full = render(ep, expanded=True)
        self.assertFalse(render(ep, delta=True, expanded=True, known=full.episode_marks).episode_marks)
        changed = replace(ep, content="另一处命中在讲运动")
        self.assertIn("讲运动", render(changed, delta=True, known=long.episode_marks).prompt_text)


class Usage(unittest.IsolatedAsyncioTestCase):
    async def test_counts_only_per_request_usage_and_retries(self):
        from dafeiyu_lite.inference_metrics import capture_calls, measure_call, summarize_calls, token_counts
        trace = {}
        async with capture_calls(trace):
            with measure_call("draft", mode="full", chars=900) as draft:
                draft.update(token_counts({"inputTokens": 200, "outputTokens": 31, "cachedReadTokens": 70}))
            with measure_call("followup", mode="delta", chars=12) as followup:
                followup.update(token_counts({"last": {"inputTokens": 8, "outputTokens": 3},
                                              "total": {"inputTokens": 208}}, codex=True))
            with measure_call("rewrite", mode="delta", chars=20) as rewrite:
                rewrite.update(token_counts({"input_tokens": 9, "output_tokens": 5}))
            totals = summarize_calls(trace["calls"])["main"]
            self.assertEqual((totals["input"], totals["output"], totals["chars"]), (217, 39, 932))
            self.assertIsNone(totals["cached"])
            with self.assertRaises(TimeoutError), measure_call("rewrite", mode="full", chars=1200):
                raise TimeoutError()
            self.assertFalse(trace["calls"][-1]["ok"])
            self.assertIsNone(summarize_calls(trace["calls"])["main"]["input"])
        self.assertIsNone(token_counts({"totalTokens": 900})["input"])
        self.assertIsNone(token_counts({"inputTokens": True})["input"])


class ThreadReplay(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from dafeiyu_lite.config import AppConfig
        from dafeiyu_lite.guardrails import QuotaSnapshot
        from dafeiyu_lite.runtime_hub import RuntimeHub
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = AppConfig(
            backend="codex_app_server", runtime_dir=root, db_path=root / "chat.db",
            settings_path=root / "settings.json", stickers_manifest_path=root / "empty.json",
            stickers_dir=root / "stickers", decision_enabled=False, embedding_enabled=False,
            web_search_enabled=False, post_review_mode="off",
        )
        self.hub = RuntimeHub(cfg, load_persisted=False)
        self.hub.schedule_vector_sync = lambda **kw: False
        self.backend = self.hub.backend
        self.backend._proc = SimpleNamespace(returncode=None)
        self.backend.check_quota = AsyncMock(return_value=(True, QuotaSnapshot(90, 90, 0)))
        self.backend._rpc_simple = AsyncMock(side_effect=[{"threadId": str(i)} for i in range(12)])
        self.answer = ('{"reply":["在听"],"memory_op":{"action":"none"}}', {"last": {"totalTokens": 42}})
        self.backend._run_turn = AsyncMock(return_value=self.answer)

    async def asyncTearDown(self):
        self.backend._proc = None
        await self.hub.close()

    async def chat(self, **args):
        return await self.hub.chat_turn(
            channel="qq_private", scope_key="private:sample", scope_type="private", scope_name="样例",
            sender_id="sample", sender_label="主人", is_owner=True, text="在吗", **args)

    async def test_opt_in_lazy_render_and_retry(self):
        from unittest.mock import patch
        for _ in range(2):
            self.assertEqual((await self.chat())["window"]["mode"], "full")
        self.hub.update_guardrails({"codex_incremental_enabled": True})
        self.assertEqual((await self.chat())["window"]["mode"], "full")
        with patch("dafeiyu_lite.runtime_hub.build_turn_prompt", wraps=build_turn_prompt) as render_full:
            self.assertEqual((await self.chat())["window"]["mode"], "delta")
            render_full.assert_not_called()
            self.backend._run_turn.side_effect = [RuntimeError("模拟丢失线程"), self.answer]
            result = await self.chat()
            render_full.assert_called_once()
            self.assertEqual(result["window"]["mode"], "full")
            calls = self.hub.metrics[-1].trace["calls"]
            self.assertEqual([(c["mode"], c["ok"]) for c in calls], [("delta", False), ("full", True)])
            self.assertTrue(calls[-1]["fallback"])
            self.assertEqual(calls[-1]["chars"], result["window"]["prompt_chars"])
        self.backend._run_turn.side_effect = None
        self.assertEqual((await self.chat(allow_memory=False))["window"]["mode"], "full")

    async def test_image_turn_preserves_window_but_cannot_write(self):
        from pathlib import Path
        self.hub.config.codex_incremental_enabled = True
        self.backend._run_turn.return_value = (
            '{"reply":["在听"],"memory_op":{"action":"add","content":"图片不写入记忆"}}', {}
        )
        result = await self.chat(images=(Path("fixture.png"),), image_status="available:1")
        self.assertFalse(result["memory_saved"])
        self.assertIn("本轮禁止写入", self.backend._run_turn.await_args.args[1][0]["text"])
        self.backend._run_turn.return_value = self.answer
        self.assertEqual((await self.chat())["window"]["mode"], "delta")
        self.assertEqual(self.backend._rpc_simple.await_count, 1)

    async def test_continuation_images_only_on_fallback(self):
        from pathlib import Path
        from dafeiyu_lite.backends.base import ReplyRequest
        source = (Path("synthetic.png"),)
        req = ReplyRequest(scope_key="sample", stage="followup", images=source, prompt_text="续答", schema={},
                           full_prompt_factory=lambda: "原问题和结果")
        self.assertEqual(req.resolve(False), ("续答", (), "delta"))
        self.assertEqual(req.resolve(True), ("原问题和结果", source, "full"))
