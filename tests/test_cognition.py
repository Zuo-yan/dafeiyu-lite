"""认知档案与手账，用临时库和离线模型验证。"""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.integrations.base import IntegrationContext
from dafeiyu_lite.runtime_hub import RuntimeHub

PRIVATE = "private:owner"
ENTRY = dict(bond_title="茶点搭档", mood="开心", mood_note="刚泡好一壶茶",
             summary="我记得主人偏爱桂花茶。", tags=["茶友", "爱桂花"])


def result(obj=ENTRY):
    return json.dumps(obj, ensure_ascii=False), "offline", 0, {}


class CognitionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"QQ_OWNER_PRIVATE_OPENID": "owner", "QQ_GROUP_OPENID": "group"}))
        cfg = AppConfig(runtime_dir=root, db_path=root / "test.db", settings_path=root / "settings.json",
                        stickers_manifest_path=root / "none", embedding_enabled=False, decision_enabled=False,
                        memory_auto_backup_enabled=False)
        self.hub = RuntimeHub(cfg, load_persisted=False)
        self.cog = self.hub.cognition
        self.db = self.hub.store
        self.model = self.hub.backend.complete_text = AsyncMock(return_value=result())
        self.addAsyncCleanup(self.hub.close)

    def say(self, text, sender="owner", role="user", **kw):
        self.db.append_turn(PRIVATE, role=role, sender_id=sender, content=text, **kw)

    def impression(self):
        return self.cog.get_profile()["impression"]

    async def test_only_bound_owner_and_actual_counts(self):
        self.say("我喜欢桂花茶")
        self.say("助手猜测", role="assistant", sender="dafeiyu")
        self.say("异账号话题", sender="other")
        self.say("网页留言", sender="webui_owner")
        self.say("引述第三人", reply_to_msg_id="ref")
        self.say("图片转写", image_note="pic")
        self.say("不要记住青桔")
        self.say("拒绝回忆", exclude_recall=True)
        self.db.add_memory(PRIVATE, "过期短期偏好", expires_at=time.time() - 30)
        self.db.add_memory(PRIVATE, "主人喜欢茶点", pinned=True)
        self.db.add_memory("group:group", "群聊发言")
        self.db.add_memory("private:sandbox", "沙箱内容")
        with patch.dict(os.environ, {"QQ_OWNER_PRIVATE_OPENID": ""}):
            with self.assertRaisesRegex(ValueError, "暂无"):
                await self.hub.refresh_cognition_impression()
            self.model.assert_not_called()
        await self.hub.refresh_cognition_impression()
        prompt = self.model.call_args.kwargs["prompt_text"].split("素材：")[-1]
        self.assertIn("喜欢桂花茶", prompt)
        self.assertIn("主人喜欢茶点", prompt)
        for text in ("助手猜测", "异账号", "网页留言", "引述第三人", "图片转写", "青桔",
                     "拒绝回忆", "过期短期偏好", "群聊发言", "沙箱内容"):
            self.assertNotIn(text, prompt)
        self.assertEqual(self.impression()["source_turn_count"], 1)
        self.assertEqual(self.impression()["source_memory_count"], 1)

    async def test_sampling_keeps_recent_details_with_many_older_facts(self):
        self.db.add_memory(PRIVATE, "常驻约定", pinned=True)
        for i in range(50):
            self.db.add_memory(PRIVATE, f"旧爱好{i}", importance=9)
            self.say(f"我正在练习画第{i}张水彩画")
        self.db.add_memory(PRIVATE, "最近在试桂花茶", tier=3, importance=1)
        snap = (await self.hub.refresh_cognition_impression())["snapshot"]
        prompt = self.model.call_args.kwargs["prompt_text"]
        self.assertIn("常驻约定", prompt)
        self.assertIn("最近在试桂花茶", prompt)
        self.assertEqual(snap["memory_stats"]["recent_turns"], 12)
        self.assertEqual(self.impression()["source_turn_count"], 12)
        self.assertEqual(self.impression()["source_memory_count"], 24)

    async def test_bad_response_and_disk_failure_preserve_whole_journal(self):
        self.say("我喜欢桂花茶")
        await self.hub.refresh_cognition_impression()
        old = self.impression()
        for bad in ({}, {**ENTRY, "summary": []}, {**ENTRY, "tags": [None]},
                    {**ENTRY, "summary": "我住在小区九号"}):
            self.model.return_value = result(bad)
            with self.assertRaises(ValueError):
                await self.hub.refresh_cognition_impression()
            self.assertEqual(self.impression(), old)
        self.model.return_value = result()
        with patch.object(self.cog, "_save", side_effect=OSError), self.assertRaises(OSError):
            await self.hub.refresh_cognition_impression()
        self.assertEqual(self.impression(), old)

    async def test_no_duplicate_generation_or_stale_commit(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def delayed(**kw):
            entered.set()
            await release.wait()
            return result()

        self.say("我喜欢桂花茶")
        self.model.side_effect = delayed
        pending = asyncio.create_task(self.hub.refresh_cognition_impression())
        await asyncio.wait_for(entered.wait(), 2)
        with self.assertRaisesRegex(ValueError, "正在生成"):
            await self.hub.refresh_cognition_impression()
        await self.hub.update_cognition_profile({"impression": {"locked": True, "manual_note": "改喝绿茶"}})
        release.set()
        with self.assertRaisesRegex(ValueError, "已变化"):
            await pending
        self.assertTrue(self.impression()["locked"])
        self.assertEqual(self.impression()["manual_note"], "改喝绿茶")
        self.assertEqual(self.impression()["updated_at"], 0)
        self.model.assert_awaited_once()

    async def test_auto_refresh_cooldown_lock_skip_and_manual_retry(self):
        now = time.time()
        self.say("我喜欢桂花茶")
        self.model.return_value = result({})
        with self.assertLogs("dafeiyu_lite.runtime_hub", level="WARNING"):
            await self.hub._maybe_refresh_impression(now)
        await self.hub._maybe_refresh_impression(now + 120)
        self.model.assert_awaited_once()
        self.model.return_value = result()
        await self.hub.refresh_cognition_impression()
        due = now + 73 * 3600
        await self.hub._maybe_refresh_impression(due)
        self.assertEqual(self.model.await_count, 2)
        self.say("现在习惯喝绿茶了")
        self.cog.update_profile({"impression": {"locked": True}})
        await self.hub._maybe_refresh_impression(due)
        self.cog.update_profile({"impression": {"locked": False, "auto_refresh_hours": 0}})
        await self.hub._maybe_refresh_impression(due)
        self.assertEqual(self.model.await_count, 2)
        self.cog.update_profile({"impression": {"auto_refresh_hours": 24}})
        await self.hub._maybe_refresh_impression(due)
        self.assertEqual(self.model.await_count, 3)

    async def test_optional_private_note_rechecks_sources_and_binding(self):
        mid = self.db.add_memory(PRIVATE, "喜欢桂花茶")
        self.say("我每天喝茶")
        await self.hub.refresh_cognition_impression()

        def note(scope="private", owner=True):
            return self.hub._split_cognition_and_life_notes(scope_type=scope, is_owner=owner)[0]

        self.assertNotIn(ENTRY["summary"], note())
        self.cog.update_profile({"impression": {"inject_to_prompt": True}})
        self.say("今天去看了一场球赛")
        self.assertIn(ENTRY["summary"], note())
        self.assertNotIn(ENTRY["summary"], note("group"))
        self.assertNotIn(ENTRY["summary"], note(owner=False))
        with patch.dict(os.environ, {"QQ_OWNER_PRIVATE_OPENID": "other"}):
            self.assertNotIn(ENTRY["summary"], note())
        self.db.archive_memory(PRIVATE, mid)
        self.assertNotIn(ENTRY["summary"], note())
        await self.hub.refresh_cognition_impression()
        self.assertIn(ENTRY["summary"], note())
        self.db.clear_turns(PRIVATE)
        self.assertNotIn(ENTRY["summary"], note())

    async def test_address_changes_invalidate_coords_and_reject_stale_geocoding(self):
        self.cog.apply_geocoded_owner_location({"lat": 20, "lon": 110, "formatted_address": "旧门牌"},
                                                detail_address="旧小区", region_value="CN|示例省|示例市|东区")
        self.assertEqual(self.hub._prompt_location("group"), "示例省·示例市")
        original = self.cog.get_profile()
        with self.assertRaises(ValueError):
            self.cog.update_profile({"owner": {"lat": float("nan"), "nickname": "无效修改"}})
        self.assertEqual(self.cog.get_profile(), original)

        async def slow(*args, **kwargs):
            self.cog.update_profile({"owner": {"detail_address": "新小区"}})
            return {"lat": 11, "lon": 22}

        self.cog.maps.geocode = slow
        with self.assertRaisesRegex(ValueError, "重新解析"):
            await self.hub.geocode_owner_address("旧小区")
        self.assertIsNone(self.cog.get_user_coords_for_weather())
        owner = self.cog.get_profile()["owner"]
        self.assertEqual(owner["detail_address"], "新小区")
        self.assertFalse(owner["formatted_address"])
        self.assertIsNone(owner["gcj_lat"])

    async def test_hidden_location_blocks_weather_fallback_but_keeps_public_query(self):
        self.cog.update_profile({"owner": {"group_location_visibility": "hidden"}})
        mgr = self.hub.integrations
        await mgr.install_catalog_plugin("weather")
        mgr.update_service("weather", config_updates={"enabled": True, "allow_in_group": True,
                                                      "city": "__sync_spacetime__"})
        svc = mgr._services["weather"]
        svc.get_cached_ambient = lambda cfg: "私密地点天气"
        svc.fetch_city_weather = AsyncMock(return_value=({}, "杭州天气"))
        ctx = IntegrationContext("group", "group:group", True)
        ambient, guide = await mgr.build_prompt_context(ctx, "天气")
        self.assertNotIn("私密地点", ambient)
        self.assertIn("query_city", guide)
        for city in ("", "__host_coords__:test", "__sync_spacetime__"):
            res = await mgr.execute_op(dict(service="weather", action="query_city", params={"city": city}), ctx)
            self.assertFalse(res.ok)
        svc.fetch_city_weather.assert_not_called()
        res = await mgr.execute_op(dict(service="weather", action="query_city", params={"city": "杭州"}), ctx)
        self.assertTrue(res.ok)

    async def test_archive_during_generation_does_not_resurrect_old_fact(self):
        mid = self.db.add_memory(PRIVATE, "主人喜欢桂花茶")

        async def archive_during_request(**kw):
            self.db.archive_memory(PRIVATE, mid)
            return result()

        self.model.side_effect = archive_during_request
        with self.assertRaisesRegex(ValueError, "已变化"):
            await self.hub.refresh_cognition_impression()
        self.assertEqual(self.impression()["updated_at"], 0)
        self.assertNotIn("桂花茶", self.impression()["summary"])

    async def test_saving_impression_does_not_change_weather_or_location(self):
        mgr = self.hub.integrations
        await mgr.install_catalog_plugin("weather")
        mgr.update_service("weather", config_updates={"enabled": True, "city": "杭州"})
        svc = mgr._services["weather"]
        svc.refresh_cache = AsyncMock()
        original = self.cog.get_profile()["owner"]
        await self.hub.update_cognition_profile({"impression": {"manual_note": "爱喝桂花茶"}})
        self.assertEqual(self.cog.get_profile()["owner"], original)
        self.assertEqual(mgr.get_config("weather")["city"], "杭州")
        svc.refresh_cache.assert_not_called()
