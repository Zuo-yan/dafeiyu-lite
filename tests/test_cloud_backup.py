import asyncio
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.webui import WebUIServer


class CloudBackupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = AppConfig(runtime_dir=self.root, db_path=self.root / "db.sqlite3",
                             settings_path=self.root / "settings.json")
        self.hub = RuntimeHub(self.cfg, load_persisted=False)
        self.cloud = self.hub.cloud_backup
        self.conf = self.cloud.config_file
        self.conf.parent.mkdir()
        self.conf.write_text("[gdrive]\ntype = drive\n[onedrive]\ntype = onedrive\n")
        self.name = self.hub.create_memory_snapshot(kind="auto")["name"]

    @patch("shutil.which", return_value="/usr/bin/rclone")
    async def test_daily_opt_in_and_failure_isolation(self, _which):
        upload = AsyncMock(side_effect=[ValueError("上传失败"), None])
        with patch.object(self.cloud, "upload", upload):
            await self.hub.upload_daily_snapshot(self.name)
            upload.assert_not_called()
            self.hub.update_memory_backup_settings({"cloud_daily": {"gdrive": True, "onedrive": True}})
            self.cfg.memory_cloud_gdrive = False
            self.cfg.load_persisted_settings()
            await self.hub.upload_daily_snapshot(self.name)
            self.assertEqual([c.args[0] for c in upload.await_args_list], ["gdrive", "onedrive"])
            self.assertIn("失败", self.cloud.last["gdrive"])
            self.assertIn("成功", self.cloud.last["onedrive"])
            self.assertTrue(self.hub.memory_backup.safe_path(self.name).exists())

    @patch("shutil.which", return_value="/usr/bin/rclone")
    async def test_failed_save_does_not_enable_upload(self, _which):
        with patch.object(AppConfig, "save_persisted_settings", side_effect=OSError):
            with self.assertRaises(OSError):
                self.hub.update_memory_backup_settings({"cloud_daily": {"gdrive": True}})
        self.assertFalse(self.cfg.memory_cloud_gdrive)

    @patch("shutil.which", return_value="/usr/bin/rclone")
    async def test_rejected_requests(self, _which):
        self.conf.write_text("[gdrive]\ntype = local\n")
        with patch("asyncio.create_subprocess_exec") as spawn:
            with self.assertRaises(ValueError):
                self.hub.update_memory_backup_settings({"cloud_daily": {"gdrive": True}})
            with self.assertRaises(ValueError):
                await self.cloud.upload("gdrive", self.name)
            with self.assertRaises(ValueError):
                await self.cloud.upload("onedrive", "../settings.json")
            async with TestClient(TestServer(WebUIServer(self.hub).app)) as client:
                url = f"/api/memories/backups/{self.name}/cloud/"
                self.assertEqual((await client.post(url + "other", json={})).status, 400)
                self.assertEqual((await client.post(url + "onedrive")).status, 415)
            spawn.assert_not_called()

    @patch("shutil.which", return_value="/usr/bin/rclone")
    async def test_timeout_kills_child(self, _which):
        with patch("asyncio.create_subprocess_exec") as spawn:
            proc = spawn.return_value = Mock()
            proc.returncode = None
            proc.wait = AsyncMock(side_effect=[asyncio.TimeoutError(), -9])
            with self.assertRaisesRegex(ValueError, "超时"):
                await self.cloud.upload("onedrive", self.name)
            proc.kill.assert_called_once()
            self.assertEqual(proc.wait.await_count, 2)

    @unittest.skipUnless(shutil.which("rclone"), "optional rclone not installed")
    async def test_real_rclone_offline_roundtrip(self):
        # Redirect only the destination to local disk. No remote account is touched.
        real_spawn = asyncio.create_subprocess_exec
        async def local_copy(exe, command, dest, *args, **kwargs):
            self.assertNotIn("GEMINI_API_KEY", kwargs["env"])
            self.assertTrue(dest.startswith("gdrive:Dafeiyu/Memory/"))
            return await real_spawn(exe, command, str(self.root / "copy.gz"), *args, **kwargs)
        async with TestClient(TestServer(WebUIServer(self.hub).app)) as client:
            with patch.dict(os.environ, GEMINI_API_KEY="dummy"), patch("asyncio.create_subprocess_exec", local_copy):
                resp = await client.post(f"/api/memories/backups/{self.name}/cloud/gdrive", json={})
                self.assertEqual(resp.status, 200)
        self.assertEqual((self.root / "copy.gz").read_bytes(), self.hub.memory_backup.safe_path(self.name).read_bytes())
