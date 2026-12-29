"""以 SDK 对象重放虚构事件。拦截 HTTP 入口，不建立 QQ 连接。"""

import asyncio
import datetime as dt
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from botpy.api import BotAPI
from botpy.message import C2CMessage, GroupMessage

from dafeiyu_lite.backends import LLMBackend, ReplyResult
from dafeiyu_lite.bot import DafeiyuLiteClient, prepare_qq_bubbles
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.guardrails import QuotaSnapshot
from dafeiyu_lite.qq_delivery import TypingNotice, send_text
from dafeiyu_lite.qq_inbox import MAX_TEXT, QQInbox, expired
from dafeiyu_lite.qq_media import extract_media_and_ref, scene_indexes
from dafeiyu_lite.reminder_text import command as reminder_command
from dafeiyu_lite.runtime_hub import RuntimeHub

OWNER = "private:owner"
GROUP = "group:room"


class LocalModel(LLMBackend):
    def __init__(self):
        self.requests = []
        self.bubbles = ("我在听。",)
        self.op = None
        self.integration_op = None
        self.delay = 0

    async def start(self):
        pass

    async def close(self):
        pass

    async def reset_scope(self, scope_key):
        pass

    async def check_quota(self, *, force=False):
        return True, QuotaSnapshot(95, 95, 0)

    async def generate(self, req):
        self.requests.append(req)
        if self.delay:
            await asyncio.sleep(self.delay)
        return ReplyResult(reply="\n".join(self.bubbles), reply_bubbles=self.bubbles, sticker="",
                           memory_op=self.op or {"action": "none"}, latency_ms=12.5,
                           backend_name="local", model_name="test", raw_text="{}",
                           integration_op=self.integration_op)


