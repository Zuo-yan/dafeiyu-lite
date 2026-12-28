"""表情语义、历史升级和同名上传的离线回归测试。"""
import array
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite.sticker_seed import seed_stickers_from_manifest
from dafeiyu_lite.storage import LiteStore
from dafeiyu_lite.webui import WebUIServer
from scripts.import_legacy_stickers import parse_desc_meta

MANIFEST = Path(__file__).resolve().parents[1] / "data/stickers_manifest.json"


class CatalogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.store = LiteStore(self.root / "test.db")

    def test_migrate_only_original_text_and_image(self):
        alias = "肥鱼无语"
        name = alias + ".gif"
        (self.root / name).write_bytes(b"custom image")
        sid = self.store.upsert_sticker(
            alias=alias, file_name=name, fmt="gif", enabled=False, tags="无语/吐槽",
            scene="遇到离谱操作吐槽时",
            description="大肥鱼专属｜蓝发鲸鱼娘半睁眼面无表情，配文无语｜标签：无语/吐槽；场景：遇到离谱操作吐槽时",
        )
        self.store.mark_sticker_used(alias)
        self.store.upsert_sticker_vector(sid, model="fixture", dim=2, content_hash="old",
                                         has_image=True, vec=array.array("f", [1, 0]))
        old = self.store.get_sticker_by_id(sid)
        def seed():
            return seed_stickers_from_manifest(self.store, self.root, MANIFEST)

        self.assertEqual(seed(), 0)
        self.assertEqual(old, self.store.get_sticker_by_id(sid))
        with patch("dafeiyu_lite.sticker_seed._matches_image", return_value=True):
            self.store.update_sticker(sid, tags="自定义")
            self.assertEqual(seed(), 0)
            self.assertEqual(self.store.get_sticker_by_id(sid).tags, "自定义")
            self.store.update_sticker(sid, tags=old.tags)
            self.store.upsert_sticker_vector(sid, model="fixture", dim=2, content_hash="old",
                                             has_image=True, vec=array.array("f", [1, 0]))
            self.assertEqual(seed(), 0)
            rec = self.store.get_sticker_by_id(sid)
            self.assertFalse(rec.enabled)
            self.assertEqual((rec.usage_count, rec.last_used_at), (1, old.last_used_at))
            self.assertIn("语塞", rec.tags)
            with closing(self.store._connect()) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM sticker_vectors").fetchone()[0], 0)
                self.assertIn("语塞", db.execute("SELECT tokens FROM stickers_fts").fetchone()[0])
            self.store.update_sticker(sid, alias="新别名")
            self.assertEqual(seed(), 0)
            self.assertIsNone(self.store.get_sticker_by_alias(alias))

    def test_semantic_hints_and_legacy_delimiters(self):
        for sep in ("｜", "|", "；", ";"):
            self.assertEqual(parse_desc_meta(f"描述｜标签：笑/开心{sep}场景：好消息"), ("笑/开心", "好消息"))
        for item in json.loads(MANIFEST.read_text(encoding="utf-8"))["stickers"]:
            self.store.upsert_sticker(**item)
        for hint, alias in [("做鬼脸", "肥鱼歪头"), ("哈哈哈", "肥鱼受伤"), ("玩具枪", "肥鱼团子"),
                            ("不准骗我", "肥鱼碰拳"), ("雪球砸脸", "肥鱼闭眼")]:
            self.assertEqual(self.store.resolve_sticker(hint).alias, alias)
        self.assertIsNone(self.store.resolve_sticker("闭眼休息"))
        self.assertEqual(self.store.resolve_sticker("肥鱼闭眼").alias, "肥鱼闭眼")


class StickerAPITests(unittest.IsolatedAsyncioTestCase):
    async def test_collision_and_description(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hub = SimpleNamespace(store=LiteStore(root / "test.db"), config=SimpleNamespace(stickers_dir=root),
                                  schedule_vector_sync=Mock())
            async with TestClient(TestServer(WebUIServer(hub).app)) as client:
                async def upload(name, data):
                    form = FormData()
                    form.add_field("file", data, filename="upload.jpg")
                    form.add_field("alias", name)
                    form.add_field("description", "原图说明")
                    return await client.post("/api/stickers", data=form)

                self.assertEqual((await upload("坏图", b"missing signature")).status, 400)
                original = b"GIF89afirst"
                first = (await (await upload("A/B", original)).json())["item"]
                self.assertEqual(first["description"], "原图说明")
                self.assertEqual((await upload("A/B", b"GIF89aduplicate")).status, 409)
                second = (await (await upload("A_B", b"GIF89asecond")).json())["item"]
                self.assertNotEqual(first["file_name"], second["file_name"])
                self.assertEqual((root / first["file_name"]).read_bytes(), original)
                url = f"/api/stickers/{second['id']}"
                self.assertEqual((await client.patch(url, json={"alias": "A/B"})).status, 409)
                changed = await client.patch(url, json={"description": "吐舌头"})
                self.assertEqual((await changed.json())["item"]["description"], "吐舌头")
                self.assertEqual((await client.delete(url)).status, 200)
                self.assertEqual((root / first["file_name"]).read_bytes(), original)
