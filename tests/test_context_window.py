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