class QQPrivate(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, QQ_OWNER_PRIVATE_OPENID="owner", QQ_GROUP_OPENID="room",
                                     QQ_OWNER_GROUP_OPENID="bound", QQ_PROACTIVE_AUTHORIZED=""))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = AppConfig(runtime_dir=root, db_path=root / "tmp.sqlite3", settings_path=root / "settings.json",
                             stickers_manifest_path=root / "none", embedding_enabled=False, decision_enabled=False,
                             post_review_mode="off", web_search_enabled=False, qq_private_merge_ms=0)
        self.hub = RuntimeHub(self.cfg, load_persisted=False)
        self.store = self.hub.store
        self.model = self.hub.backend = LocalModel()
        self.hub.schedule_vector_sync = lambda **kw: False
        self.client = object.__new__(DafeiyuLiteClient)
        self.client.hub = self.hub
        self.client.media_token = None
        self.client.owner_private_openid = "owner"
        self.client.owner_group_openid = "bound"
        self.client.allowed_group_openid = "room"
        self.client.group_name = "测试"
        self.client.http = SimpleNamespace(request=AsyncMock(side_effect=self.respond))
        self.client.api = BotAPI(self.client.http)
        self.client._inbox = QQInbox(self.client._dispatch_batch, on_busy=self.client._busy_notice)
        self.sent = []
        self.responses = []

    async def asyncTearDown(self):
        await self.client._inbox.close()
        await self.hub.close()

    async def respond(self, route, *, json):
        self.sent.append((route.path, json))
        if self.responses:
            outcome = self.responses.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        num = len(self.sent)
        return {"id": f"out-{num}", "ext_info": {"ref_idx": f"outref-{num}=="}}

    async def emit(self, mid, text="", *, group=False, sender=None, **more):
        event = "group_at_message_create" if group else "c2c_message_create"
        data = {"id": mid, "content": text,
                "author": {"member_openid": sender or "bound"} if group else {"user_openid": sender or "owner"},
                "group_openid": "room" if group else None,
                "message_scene": {"ext": ["msg_idx=in-" + mid + "==", "auth_token=ignored"]}, **more}
        calls = []
        self.client.ws_dispatch = lambda name, *a, **kw: calls.append(getattr(self.client, "on_" + name)(*a, **kw))
        parse = self.client._media_parser(event, GroupMessage if group else C2CMessage)
        parse({"id": "event", "d": data})
        for coro in calls:
            await coro

    async def drain(self):
        async with asyncio.timeout(3):
            while self.client._inbox.tasks or self.client._inbox.pending:
                await asyncio.sleep(0.005)

    def due_task(self, *, push=False):
        now = self.hub.get_user_now()[0]
        board = self.hub.reminders
        if push:
            board.change(dict(op="options", push_enabled=True, care_enabled=False,
                              revision=board.snapshot(now)["revision"]), now)
        board.change(reminder_command("1分钟后提醒我去看铃兰"), now - dt.timedelta(minutes=2), chat_scope=OWNER)

    def reminder_tasks(self):
        return self.hub.reminders.snapshot(self.hub.get_user_now()[0])["tasks"]

    async def test_reminder_single_native_event_private_bound_and_replay_protected(self):
        self.cfg.qq_private_merge_ms = 500
        await self.emit("new", "明早八点提醒我拿雨衣")
        await self.emit("new", "明早八点提醒我拿雨衣")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("下次私聊", self.sent[-1][1]["content"])
        await self.emit("list", "提醒列表")
        self.assertIn("拿雨衣", self.sent[-1][1]["content"])
        await self.emit("group", "提醒列表", group=True)
        self.assertNotIn("拿雨衣", self.sent[-1][1]["content"])
        self.assertFalse(self.model.requests)
        self.assertNotIn("拿雨衣", str(self.store.recent_turns(OWNER)))
        self.assertEqual(self.store.lookup_ref(OWNER, "new").content, "")
        self.assertEqual(self.store.lookup_ref(OWNER, "outref-1==").content, "")
        self.cfg.qq_private_merge_ms = 0
        await self.emit("quote", "取消提醒 1", message_type=103,
                        message_scene={"ext": ["ref_msg_idx=in-new=="]})
        await self.emit("asr", attachments=[{"content_type": "voice", "asr_refer_text": "取消提醒 1"}])
        await self.emit("unknown", "取消提醒 1", attachments=[{"content_type": "file"}])
        await self.emit("room", "取消提醒 1", group=True)
        self.assertEqual(self.reminder_tasks()[0]["state"], "pending")
        await self.emit("finish", "完成提醒 1")
        self.assertEqual(self.reminder_tasks()[0]["state"], "done")

    async def test_local_reminder_during_model_outage_and_care_from_split_text(self):
        self.due_task()
        with patch.object(self.hub, "chat_turn", new=AsyncMock(side_effect=TimeoutError)):
            await self.emit("offline", "今天好呀")
        self.assertEqual(self.sent[-1][1]["msg_id"], "offline")
        self.assertEqual(self.sent[-1][1]["msg_seq"], 2)
        self.assertIn("去看铃兰", self.sent[-1][1]["content"])
        self.assertEqual(self.reminder_tasks()[0]["via"], "reply")
        board = self.hub.reminders
        now = self.hub.get_user_now()[0]
        board.change(dict(op="options", care_enabled=True, push_enabled=False,
                          revision=board.snapshot(now)["revision"]), now)
        self.cfg.qq_private_merge_ms = 60
        await self.emit("plan", "我明天有面试")
        await self.emit("feeling", "有点紧张")
        await self.drain()
        self.assertEqual(self.reminder_tasks()[0]["kind"], "auto")
        self.assertEqual(len(self.model.requests), 1)

    async def test_due_delivery_keeps_regular_reply_and_leaves_no_raw_refs(self):
        self.due_task()
        await self.emit("group", "你好", group=True)
        self.assertEqual(len(self.sent), 1)
        await self.emit("hello", "今天好呀")
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[-2][1]["content"], "我在听。")
        self.assertIn("去看铃兰", self.sent[-1][1]["content"])
        self.assertEqual(self.sent[-1][1]["msg_id"], "hello")
        self.assertEqual(self.sent[-1][1]["msg_seq"], 2)
        self.assertEqual(self.reminder_tasks()[0]["via"], "reply")
        self.assertNotIn("去看铃兰", str(self.store.recent_turns(OWNER)))
        self.assertEqual(self.store.lookup_ref(OWNER, "out-3").content, "")
        await self.emit("again", "再聊一会儿吧")
        self.assertEqual(len(self.sent), 4)
        self.assertNotIn("去看铃兰", self.model.requests[-1].prompt_text)

    async def test_no_spare_slot_or_no_receipt_does_not_lose_reminders(self):
        self.due_task()
        self.model.bubbles = ("今天", "我", "很", "开心")
        with patch("dafeiyu_lite.bot.human_bubble_delay_sec", return_value=0):
            await self.emit("busy", "好呀")
        self.assertEqual(len(self.sent), 4)
        self.assertEqual(self.reminder_tasks()[0]["state"], "pending")
        self.model.bubbles = ("好哦",)
        self.responses = [{"id": "ok"}, {}]
        await self.emit("again", "你还在吗")
        self.assertEqual(self.reminder_tasks()[0]["state"], "pending")
        await self.emit("third", "好啦")
        self.assertEqual(self.reminder_tasks()[0]["state"], "notified")
        self.assertEqual(self.sent[-1][1]["msg_id"], "third")

    async def test_proactive_only_with_both_switches_sdk_receipt_and_current_recipient(self):
        self.hub.qq_ready = True
        with patch.dict(os.environ, QQ_PROACTIVE_AUTHORIZED="1"):
            self.due_task(push=True)
            self.assertFalse(await self.client._send_due(GROUP))
            with patch.dict(os.environ, QQ_OWNER_PRIVATE_OPENID="someone-else"):
                self.assertFalse(await self.client._send_due(OWNER))
            with patch.dict(os.environ, QQ_PROACTIVE_AUTHORIZED=""):
                self.assertFalse(await self.client._send_due(OWNER))
            self.assertFalse(self.sent)
            self.assertTrue(await self.client._send_due(OWNER))
            self.assertEqual(self.sent[-1][0], "/v2/users/{openid}/messages")
            self.assertFalse(self.sent[-1][1].get("msg_id"))
            self.assertEqual(self.reminder_tasks()[0]["via"], "push")
            self.assertFalse(await self.client._send_due(OWNER))
            self.assertEqual(len(self.sent), 1)

    async def test_official_denial_waits_for_new_private_chat(self):
        self.hub.qq_ready = True
        with patch.dict(os.environ, QQ_PROACTIVE_AUTHORIZED="1"):
            self.due_task(push=True)
            self.responses = [{"code": 40054013, "message": "未授权"}]
            self.assertFalse(await self.client._send_due(OWNER))
            self.assertTrue(self.reminder_tasks()[0]["attempted"])
            self.assertFalse(await self.client._send_due(OWNER))
            self.assertEqual(len(self.sent), 1)
            self.assertEqual(self.reminder_tasks()[0]["state"], "pending")
            await self.emit("new-chat", "你好")
            self.assertEqual(self.reminder_tasks()[0]["via"], "reply")
            self.assertIn("去看铃兰", self.sent[-1][1]["content"])

    async def test_care_only_after_real_direct_conversation(self):
        now = self.hub.get_user_now()[0]
        board = self.hub.reminders
        board.change(dict(op="options", care_enabled=True, push_enabled=False,
                          revision=board.snapshot(now)["revision"]), now)
        await self.emit("room", "我明天有面试", group=True)
        await self.emit("voice", attachments=[{"content_type": "voice", "asr_refer_text": "我明天有面试"}])
        self.assertFalse(self.reminder_tasks())
        await self.emit("mine", "我明天有面试，有点紧张")
        self.assertEqual(self.reminder_tasks()[0]["kind"], "auto")
        self.assertIn("有点紧张", str(self.hub.notebook.snapshot()["page"]))
        await self.emit("done", "不用再问了")
        self.assertFalse(self.reminder_tasks())

    async def test_quote_marker_or_redacted_quote_never_added_to_journal(self):
        await self.emit("unknown-quote", "春天我在山上看到了云海", message_type=103)
        await self.emit("hidden-quote", "秋天我在河边捡到了枫叶", message_type=103,
                        message_reference={"content": "请不要记下这里的内容"})
        await self.emit("quoted-op", "明早八点提醒我带伞", message_type="103")
        self.assertFalse(self.reminder_tasks())
        self.assertIsNone(self.hub.notebook.snapshot()["page"])

    async def test_notebook_native_commands_private_no_echo_to_history(self):
        self.cfg.qq_private_merge_ms = 300
        await self.emit("teach", "以后我说充电就是出门买抹茶")
        await self.emit("nick", "以后叫我小九")
        await self.drain()
        self.assertFalse(self.model.requests)
        self.assertIn("小九", self.sent[-1][1]["content"])
        for idx in ("teach", "in-teach==", "out-1", "outref-1=="):
            self.assertEqual(self.store.lookup_ref(OWNER, idx).content, "")
        self.assertNotIn("出门买抹茶", str(self.store.recent_turns(OWNER)))
        self.cfg.qq_private_merge_ms = 0
        await self.emit("use", "我今天要去充电")
        self.assertIn("出门买抹茶", self.model.requests[-1].prompt_text)
        self.assertIn("小九", self.model.requests[-1].prompt_text)
        await self.emit("read", "看看今天的日记")
        self.assertIn("我今天要去充电", self.sent[-1][1]["content"])
        self.assertEqual(len(self.model.requests), 1)
        await self.emit("group", "今天去充电", group=True)
        self.assertNotIn("小九", self.model.requests[-1].prompt_text)
        self.assertNotIn("出门买抹茶", self.model.requests[-1].prompt_text)
        await self.emit("asr", attachments=[{"content_type": "voice", "asr_refer_text": "以后叫我小八"}])
        self.assertEqual(self.hub.notebook.vocabulary(OWNER, "").nickname, "小九")

    async def test_three_messages_one_inference_latest_anchor_and_all_references(self):
        self.cfg.qq_private_merge_ms = 100
        await self.emit("a", "今天下雨了")
        await self.emit("b", "我没带伞")
        await self.emit("b", "我没带伞")
        await self.emit("c", "现在好冷")
        await self.drain()
        self.assertEqual(len(self.model.requests), 1)
        self.assertEqual(self.hub.limiter.current_hour_count(), 1)
        self.assertIn("今天下雨了\n我没带伞\n现在好冷", self.model.requests[0].prompt_text)
        self.assertEqual([r["msg_id"] for _, r in self.sent], ["c"])
        self.assertEqual(self.store.lookup_ref(OWNER, "a").content, "今天下雨了")
        self.assertEqual(self.store.lookup_ref(OWNER, "in-b==").content, "我没带伞")
        self.assertEqual(self.store.lookup_ref(OWNER, "in-c==").content, "现在好冷")
        self.assertEqual(self.store.lookup_ref(OWNER, "outref-1==").content, "我在听。")
        self.assertIsNone(self.store.lookup_ref(GROUP, "in-b=="))
        self.client._seen_incoming.clear()
        await self.emit("b", "重投")
        await self.emit("d", "重投", message_scene={"ext": ["msg_idx=in-b=="]})
        self.assertFalse(self.client._inbox.pending)

    async def test_quote_is_not_merged_and_uses_incoming_and_outgoing_refidx(self):
        self.cfg.qq_private_merge_ms = 500
        await self.emit("a", "先存这句")
        await self.emit("b", "第二句", message_type=103,
                        message_scene={"ext": ["msg_idx=in-b==", "ref_msg_idx=in-a=="]},
                        msg_elements=[{"msg_idx": "in-a==", "content": "错误的兜底原文"}])
        await self.emit("c", "展开讲讲", message_type=103,
                        message_scene={"ext": ["ref_msg_idx=outref-1=="]})
        self.assertEqual(len(self.model.requests), 3)
        prompt = self.model.requests[1].prompt_text
        self.assertIn("引用原消息", prompt)
        self.assertNotIn("错误的兜底原文", prompt)
        self.assertIn("引用原消息（来自 大肥鱼）：我在听。", self.model.requests[2].prompt_text)
        self.assertNotIn("unavailable", prompt)

    async def test_private_exclusion_applies_to_every_index(self):
        self.cfg.qq_private_merge_ms = 100
        await self.emit("a", "紫色灯笼")
        await self.emit("b", "这句话别记")
        await self.drain()
        for idx in ("a", "in-a==", "b", "in-b==", "out-1", "outref-1=="):
            self.assertEqual(self.store.lookup_ref(OWNER, idx).content, "")
        await self.emit("c", "我刚才说啥", message_type=103,
                        message_scene={"ext": ["ref_msg_idx=in-a=="]},
                        msg_elements=[{"msg_idx": "in-a==", "content": "紫色灯笼"}])
        self.assertNotIn("紫色灯笼", self.model.requests[-1].prompt_text)

    async def test_long_text_and_limit_feedback(self):
        await self.emit("long", "长" * (MAX_TEXT - 6) + "最后的细节。")
        self.assertIn("最后的细节。", self.model.requests[0].prompt_text)
        self.assertEqual(len(self.store.recent_turns(OWNER)[0].content), MAX_TEXT)
        await self.emit("overflow", "过" * (MAX_TEXT + 1))
        self.assertEqual(len(self.model.requests), 1)
        self.assertIn(str(MAX_TEXT), self.sent[-1][1]["content"])
        self.assertEqual(self.store.lookup_ref(OWNER, "overflow").content, "")

    async def test_nudge_life_and_private_only_suggestions(self):
        await self.emit("a", "不应该显示的名字", message_type=104)
        self.assertFalse(self.model.requests)
        route, req = self.sent[0]
        self.assertEqual(route, "/v2/users/{openid}/messages")
        self.assertEqual((req["msg_id"], req["msg_seq"]), ("a", 1))
        self.assertEqual(len(req["suggest_prompt"]), 3)
        self.assertNotIn("不应该显示", self.store.recent_turns(OWNER)[0].content)
        await self.emit("b", message_type=104)
        self.assertNotEqual(req["content"], self.sent[1][1]["content"])
        self.hub.interact_with_life("praise")
        lock = self.hub.life._state["last_web_interaction_at"]
        await self.emit("c", "投喂小鱼干")
        self.assertEqual(self.hub.life._state["last_web_interaction_at"], lock)
        self.assertEqual(self.hub.get_life_snapshot()["mood_history"][0]["source"], "rule")
        self.assertIn("小鱼干", self.hub.get_life_snapshot()["last_interaction_note"])
        await self.emit("d", "看看陪伴日历")
        self.assertIn("第 1 天", self.sent[-1][1]["content"])
        await self.emit("e", "看看鱼在干嘛")
        self.assertIn(self.hub.get_life_snapshot()["bot_clock_hm"], self.sent[-1][1]["content"])
        self.assertEqual(self.hub.limiter.current_hour_count(), 0)
        await self.emit("f", "投喂小鱼干", group=True)
        self.assertEqual(len(self.model.requests), 1)
        self.assertNotIn("suggest_prompt", self.sent[-1][1])

    async def test_unsupported_suggestions_fall_back_with_same_sequence(self):
        self.responses = [RuntimeError("不支持 suggest_prompt")]
        await self.emit("a", "戳戳大肥鱼")
        self.assertEqual([r["msg_seq"] for _, r in self.sent], [1, 1])
        self.assertNotIn("suggest_prompt", self.sent[-1][1])
        self.assertEqual(self.store.lookup_ref(OWNER, "outref-2==").content, self.sent[-1][1]["content"])

    async def test_typing_delay_and_rejection_cooldown(self):
        await self.emit("a", "在吗")
        self.assertEqual(len(self.sent), 1)
        self.responses = [RuntimeError("无权限")]
        self.model.delay = 0.04
        with patch.object(TypingNotice, "DELAY_SEC", 0.001):
            await self.emit("b", "讲个故事")
            await self.emit("c", "再讲一个")
        self.assertEqual([(r["msg_type"], r["msg_seq"]) for _, r in self.sent], [(0, 1), (6, 1), (0, 2), (0, 1)])
        self.assertEqual(self.sent[1][1]["input_notify"]["input_type"], 1)

    async def test_owner_memory_auto_update_recalled_after_restart_without_group_leak(self):
        old = self.store.add_memory(OWNER, "主人喜欢喝冰美式咖啡提神", subject="主人")
        self.model.op = {"action": "add", "content": "主人每天下午喜欢喝冰美式咖啡提神加双份浓缩",
                         "subject": "主人"}
        await self.emit("new-pref", "我的冰美式现在要加双份浓缩了")
        self.assertEqual(self.hub.get_memory_lifecycle_status(OWNER)["reconcile"]["pending"], 1)
        await self.hub.close()
        self.hub = self.client.hub = RuntimeHub(self.cfg, load_persisted=False)
        self.store = self.hub.store
        self.model = self.hub.backend = LocalModel()
        self.hub.schedule_vector_sync = lambda **kw: False
        updated = "主人每天下午喜欢喝双份浓缩冰美式咖啡提神"
        self.model.complete_text = AsyncMock(return_value=(json.dumps({
            "decision": "update", "merge_ids": [old], "content": updated, "trigger_tags": "咖啡,下午"
        }), "test", 2, {}))
        self.hub._started = True
        self.hub.cognition.is_impression_due = lambda **kw: False
        self.hub.life.claim_daily_enrichment = lambda **kw: False
        self.hub.integrations.refresh_ambient_caches = AsyncMock()
        await self.hub._run_lifecycle_tick()
        self.assertEqual(self.hub.get_memory_lifecycle_status(OWNER)["reconcile"]["pending"], 0)
        self.assertEqual(self.store.get_memory_by_id(OWNER, old).status, "superseded")
        await self.emit("recall", "下午喝咖啡，我一般怎么点？")
        self.assertIn(updated, self.model.requests[-1].prompt_text)
        await self.emit("public", "下午喝咖啡，我一般怎么点？", group=True)
        self.assertNotIn("双份浓缩", self.model.requests[-1].prompt_text)

    async def test_asr_and_cards_cannot_trigger_write_or_permanent_memory(self):
        self.model.op = {"action": "add", "content": "不应记住这个转写"}
        self.model.integration_op = {"service": "spotify", "action": "pause"}
        self.hub.integrations.execute_op = AsyncMock()
        await self.emit("voice", attachments=[{"content_type": "voice", "asr_refer_text": "暂停播放",
                                               "voice_wav_url": "https://invalid.invalid/voice"}])
        self.assertIn("暂停播放", self.model.requests[0].prompt_text)
        self.assertNotIn("invalid.invalid", self.model.requests[0].prompt_text)
        self.assertFalse(self.model.requests[0].allow_memory)
        await self.emit("card", message_type=3, ark_data={"fields": {"title": "演唱会", "address": "详细位置",
                                                                       "jump_url": "https://invalid.invalid/card"}})
        self.assertIn("演唱会", self.model.requests[-1].prompt_text)
        self.assertNotIn("详细位置", self.model.requests[-1].prompt_text)
        self.assertFalse(self.store.list_memories(OWNER))
        self.hub.integrations.execute_op.assert_not_called()
        await self.emit("empty", attachments=[{"content_type": "voice"}])
        self.assertIn("转写", self.sent[-1][1]["content"])
        self.assertEqual(len(self.model.requests), 2)

    async def test_partial_delivery_records_only_success_no_media_after_rejection(self):
        self.model.bubbles = ("收到第一条", "未送出的结尾")
        self.responses = [json.dumps({"id": "ack", "ext_info": {"ref_idx": "ack-index"}}),
                          {"code": 40034005, "message": "回复消息msg_id已过期"}]
        with patch("dafeiyu_lite.bot.human_bubble_delay_sec", return_value=0):
            await self.emit("a", "在吗")
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.store.recent_turns(OWNER)[-1].content, "收到第一条")
        self.assertEqual(self.store.lookup_ref(OWNER, "ack-index").content, "收到第一条")
        self.assertNotIn(OWNER, self.hub._prompt_scopes)

    async def test_group_sender_isolation_and_closed_group_when_unbound(self):
        self.cfg.qq_group_merge_ms = 100
        self.cfg.strict_tos_mode = False
        await self.emit("a", "甲", group=True, sender="x")
        await self.emit("b", "乙", group=True, sender="y")
        await self.emit("c", "丙", group=True, sender="x")
        await self.emit("d", "丁", sender="x")
        await self.emit("e", "戊", group=True, sender="y", group_openid="other")
        await self.drain()
        self.assertEqual({t.content for t in self.store.recent_turns(GROUP) if t.role == "user"}, {"甲\n丙", "乙"})
        self.client.allowed_group_openid = ""
        await self.emit("f", "己", group=True)
        self.assertFalse(self.client._inbox.pending)
        self.assertEqual(len(self.sent), 2)

    async def test_expired_missing_and_shutdown(self):
        past = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1, minutes=1)
        await self.emit("old", "你好", timestamp=past.isoformat())
        await self.emit("", "你好")
        await self.emit("bot", "你好", author={"user_openid": "owner", "bot": True})
        self.cfg.qq_private_merge_ms = 500
        await self.emit("new", "刚到")
        await self.client._inbox.close()
        self.assertFalse(self.model.requests)
        self.assertFalse(self.sent)

    async def test_burst_during_inference_and_new_batch_are_serialized(self):
        self.cfg.qq_private_merge_ms = 30
        self.model.delay = 0.2
        await self.emit("a", "第一波")
        async with asyncio.timeout(1):
            while not self.model.requests:
                await asyncio.sleep(.005)
        await self.emit("b", "第二波")
        await self.emit("c", "和补充")
        await self.drain()
        self.assertEqual([r["msg_id"] for _, r in self.sent], ["a", "c"])
        self.assertEqual(self.sent[0][1]["message_reference"], {"message_id": "in-a=="})
        self.assertFalse(self.sent[1][1].get("message_reference"))
        self.assertIn("第二波\n和补充", self.model.requests[1].prompt_text)
        self.assertIn("我在听。", self.model.requests[1].prompt_text)

    async def test_interaction_switch_nudge_does_not_fall_through_to_model(self):
        self.cfg.qq_private_play = False
        await self.emit("no-nudge", message_type=104)
        await self.emit("group-nudge", group=True, message_type=104)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.model.requests, [])
        await self.emit("ordinary", "在不在")
        self.assertEqual(len(self.model.requests), 1)

    async def test_calendar_draw_cycles_only_safe_current_pins_without_copying_contents(self):
        self.store.add_memory(GROUP, "群里去哪吃烤鸭", pinned=True)
        self.store.add_memory(OWNER, "我家在水下街道七号", pinned=True)
        self.store.add_memory(OWNER, "普通记忆没有置顶")
        await self.emit("empty", "捞一条回忆")
        self.assertIn("空的", self.sent[-1][1]["content"])
        notes = ["小鱼第一次见到飘雪", "只爱薄荷巧克力"]
        for note in notes:
            self.store.add_memory(OWNER, note, pinned=True)
        await self.emit("cal", "看看陪伴日历")
        self.assertIn({"text": "捞一条回忆"}, self.sent[-1][1]["suggest_prompt"])
        for mid in ("one", "two", "three"):
            await self.emit(mid, "捞一条回忆")
        draws = [req["content"] for _, req in self.sent[-3:]]
        self.assertEqual(draws[0], draws[2])
        self.assertNotEqual(draws[0], draws[1])
        self.assertTrue(all(any(note in d for d in draws) for note in notes))
        self.assertEqual(self.store.lookup_ref(OWNER, "outref-4==").content, "")
        self.assertFalse(any(n in t.content for t in self.store.recent_turns(OWNER) for n in notes))
        self.assertFalse(self.model.requests)
        await self.emit("in-group", "捞一条回忆", group=True)
        self.assertEqual(len(self.model.requests), 1)
        self.assertTrue(all(note not in self.model.requests[0].prompt_text for note in notes))

    async def test_no_transcript_or_forwarded_data_cannot_become_commands(self):
        for num, kwargs in enumerate(({"attachments": [{"content_type": "voice"}]}, {"message_type": 102})):
            await self.emit(str(num), "投喂小鱼干", **kwargs)
        self.assertFalse(self.model.requests)
        self.assertEqual(self.hub.qq_health.counts.interactions, 0)
        await self.emit("map", "定位", message_type=3,
                        ark_data={"ark_type": "map", "fields": {"title": "精确地点不会外传"}})
        self.assertNotIn("精确地点不会外传", self.model.requests[0].prompt_text)
        self.assertEqual(self.store.lookup_ref(OWNER, "map").content, "")

    async def test_mixed_media_and_unavailable_images_preserve_text(self):
        self.cfg.qq_private_merge_ms = 500
        await self.emit("q", "看一下这张图的风格")
        with patch("dafeiyu_lite.bot.download_images", new=AsyncMock(return_value=[])) as download:
            await self.emit("img", attachments=[{"content_type": "image/jpeg", "url": "https://img.qpic.cn/one.jpg"}])
        self.assertEqual(download.await_args.args[1], ("https://img.qpic.cn/one.jpg",))
        self.assertEqual(len(self.model.requests), 1)
        self.assertIn("看一下这张图的风格", self.model.requests[0].prompt_text)
        self.assertFalse(self.model.requests[0].allow_memory)
        self.assertEqual(self.sent[-1][1]["msg_id"], "img")
        self.assertEqual(self.hub.qq_health.counts.merged_extra, 1)

    async def test_excluded_quote_cannot_restore_an_image(self):
        await self.emit("a", "这张图别记")
        with patch("dafeiyu_lite.bot.download_images", new=AsyncMock(return_value=[])) as download:
            await self.emit("b", "刚才说了什么", message_type=103,
                            message_scene={"ext": ["ref_msg_idx=in-a=="]},
                            msg_elements=[{"msg_idx": "in-a==", "content": "原文不应出现", "attachments": [
                                {"content_type": "image/jpeg", "url": "https://img.qpic.cn/past.jpg"}]}],
                            attachments=[{"content_type": "image/jpeg", "url": "https://img.qpic.cn/new.jpg"}])
        self.assertEqual(download.await_args.args[1], ("https://img.qpic.cn/new.jpg",))
        self.assertNotIn("原文不应出现", self.model.requests[-1].prompt_text)

    async def test_busy_notice_rate_limit_and_queue_survival(self):
        self.model.delay = 0.09
        with patch("dafeiyu_lite.qq_inbox.MAX_READY_PER_SCOPE", 1):
            first = asyncio.create_task(self.emit("first", "最前面"))
            async with asyncio.timeout(1):
                while not self.model.requests:
                    await asyncio.sleep(.005)
            await self.emit("over-1", "排不上")
            await self.emit("over-2", "再试")
            await first
        self.assertEqual([r["msg_id"] for _, r in self.sent], ["over-1", "first"])
        self.assertIn("没排上", self.sent[0][1]["content"])
        self.assertEqual(self.hub.qq_health.counts.busy, 2)
        self.assertEqual(len(self.model.requests), 1)
        self.assertFalse(self.client._inbox.tasks)
        self.assertFalse(self.client._inbox.locks)

    async def test_typing_success_media_and_slots(self):
        self.model.bubbles = ("第一句", "第二句", "第三句", "第四句")
        self.model.delay = 0.05
        with patch.object(TypingNotice, "DELAY_SEC", 0.001), \
                patch("dafeiyu_lite.bot.human_bubble_delay_sec", return_value=0):
            await self.emit("slow", "慢慢说")
        self.assertEqual([r["msg_seq"] for _, r in self.sent], [1, 2, 3, 4])
        self.assertEqual(self.sent[0][1]["msg_type"], 6)
        self.assertEqual(self.sent[-1][1]["content"], "第三句\n第四句")
        self.assertFalse(self.hub.qq_health.counts.typing_errors)
        self.assertEqual(self.store.lookup_ref(OWNER, "outref-4==").content, "第三句\n第四句")
        self.assertIsNone(self.store.lookup_ref(OWNER, "outref-1=="))

    async def test_image_only_response_failure_sends_fallback_and_no_sticker_usage(self):
        msg = C2CMessage(self.client.api, "ev", {"id": "m", "author": {"user_openid": "owner"}})
        trace = {}
        with patch.object(self.store, "mark_sticker_used") as used:
            self.responses = [{"file_info": "upload"}, {"code": 40034004, "message": "图片未送出"}]
            res = {"integration_media": {"b64": "aW1hZ2U="}}
            await self.client._deliver_response(msg, OWNER, "private", res, reserved=1, trace=trace)
        self.assertEqual(self.sent[0][0], "/v2/users/{openid}/files")
        self.assertFalse(self.sent[0][1]["srv_send_msg"])
        self.assertEqual([r["msg_seq"] for _, r in self.sent[1:]], [2, 3])
        self.assertEqual(self.sent[1][1]["msg_type"], 7)
        self.assertIn("发送确认", self.sent[-1][1]["content"])
        self.assertEqual(trace["delivery"], "fallback")
        self.assertTrue(self.store.recent_turns(OWNER)[-1].exclude_recall)
        used.assert_not_called()

    async def test_image_upload_response_with_charset_indexes_correct_scope(self):
        msg = GroupMessage(self.client.api, "ev", {"id": "m", "group_openid": "room",
                                                   "author": {"member_openid": "bound"}})
        self.responses = [json.dumps({"file_info": "upload"})]
        await self.client._deliver_response(msg, GROUP, "group",
                                            {"integration_media": {"b64": "aW1hZ2U="}}, reserved=0, trace={})
        self.assertEqual(self.sent[0][0], "/v2/groups/{group_openid}/files")
        self.assertEqual(self.sent[-1][1]["media"], {"file_info": "upload"})
        self.assertEqual(self.store.lookup_ref(GROUP, "outref-2==").image_note, "配图")
        self.assertIsNone(self.store.lookup_ref(OWNER, "outref-2=="))

    async def test_settings_stats_and_trace_are_bounded_and_redacted(self):
        with self.assertRaises(ValueError):
            self.hub.update_guardrails({"qq_private_merge_ms": 1000, "qq_private_play": "off"})
        self.assertEqual(self.cfg.qq_private_merge_ms, 0)
        self.hub.update_guardrails({"qq_private_merge_ms": -5, "qq_group_merge_ms": 3000,
                                    "qq_private_play": False, "qq_private_typing": False})
        new = AppConfig(settings_path=self.cfg.settings_path)
        new.load_persisted_settings()
        self.assertEqual((new.qq_private_merge_ms, new.qq_group_merge_ms), (0, 2500))
        self.assertFalse(new.qq_private_play or new.qq_private_typing)
        await self.emit("t", "私聊测试内容不能进诊断")
        await self.emit("t", "重复")
        status = self.hub.get_status_snapshot()
        counts = status["guardrails"]["qq_health"]
        self.assertEqual((counts["duplicates"], counts["private_events"], counts["delivered"]), (1, 1, 1))
        self.assertEqual(self.hub.metrics.maxlen, 50)
        metric = status["recent_metrics"][0]
        self.assertEqual(metric["trace"]["delivery"], "ok")
        self.assertIn("recall_ms", metric["trace"])
        public = json.dumps([counts, metric], ensure_ascii=False)
        self.assertNotIn(OWNER, public)
        self.assertNotIn("私聊测试内容", public)
        self.assertNotIn("auth_token", public)

    def add_updates(self, *updates):
        watch = self.hub.watch_hub
        task = watch.upsert_task(plugin_id="x_watcher", task_type="x_account", target_key="reef",
                                 target_label="@Reef", poll_interval_sec=600)
        return watch.add_events(task_id=task["id"], plugin_id="x_watcher", events=[
            {"event_uid": f"x:{idx}", "author": "@Reef", "summary": summary}
            for idx, summary in enumerate(updates)
        ])

    async def test_private_watch_digest_marks_only_the_shown_page_after_ack(self):
        self.add_updates("第一条通知", "潜水课开课", "泡泡池开放", "海岛音乐节 https://example.invalid/private")
        self.responses = [{"code": 40054013, "message": "用户拒收消息"}]
        await self.emit("rejected", "看看未读动态")
        watch = self.hub.watch_hub
        self.assertEqual(watch.count_unread(), 4)
        await self.emit("now", "看看鱼在干嘛")
        self.assertIn({"text": "看看未读动态"}, self.sent[-1][1]["suggest_prompt"])
        await self.emit("page", "看看未读动态")
        self.assertEqual(watch.count_unread(), 1)
        self.assertIn("海岛音乐节", self.sent[-1][1]["content"])
        self.assertNotIn("example.invalid", self.sent[-1][1]["content"])
        self.assertNotIn("第一条通知", self.sent[-1][1]["content"])
        self.assertNotIn("海岛音乐节", self.store.recent_turns(OWNER)[-1].content)
        await self.emit("page2", "看看未读动态")
        self.assertIn("第一条通知", self.sent[-1][1]["content"])
        self.assertEqual(watch.count_unread(), 0)
        self.assertFalse(self.model.requests)

    async def test_unconfirmed_bubbles_do_not_consume_watch_mentions_or_siblings(self):
        self.add_updates("珊瑚礁摄影比赛开幕", "海豚救援活动发布")
        self.model.bubbles = ("嗨，过来抱一下。", "Reef 刚发了珊瑚礁摄影比赛开幕的消息。")
        self.responses = [{"id": "first"}, {"code": 40034005, "message": "已过期"}]
        with patch("dafeiyu_lite.bot.human_bubble_delay_sec", return_value=0):
            await self.emit("m", "今天还好")
        watch = self.hub.watch_hub
        self.assertEqual(watch.count_unread(), 2)
        self.model.bubbles = ("Reef 刚发了珊瑚礁摄影比赛开幕的消息。",)
        await self.emit("n", "有什么消息吗")
        self.assertEqual([ev["summary"] for ev in watch.list_events(unread_only=True)], ["海豚救援活动发布"])
        self.model.bubbles = ("Reef 暂时没有新动态。",)
        await self.emit("o", "还有吗")
        self.assertEqual(watch.count_unread(), 1)

    async def test_legacy_plugin_read_deferred_and_control_panel_still_independent(self):
        from dafeiyu_lite.integrations.base import ActionResult

        events = self.add_updates("樱花祭开始报名")
        watch = self.hub.watch_hub

        async def query(*args):
            watch.mark_delivered([events[0]["id"]], via="chat_query")
            self.assertEqual(watch.count_unread(), 1)
            return ActionResult(ok=True, summary="樱花祭开始报名")

        self.hub.integrations.execute_op = AsyncMock(side_effect=query)
        self.model.integration_op = {"service": "x_watcher", "action": "recent_watch_updates"}
        self.model.bubbles = ("Reef 刚发布了樱花祭开始报名的消息。",)
        self.responses = [{"code": 40054013, "message": "用户拒收消息"}]
        await self.emit("fail", "帮我看看推文")
        self.assertEqual(watch.count_unread(), 1)
        await self.emit("ok", "帮我看看推文")
        self.assertEqual(watch.count_unread(), 0)
        self.assertEqual(self.hub.integrations.execute_op.await_count, 2)

    async def test_watch_push_disabled_and_explicit_failure_does_not_retry_in_loop(self):
        self.add_updates("小鱼开放日")
        self.hub.qq_ready = True
        self.assertFalse(self.hub.config.proactive_watch_enabled)
        await self.client._check_and_send_proactive_watch_events()
        self.assertEqual(self.sent, [])
        with patch.dict(os.environ, QQ_PROACTIVE_AUTHORIZED="true"):
            await self.client._check_and_send_proactive_watch_events()
            self.assertEqual(self.sent, [])
            self.hub.config.proactive_watch_enabled = True
            self.responses = [{"code": 40034105, "message": "无权限"}]
            await self.client._check_and_send_proactive_watch_events()
            await self.client._check_and_send_proactive_watch_events()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.hub.watch_hub.count_unread(), 1)

    async def test_watch_push_enabled_delivers_and_settings_api_validates(self):
        from aiohttp.test_utils import TestClient, TestServer
        from dafeiyu_lite.webui import WebUIServer

        self.add_updates("鲸鱼港早潮")
        self.hub.qq_ready = True
        async with TestClient(TestServer(WebUIServer(self.hub).app)) as client:
            snap = await (await client.get("/api/watch-tasks")).json()
            self.assertFalse(snap["qq_push_authorized"])
            self.assertFalse(snap["proactive_watch_enabled"])
            denied = await client.post("/api/watch-tasks/settings", json={"proactive_watch_enabled": True})
            self.assertEqual(denied.status, 400)
            self.assertFalse(self.hub.config.proactive_watch_enabled)
            for bad in ({}, {"proactive_watch_enabled": "yes"}, {"proactive_watch_enabled": 1}):
                resp = await client.post("/api/watch-tasks/settings", json=bad)
                self.assertEqual(resp.status, 400)
            with patch.dict(os.environ, QQ_PROACTIVE_AUTHORIZED="true"):
                on_resp = await client.post("/api/watch-tasks/settings", json={"proactive_watch_enabled": True})
                self.assertEqual(on_resp.status, 200)
                on_data = await on_resp.json()
                self.assertTrue(on_data["qq_push_authorized"])
                self.assertTrue(on_data["proactive_watch_enabled"])
                self.assertTrue(self.hub.config.proactive_watch_enabled)
                saved = json.loads(self.cfg.settings_path.read_text(encoding="utf-8"))
                self.assertTrue(saved["proactive_watch_enabled"])

                res = await self.client._check_and_send_proactive_watch_events()
                self.assertEqual(res, {"status": "ok", "count": 1})
                self.assertEqual(len(self.sent), 1)
                self.assertEqual(self.hub.watch_hub.count_unread(), 0)
                events = self.hub.watch_hub.list_events(limit=5)
                self.assertEqual(events[0]["delivered_via"], "qq_proactive")

                off_resp = await client.post("/api/watch-tasks/settings", json={"proactive_watch_enabled": False})
                self.assertEqual(off_resp.status, 200)
                self.assertFalse((await off_resp.json())["proactive_watch_enabled"])
                self.assertFalse(self.hub.config.proactive_watch_enabled)

    async def test_long_integration_result_preserves_target_and_cached_original(self):
        from dafeiyu_lite.integrations.base import ActionResult

        raw = "\n".join(f"天气站 {i}，晴朗" for i in range(400)) + "\n白鲸港今晚起雾，能见度 300 米。\n" + \
            "\n".join(f"海面温度 {i} 度" for i in range(400))
        action = ActionResult(ok=True, summary=raw, needs_followup=True)
        self.model.integration_op = {"service": "weather", "action": "lookup"}
        self.hub.integrations.execute_op = AsyncMock(return_value=action)
        await self.emit("weather", "白鲸港今晚天气怎么样")
        self.assertEqual(action.summary, raw)
        self.assertEqual(len(self.model.requests), 2)
        self.assertIn("白鲸港今晚起雾，能见度 300 米", self.model.requests[1].prompt_text)
        self.assertNotIn("天气站 390，晴朗", self.model.requests[1].prompt_text)
        self.assertNotIn("白鲸港", json.dumps(self.hub.get_status_snapshot()["recent_metrics"], ensure_ascii=False))

    async def test_no_lost_turn_after_review_failure_and_replay(self):
        with patch.object(self.hub.post_reviewer, "review", side_effect=RuntimeError("synthetic failure")):
            await self.emit("late", "我在等你的答复")
        self.assertEqual([t.role for t in self.store.recent_turns(OWNER)], ["user", "assistant"])
        self.assertEqual(self.hub.qq_health.counts.delivered, 0)
        self.assertEqual(self.hub.qq_health.counts.fallback, 1)
        self.assertEqual(self.hub.metrics[-1].trace["delivery"], "fallback")
        self.assertFalse(self.hub.metrics[-1].ok)
        self.assertNotIn(OWNER, self.hub._prompt_scopes)
        self.assertEqual(self.store.lookup_ref(OWNER, "outref-1==").content, "")
        self.client._seen_incoming.clear()
        await self.emit("late", "我在等你的答复")
        self.assertEqual(len(self.sent), 1)
        await self.emit("next", "再试一下")
        self.assertEqual(self.sent[-1][1]["content"], "我在听。")

    async def test_hurt_survives_rejection_and_ignores_indirect_speech(self):
        self.cfg.strict_tos_mode = False
        await self.emit("voice", group=True, sender="guest", attachments=[
            {"content_type": "voice", "asr_refer_text": "垃圾机器人"}])
        self.assertFalse(self.hub.life._state.get("pending_group_hurt"))
        await self.emit("hurt", "垃圾机器人", group=True, sender="guest")
        self.assertTrue(self.hub.life._state.get("pending_group_hurt"))
        self.responses = [{"code": 40034005, "message": "已过期"}]
        await self.emit("fail", "你怎么了？")
        self.assertIn("刚发生的事", self.model.requests[-1].prompt_text)
        self.assertTrue(self.hub.life._state.get("pending_group_hurt"))
        self.model.bubbles = ("刚才在群里有点委屈。",)
        await self.emit("again", "你怎么了？")
        self.assertIn("刚发生的事", self.model.requests[-1].prompt_text)
        self.assertFalse(self.hub.life._state.get("pending_group_hurt"))

    async def test_naked_quote_and_conflicting_reference(self):
        self.model.op = {"action": "add", "content": "错误的第三方信息"}
        self.model.integration_op = {"service": "spotify", "action": "pause"}
        self.hub.integrations.execute_op = AsyncMock(return_value=None)
        await self.emit("ref-only", message_type=103,
                        message_scene={"ext": ["ref_msg_idx=correct"]},
                        message_reference={"message_id": "wrong", "content": "不相关的转发"},
                        msg_elements=[{"msg_idx": "correct", "content": "引用的原话"}])
        self.assertIn("引用的原话", self.model.requests[-1].prompt_text)
        self.assertNotIn("不相关的转发", self.model.requests[-1].prompt_text)
        self.hub.integrations.execute_op.assert_not_called()
        self.assertFalse(self.store.list_memories(OWNER))

    async def test_card_previews_and_unstructured_payload_stay_private(self):
        pic = {"content_type": "image/jpeg", "url": "https://example.invalid/private.jpg"}
        with patch("dafeiyu_lite.bot.download_images", new=AsyncMock(return_value=[])) as download:
            await self.emit("unknown", "不可转交的卡片原文", message_type=3, attachments=[pic])
            self.assertNotIn("不可转交", self.model.requests[-1].prompt_text)
            self.assertEqual(download.await_args.args[1], ())
        urls, _, _, text = extract_media_and_ref({"message_type": 103, "msg_elements": [
            {"message_type": 3, "content": "定位", "attachments": [pic]}]})
        self.assertEqual((urls, text), ((), ""))

    async def test_notice_unsupported_does_not_lose_body(self):
        self.responses = [{"code": 40034011, "message": "suggest_prompt 参数无效"}]
        await self.emit("n", message_type=104)
        self.assertEqual(len(self.sent), 2)
        self.assertNotIn("suggest_prompt", self.sent[-1][1])
        self.assertEqual(self.sent[0][1]["msg_seq"], self.sent[-1][1]["msg_seq"])
        self.assertEqual(self.hub.qq_health.counts.delivered, 1)

    async def test_long_reply_truncated_by_gateway_is_partial_but_split_is_complete(self):
        self.model.bubbles = ("海" * 600,)
        self.responses = [{"code": 40054007}, {"id": "cut"}]
        await self.emit("long", "讲个故事")
        counts = self.hub.qq_health.counts
        self.assertEqual((counts.partial, counts.delivered), (1, 0))
        self.assertEqual(self.hub.metrics[-1].trace["delivery"], "partial")
        self.assertEqual(self.store.recent_turns(OWNER)[-1].content, "海" * 449 + "…")
        self.assertEqual(self.store.lookup_ref(OWNER, "cut").content, self.sent[-1][1]["content"])
        self.model.bubbles = ("风" * 1050,)
        with patch("dafeiyu_lite.bot.human_bubble_delay_sec", return_value=0):
            await self.emit("split", "再讲一个")
        self.assertEqual(len(self.sent), 4)
        self.assertEqual((counts.partial, counts.delivered), (1, 1))
        self.assertEqual(self.hub.metrics[-1].trace["delivery"], "ok")

    async def test_long_watch_digest_fits_gateway_and_advances(self):
        self.add_updates(*(c * 179 for c in "甲乙丙丁"))

        async def limited(route, *, json):
            if len(json["content"]) > 450:
                return {"code": 40054007}
            return await self.respond(route, json=json)

        self.client.http.request.side_effect = limited
        await self.emit("first", "看看未读动态")
        text = self.sent[-1][1]["content"]
        self.assertLessEqual(len(text), 450)
        self.assertEqual(text.count("…"), 3)
        self.assertTrue(all(c in text for c in "乙丙丁"))
        self.assertEqual(self.hub.watch_hub.count_unread(), 1)
        await self.emit("second", "看看未读动态")
        self.assertIn("甲" * 179, self.sent[-1][1]["content"])
        self.assertEqual(self.hub.watch_hub.count_unread(), 0)

    async def test_watch_dashboard_counts_and_bulk_read_validation(self):
        from aiohttp.test_utils import TestClient, TestServer
        from dafeiyu_lite.webui import WebUIServer

        self.add_updates(*(f"动态{i}" for i in range(121)))
        async with TestClient(TestServer(WebUIServer(self.hub).app)) as client:
            snap = await (await client.get("/api/watch-tasks")).json()
            self.assertEqual(snap["tasks"][0]["unread_count"], 121)
            url = "/api/watch-tasks/events/mark-read"
            self.assertEqual((await client.post(url)).status, 400)
            for data in ({"event_ids": "bad"}, {"event_ids": [False]}, {"ev_ids": []}, {"event_ids": [2**65]}):
                self.assertEqual((await client.post(url, json=data)).status, 400)
            empty = await (await client.post(url, json={"event_ids": []})).json()
            self.assertEqual(empty["marked"], 0)
            await self.emit("page", "看看未读动态")
            data = await (await client.get("/api/watch-tasks")).json()
            self.assertEqual(data["unread_count"], 118)
            self.assertEqual(data["tasks"][0]["unread_count"], 118)
            all_read = await (await client.post(url, json={})).json()
            self.assertEqual(all_read["marked"], 118)
            self.assertEqual(all_read["unread_count"], 0)
            self.assertEqual(all_read["events"][0]["delivered_via"], "chat_query")

    async def test_watch_poll_cannot_reactivate_or_orphan(self):
        watch = self.hub.watch_hub
        task = watch.upsert_task(plugin_id="local", task_type="feed", target_key="sea", target_label="sea")
        tid = task["id"]
        async def poll(*args):
            watch.set_task_status(tid, "paused")
            return {"events": [{"event_uid": "late", "summary": "已暂停"}]}
        svc = SimpleNamespace(poll_watch_task=poll)
        mgr = SimpleNamespace(get_service_entry=lambda _: (svc, {"enabled": True}, {}))
        await watch.poll_due_tasks(mgr)
        self.assertEqual(watch.get_task(tid)["status"], "paused")
        self.assertEqual(watch.count_unread(), 0)
        watch.set_task_status(tid, "active")
        async def delete(*args):
            watch.delete_task(tid)
            return {"events": [{"event_uid": "gone", "summary": "任务已删除"}]}
        svc.poll_watch_task = delete
        await watch.poll_due_tasks(mgr)
        self.assertEqual(watch.count_unread(), 0)


