"""QQ 原生表情解码与聊天记录引用元数据单测。"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.qq_faces import decode_face_ext_text, decode_qq_faces_to_text
from dafeiyu_lite.qq_inbox import event_text
from dafeiyu_lite.qq_media import extract_media_and_ref
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.webui import WebUIServer

REPO_ROOT = Path(__file__).resolve().parent.parent


class QqFacesUnitTests(unittest.TestCase):
    def test_decode_real_qq_face_tag_and_fallbacks(self) -> None:
        raw = '自己归类的，自己擦屁股了，可还行<faceType=1,faceId="264",ext="eyJ0ZXh0Ijoi5o2C6IS4In0=">'
        self.assertEqual(decode_qq_faces_to_text(raw), "自己归类的，自己擦屁股了，可还行[捂脸]")

        # 官方 ext 带前导斜杠或方括号时自动清洗
        ext_slash = base64.b64encode(json.dumps({"text": "/摸鱼"}).encode("utf-8")).decode("ascii")
        self.assertEqual(decode_face_ext_text(ext_slash), "摸鱼")
        self.assertEqual(
            decode_qq_faces_to_text(f'上班<faceType=1,faceId="285",ext="{ext_slash}">'),
            "上班[摸鱼]",
        )

        # ext 缺失或损坏时回退内置 faceId 映射表
        self.assertEqual(decode_qq_faces_to_text('哈哈<faceType=1,faceId="182",ext="!!!bad!!!">'), "哈哈[笑哭]")
        # 未知 faceId 保留编号
        self.assertEqual(decode_qq_faces_to_text('<faceType=1,faceId="99999">'), "[QQ表情#99999]")
        # 商城/超级大表情（faceType=4, faceId=""）优先读 ext
        ext_big = base64.b64encode(json.dumps({"text": "[超级大笑]"}).encode("utf-8")).decode("ascii")
        self.assertEqual(
            decode_qq_faces_to_text(f'<faceType=4,faceId="",ext="{ext_big}">'),
            "[超级大笑]",
        )

    def test_event_text_and_ref_decode_qq_faces(self) -> None:
        text, kind = event_text(
            {
                "content": '可还行<faceType=1,faceId="264",ext="eyJ0ZXh0Ijoi5o2C6IS4In0=">',
                "message_type": 0,
            },
            has_images=False,
        )
        self.assertEqual(kind, "text")
        self.assertEqual(text, "可还行[捂脸]")

        _, quoted, ref_id, ref_text = extract_media_and_ref(
            {
                "message_type": 103,
                "message_scene": {"ext": ["ref_msg_idx=REF_001"]},
                "msg_elements": [
                    {
                        "msg_idx": "REF_001",
                        "content": '战地6真香<faceType=1,faceId="179",ext="eyJ0ZXh0IjoiZG9nZSJ9">',
                    }
                ],
            }
        )
        self.assertTrue(quoted)
        self.assertEqual(ref_id, "REF_001")
        self.assertEqual(ref_text, "战地6真香[doge]")


class ChatHistoryQuoteApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = AppConfig(
            runtime_dir=self.root,
            db_path=self.root / "test.db",
            settings_path=self.root / "settings.json",
            stickers_dir=self.root / "empty",
            stickers_manifest_path=self.root / "empty.json",
            embedding_enabled=False,
            decision_enabled=False,
            extensions_local_dir=REPO_ROOT / "extensions",
            plugins_dir=self.root / "plugins",
            extensions_catalog_url="",
        )
        self.hub = RuntimeHub(self.config, load_persisted=False)
        self.addAsyncCleanup(self.hub.close)

    async def test_turns_and_history_include_resolved_reply_to_for_both_roles(self) -> None:
        scope = "private:OWNER_TEST"
        self.hub.store.append_turn(
            scope,
            role="user",
            sender_id="OWNER_TEST",
            sender_label="主人",
            msg_id="MSG_1",
            message_refs=(("MSG_1", "战地6现在49块5", ""), ("IDX_1", "战地6现在49块5", "")),
            content="战地6现在49块5",
        )
        self.hub.record_qq_delivery(
            scope,
            content="专门精准点名回你那句战地6嘛～",
            sticker="",
            refs=(("BOT_1", "专门精准点名回你那句战地6嘛～", ""),),
            reply_to_msg_id="IDX_1",
            exclude_recall=False,
            reset_window=False,
        )
        self.hub.store.append_turn(
            scope,
            role="user",
            sender_id="OWNER_TEST",
            sender_label="主人",
            msg_id="MSG_2",
            reply_to_msg_id="BOT_1",
            content='可还行<faceType=1,faceId="264",ext="eyJ0ZXh0Ijoi5o2C6IS4In0=">',
        )

        async with TestClient(TestServer(WebUIServer(self.hub).app)) as client:
            turns_data = await (await client.get(f"/api/turns?scope={scope}&limit=10")).json()
            items = turns_data["items"]
            self.assertEqual(len(items), 3)

            # 助手带引用回复能解析到主人的原话与 turn_id
            bot_turn = items[1]
            self.assertEqual(bot_turn["role"], "assistant")
            self.assertIsNotNone(bot_turn["reply_to"])
            self.assertEqual(bot_turn["reply_to"]["sender_label"], "主人")
            self.assertEqual(bot_turn["reply_to"]["content"], "战地6现在49块5")
            self.assertEqual(bot_turn["reply_to"]["turn_id"], items[0]["id"])

            # 主人引用助手回复也能解析到助手的 turn_id
            user_reply = items[2]
            self.assertIsNotNone(user_reply["reply_to"])
            self.assertEqual(user_reply["reply_to"]["sender_label"], "大肥鱼")
            self.assertEqual(user_reply["reply_to"]["turn_id"], bot_turn["id"])

            # 历史记录分页接口同样返回 reply_to
            hist_data = await (await client.get(f"/api/turns/history?scope={scope}&limit=10")).json()
            self.assertEqual(len(hist_data["items"]), 3)
            self.assertEqual(hist_data["items"][0]["reply_to"]["turn_id"], bot_turn["id"])
            self.assertEqual(hist_data["items"][1]["reply_to"]["content"], "战地6现在49块5")


if __name__ == "__main__":
    unittest.main()
