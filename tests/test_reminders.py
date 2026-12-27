"""仅使用虚构主人、可控的当地时间和临时 SQLite，不接入 QQ 或模型。"""
from datetime import datetime, timedelta
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from dafeiyu_lite.reminders import Reminders
from dafeiyu_lite.reminder_text import command, new_request, next_occurrence
from dafeiyu_lite.storage import LiteStore

OWNER = "private:fixture"
TZ = ZoneInfo("Asia/Shanghai")
NOW = datetime(2026, 12, 25, 7, 50, tzinfo=TZ)


class ReminderText(unittest.TestCase):
    def test_natural_dates_and_intent(self):
        cases = {
            "十分钟后提醒我喝水": ("12-25 08:00", "once"),
            "提醒我半小时后喝水": ("12-25 08:20", "once"),
            "一个半小时后，提醒我喝水": ("12-25 09:20", "once"),
            "请帮我在明早八点提醒我喝水": ("12-26 08:00", "once"),
            "后天中午十一点半提醒我喝水": ("12-27 11:30", "once"),
            "提醒我下午三点一刻喝水": ("12-25 15:15", "once"),
            "明天早上８：０５提醒我喝水": ("12-26 08:05", "once"),
            "设置提醒 2027-01-05 18:05 喝水": ("01-05 18:05", "once"),
            "12月26日夜里九点提醒我喝水": ("12-26 21:00", "once"),
            "7点提醒我喝水": ("12-26 07:00", "once"),
            "周五六点提醒我喝水": ("01-01 06:00", "once"),
            "下周三下午两点提醒我喝水": ("12-30 14:00", "once"),
            "工作日七点提醒我喝水": ("12-28 07:00", "weekdays"),
            "每天七点提醒我喝水": ("12-26 07:00", "daily"),
            "每周三晚上七点提醒我喝水": ("12-30 19:00", "weekly"),
        }
        for text, expected in cases.items():
            with self.subTest(text):
                plan = new_request(command(text), NOW)
                self.assertEqual((plan.when.strftime("%m-%d %H:%M"), plan.repeat), expected)
                self.assertEqual(plan.content, "喝水")
        self.assertEqual(command("明晚7点问问我面试怎么样")["kind"], "care")
        self.assertEqual(command("明天八点叫醒我")["body"], "起床")
        self.assertEqual(command("提醒列表 2")["page"], 2)

    def test_ambiguous_quoted_and_sensitive(self):
        for text in ("他说十分钟后提醒我喝水", "如果明天八点提醒我喝水", "她说取消提醒 1", "不用提醒我了",
                     "翻译「提醒我半小时后吃饭」", "问问我今天吃了什么", "叫我小岚"):
            self.assertIsNone(command(text), text)
        for text in ("明天提醒我喝水", "今天7点提醒我喝水", "2027-02-29 09:00提醒我喝水",
                     "25:00提醒我吃饭", "提醒我下午三点左右看书", "明天8点如果有空提醒我喝水", "明早八点提醒我喝水吗", "明早八点散步提醒我",
                     "半小时后提醒我密码 1234", "1分钟后提醒我别记这个", "提醒我零分钟后写作业",
                     "十分钟后提醒我", "提醒我8点看 https://example.com", "明天8点提醒我交钱，验证码123456"):
            with self.subTest(text):
                with self.assertRaises(ValueError):
                    new_request(command(text), NOW)

    def test_dst_is_not_server_time_or_86400_seconds(self):
        tz = ZoneInfo("America/Los_Angeles")
        now = datetime(2026, 3, 7, 23, 30, tzinfo=tz)
        with self.assertRaises(ValueError):
            new_request(command("明天凌晨两点半提醒我看花"), now)
        gap = new_request(command("3小时后提醒我看花"), now)
        self.assertEqual((gap.when.hour, gap.when.minute), (3, 30))
        anchor = datetime(2026, 3, 7, 2, 30, tzinfo=tz)
        self.assertEqual(next_occurrence(anchor, "daily", now.timestamp()).day, 9)
        first = datetime(2026, 11, 1, 1, 30, tzinfo=tz)
        self.assertEqual(next_occurrence(first, "daily", first.timestamp()).day, 2)


