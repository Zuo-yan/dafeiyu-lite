"""反馈队列在入库、读取旧记录和组装提示时的隐私边界。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from dafeiyu_lite.rsi.feedback import ChatFeedbackItem, RsiFeedbackStore, feedback_batch
from dafeiyu_lite.rsi.proposals import build_limited_proposal_prompt


class FeedbackPrivacyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = RsiFeedbackStore(self.root)

    def test_sensitive_opt_out_and_legacy_contents(self):
        for text in ("不要记录提醒功能报错", "提醒时间错了，别 留存", "控制台报错，勿收集",
                     "提醒报错" + "哦" * 420 + "别记录", "提醒功能报错，密码不对", "提醒报错，ＤＯ ＮＯＴ ＳＡＶＥ"):
            self.assertIsNone(self.store.capture_from_chat(user_text=text, is_owner=True))
            self.assertIsNone(self.store.add_item(user_text=text, category="bugfix", channel="manual_note"))
        self.assertFalse(self.store.path.exists())
        old = [{"feedback_id": "a", "user_text": "别记住，提醒时间错了", "channel": "qq_group"},
               {"feedback_id": "b", "user_text": "试聊里的提醒时间错了", "channel": "webui_sandbox"},
               {"feedback_id": "c", "user_text": "希望支持旅行提醒", "channel": "qq_private",
                "sender_label": "sensitive_label", "scope_key": "private:fixture", "context_reply": "sensitive_reply"}]
        self.store.path.write_text(json.dumps({"items": old}), encoding="utf-8")
        items = self.store.list_items(status="pending")
        self.assertEqual([x.feedback_id for x in items], ["c"])
        self.assertNotIn("scope_key", items[0].to_dict())
        prompt = self.prompt(items)
        self.assertIn("希望支持旅行提醒", prompt)
        self.assertNotIn("sensitive", prompt)
        self.assertNotIn("fixture", prompt)

    def prompt(self, items):
        return build_limited_proposal_prompt(repo_root=self.root, target_files=(), findings_by_file={},
                                             pending_feedback=items)

    def test_scope_dedup_and_prompt_partition(self):
        a, b, c = [self.store.capture_from_chat(
            user_text="希望增加每周提醒功能", channel=channel, is_owner=True, scope_key=key,
            sender_label="sensitive_label", assistant_reply="sensitive_reply")
            for channel, key in (("qq_private", "private:one"), ("qq_group", "group:one"), ("qq_group", "group:two"))]
        self.assertIsNone(self.store.capture_from_chat(
            user_text="希望增加每周提醒功能", channel="qq_group", scope_key="group:one", is_owner=True))
        manual = self.store.add_item(category="bugfix", user_text="补充建议", channel="manual_note")
        raw = self.store.path.read_text(encoding="utf-8")
        for token in ("sensitive", "private:one", "group:one", "group:two"):
            self.assertNotIn(token, raw)
        hidden = ChatFeedbackItem("hidden_fixture", "bugfix", "不要保存提醒故障")
        items = [hidden, b, c, a, manual]
        result = self.prompt(items)
        self.assertIn(b.feedback_id, result)
        for item in (hidden, c, a, manual):
            self.assertNotIn(item.feedback_id, result)
        self.assertEqual(feedback_batch(items, include_chat=False), [manual])