class QQProtocol(unittest.IsolatedAsyncioTestCase):
    def test_reference_scene_and_multiple_elements(self):
        raw = {"message_type": 103, "message_scene": {"ext": ["auth_token=ignored", "msg_idx=a==", "ref_msg_idx=b=="]},
               "msg_elements": [{"msg_idx": "other", "content": "别的消息"},
                                {"msg_idx": "b==", "content": "原文"}]}
        self.assertEqual(scene_indexes(raw), {"msg_idx": "a==", "ref_msg_idx": "b=="})
        self.assertEqual(extract_media_and_ref(raw), ((), True, "b==", "原文"))

    async def test_only_ambiguous_sends_can_be_confirmed_by_dedup(self):
        fake = SimpleNamespace(reply=AsyncMock(side_effect=[None, RuntimeError("40054005")]))
        with patch("dafeiyu_lite.qq_delivery.asyncio.sleep", new=AsyncMock()):
            ack = await send_text(fake, "收到", sequence=2)
        self.assertEqual(ack.content, "收到")
        self.assertEqual([c.kwargs["msg_seq"] for c in fake.reply.await_args_list], [2, 2])
        fake.reply = AsyncMock(side_effect=RuntimeError("消息被去重"))
        self.assertIsNone(await send_text(fake, "重复"))
        self.assertEqual(fake.reply.await_count, 1)

    async def test_time_and_reply_limits(self):
        now = dt.datetime.now(dt.timezone.utc)
        msg = SimpleNamespace(timestamp=(now - dt.timedelta(hours=1)).isoformat())
        self.assertTrue(expired(msg, now=now))
        for scope, limit in (("private", 4), ("group", 5)):
            for media in (False, True):
                for reserved in (0, 1):
                    out = prepare_qq_bubbles(["甲"] * 10, scope_type=scope, reserved=reserved, has_sticker=media)
                    self.assertEqual(len(out) + reserved + int(media), limit)

    def test_watchdog_threshold_and_rescheduling(self):
        from unittest.mock import Mock
        from dafeiyu_lite.qq_health import QQHealth

        health = QQHealth()
        loop = Mock()
        loop.time.side_effect = [1.499, 2.999]
        health._sample(loop, 1)
        self.assertEqual(health.snapshot()["stalls"], 0)
        with self.assertLogs("dafeiyu_lite.qq_health", level="WARNING"):
            health._sample(loop, 2.499)
        self.assertEqual(health.snapshot()["stalls"], 1)
        self.assertEqual(health.snapshot()["peak_ms"], 500)
        self.assertAlmostEqual(loop.call_at.call_args.args[0], 3.999)
        health.stop()
        loop.call_at.return_value.cancel.assert_called_once()
        self.assertFalse(health.snapshot()["running"])

    async def test_deadline_is_absolute_and_overflow_starts_a_fresh_batch(self):
        from dafeiyu_lite.qq_inbox import Incoming, MAX_WAIT_SEC

        deliver = AsyncMock()
        inbox = QQInbox(deliver)
        self.addAsyncCleanup(inbox.close)

        def incoming(text):
            return Incoming(object(), OWNER, "private", "", "owner", "", True, "m", text, (), False, "", "")

        item = incoming("甲" * (MAX_TEXT - 2))
        inbox.submit(item, merge_ms=1200, image_sec=3)
        batch = inbox.pending[item.key]
        batch.started -= MAX_WAIT_SEC - .3
        inbox.submit(incoming("乙"), merge_ms=1200, image_sec=3)
        self.assertEqual(batch.timer.when(), batch.started + MAX_WAIT_SEC)
        inbox.submit(incoming("丙"), merge_ms=1200, image_sec=3)
        await asyncio.gather(*inbox.tasks)
        self.assertEqual(deliver.await_args.args[0].text, item.content + "\n乙")
        self.assertEqual(inbox.pending[item.key].text, "丙")
        timer = inbox.pending[item.key].timer
        await inbox.close()
        self.assertTrue(timer.cancelled())
        self.assertFalse(inbox.pending)

    async def test_reference_rejection_retries_plain_once_and_expired_stops(self):
        from botpy.errors import ForbiddenError

        msg = SimpleNamespace(id="original", author=SimpleNamespace(user_openid="owner"),
                              reply=AsyncMock(return_value={"id": "sent"}))
        http = SimpleNamespace(request=AsyncMock(side_effect=ForbiddenError("access denied")))
        ack = await send_text(msg, "正文", sequence=2, http=http, reply_to_idx="idx==")
        self.assertEqual(ack.content, "正文")
        self.assertEqual(http.request.await_args.kwargs["json"]["message_reference"], {"message_id": "idx=="})
        msg.reply.assert_awaited_once_with(content="正文", msg_seq=2)
        msg.reply = AsyncMock(return_value={"code": 40034005, "message": "msg_id已过期"})
        self.assertIsNone(await send_text(msg, "正文"))
        self.assertEqual(msg.reply.await_count, 1)

    def test_short_lead_does_not_force_ellipsis_with_room_left(self):
        body = "哈" * 550 + "。" + "好" * 1290 + "真正结尾"
        parts = prepare_qq_bubbles(["收到", "听我说", body], scope_type="private", reserved=1, has_sticker=True)
        self.assertEqual(len(parts), 2)
        self.assertTrue(parts[-1].endswith("真正结尾"))
        self.assertTrue(all(len(p) <= 1000 for p in parts))


if __name__ == "__main__":
    unittest.main()