class Queue(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, QQ_OWNER_PRIVATE_OPENID="fixture", QQ_PROACTIVE_AUTHORIZED=""))
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "fixture.db"
        self.r = Reminders(LiteStore(self.path))
        self.due = NOW + timedelta(minutes=10)

    def add(self, text="十分钟后提醒我给绿萝浇水", now=NOW):
        return self.r.change(command(text), now, chat_scope=OWNER)

    def settings(self, care=False, push=False, now=NOW):
        self.r.change(dict(op="options", care_enabled=care, push_enabled=push,
                           revision=self.r.snapshot(now)["revision"]), now)

    def task(self, now=NOW):
        return self.r.snapshot(now)["tasks"][0]

    def test_only_current_owner_can_view_or_mutate(self):
        old = self.r.snapshot(NOW)["revision"]
        self.add()
        stale = dict(op="delete", id=1, revision=old)
        with self.assertRaises(ValueError):
            self.r.change(stale, NOW)
        fresh = {**stale, "revision": self.r.snapshot(NOW)["revision"]}
        with patch.dict(os.environ, QQ_OWNER_PRIVATE_OPENID="other"):
            self.assertNotIn("绿萝", str(self.r.snapshot(self.due)))
            self.assertIsNone(self.r.claim(OWNER, self.due, proactive=False))
            with self.assertRaises(ValueError):
                self.r.change(fresh, NOW)
            with self.assertRaises(ValueError):
                self.add()
        with patch.dict(os.environ, QQ_OWNER_PRIVATE_OPENID=""):
            self.assertEqual(self.r.snapshot(self.due), {"bound": False})
        self.r.change(fresh, NOW)
        self.assertEqual(self.r.snapshot(NOW)["tasks"], [])

    def test_restart_lease_rejection_and_confirmed_snooze(self):
        self.add()
        self.assertIn("已经有", self.add())
        self.assertFalse(self.r.claim(OWNER, NOW, proactive=False))
        self.assertFalse(self.r.claim(OWNER, self.due, proactive=True))
        first = self.r.claim(OWNER, self.due, proactive=False)
        self.assertIn("绿萝", first.text)
        self.r = Reminders(LiteStore(self.path))
        self.assertFalse(self.r.claim(OWNER, self.due, proactive=False))
        with self.assertRaises(ValueError):
            self.add("取消提醒 1", self.due)
        later = self.due + timedelta(minutes=2)
        second = self.r.claim(OWNER, later, proactive=False)
        self.r.finish(OWNER, first, later, confirmed=True)
        self.assertTrue(self.task(later)["busy"])
        self.r.finish(OWNER, second, later, confirmed=False)
        retry = self.r.claim(OWNER, later, proactive=False)
        self.r.finish(OWNER, retry, later, confirmed=True)
        self.assertEqual(self.task(later)["state"], "notified")
        self.assertIsNone(self.r.claim(OWNER, later, proactive=False))
        self.add("推迟提醒 1 15分钟", later)
        self.assertTrue(self.task(later)["due"].endswith("08:17"))
        self.add("完成提醒 1", later)
        self.assertEqual(self.task(later)["state"], "done")
        self.assertIsNone(self.r.claim(OWNER, later + timedelta(days=1), proactive=False))

    def test_recurrence_snooze_skip_edit_missed_days_and_cancel(self):
        self.add("工作日早上八点提醒我打卡")
        self.add("稍后提醒 1 10分钟")
        self.assertTrue(self.task()["due"].endswith("08:10"))
        self.assertIsNone(self.r.claim(OWNER, self.due, proactive=False))
        later = NOW + timedelta(days=9)
        batch = self.r.claim(OWNER, later, proactive=False)
        self.assertEqual(batch.text.count("打卡"), 1)
        self.r.finish(OWNER, batch, later, confirmed=True)
        self.assertEqual(self.task(later)["due"], "2027-01-04 08:00")
        self.add("跳过提醒 1", later)
        self.assertEqual(self.task(later)["due"], "2027-01-05 08:00")
        self.add("修改提醒 1 每周一下午三点带伞", later)
        self.assertEqual(self.task(later)["due"], "2027-01-04 15:00")
        self.assertIn("带伞", self.r.list_text(later))
        self.add("取消提醒 1", later)
        self.assertFalse(self.r.claim(OWNER, later + timedelta(days=30), proactive=False))

    def test_opt_in_and_one_proactive_attempt_per_occurrence(self):
        self.add()
        with self.assertRaises(ValueError):
            self.settings(push=True)
        with patch.dict(os.environ, QQ_PROACTIVE_AUTHORIZED="1"):
            self.assertIsNone(self.r.claim(OWNER, self.due, proactive=True))
            self.settings(push=True)
            first = self.r.claim(OWNER, self.due, proactive=True)
            self.assertFalse(self.r.claim(OWNER, self.due, proactive=False))
            self.r.finish(OWNER, first, self.due, confirmed=False)
            self.r = Reminders(LiteStore(self.path))
            later = self.due + timedelta(hours=2)
            self.assertFalse(self.r.claim(OWNER, later, proactive=True))
            self.assertTrue(self.task(later)["attempted"])
            passive = self.r.claim(OWNER, later, proactive=False)
            self.r.finish(OWNER, passive, later, confirmed=True)
            self.assertEqual(self.task(later)["via"], "reply")

    def test_automatic_care_opt_in_quiet_hours_and_expiry(self):
        obs = self.r.observe
        obs(OWNER, "我今天加班好累", NOW)
        self.assertFalse(self.r.snapshot(NOW)["tasks"])
        self.settings(care=True)
        for t in ("我同事明天有面试", "我明天有面试吗", "我明天有面试，别记", "我没有觉得累"):
            obs(OWNER, t, NOW)
        obs("group:another", "我今天好累", NOW)
        self.assertFalse(self.r.snapshot(NOW)["tasks"])
        obs(OWNER, "我明天有面试，有点紧张", NOW)
        obs(OWNER, "我今天加班好累", NOW)
        self.assertEqual(len(self.r.snapshot(NOW)["tasks"]), 1)
        self.assertEqual(self.task()["due"], "2026-12-26 18:30")
        self.assertNotIn("有点紧张", str(self.task()))
        quiet = NOW.replace(hour=23) + timedelta(days=1)
        self.assertFalse(self.r.claim(OWNER, quiet, proactive=False))
        obs(OWNER, "面试已经结束了", quiet)
        self.assertFalse(self.r.snapshot(quiet)["tasks"])
        obs(OWNER, "今天好累", quiet)
        self.assertIn("休息", self.task(quiet)["content"])
        self.settings(care=False, now=quiet)
        self.assertEqual(self.r.snapshot(quiet)["tasks"], [])
        follow = quiet + timedelta(days=1)
        self.settings(care=True, now=follow)
        obs(OWNER, "今天好累", follow)
        self.assertFalse(self.r.claim(OWNER, follow + timedelta(days=4), proactive=False))
        self.assertFalse(self.r.snapshot(follow + timedelta(days=4))["tasks"])
