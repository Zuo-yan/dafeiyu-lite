"""离线插件目录、加载失败恢复与在途回调隔离。"""

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from dafeiyu_lite.integrations.base import ActionSpec, IntegrationContext
from dafeiyu_lite.integrations.manager import IntegrationManager
from dafeiyu_lite.integrations.plugins import PluginError, validate_remote_plugin_url

ROOT = Path(__file__).resolve().parents[1]
SOURCE = """from __future__ import annotations
from dataclasses import dataclass
from dafeiyu_lite.integrations.base import BaseIntegration

@dataclass
class State:
    label: str = 'test'

class Demo(BaseIntegration):
    service_id = "demo"
    display_name = "演示"
    async def execute_action(self, *args):
        pass
    async def test_connection(self, *args):
        return {"ok": True}
"""


def package(source=SOURCE, version="1.0.0"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("demo/plugin.json", json.dumps(
            {"plugin_id": "demo", "display_name": "test", "version": version}))
        archive.writestr("demo/plugin.py", source)
    return data.getvalue()


class ExtensionLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.manager = IntegrationManager(self.root / "cfg.json", self.root / "secrets.json",
                                          extensions_local_dir=ROOT / "extensions", catalog_url="")

    async def test_bundled_catalog_installs_and_reloads_offline(self):
        mgr = self.manager
        catalog = await mgr.fetch_catalog()
        self.assertEqual(catalog["source"], "local")
        ids = [p["plugin_id"] for p in catalog["plugins"] if p["status"] == "available"]
        self.assertNotIn("repo_auto_updater", ids)
        self.assertTrue({"weather", "bilibili", "spotify", "steam", "x_watcher", "wiki_moegirl"} <= set(ids))
        with patch("dafeiyu_lite.integrations.plugins._download_bytes_limited", side_effect=AssertionError()):
            for pid in ids:
                self.assertTrue((await mgr.install_catalog_plugin(pid))["item"]["enabled"])
        self.assertEqual(sorted(mgr.reload_installed_plugins()), sorted(ids))
        with self.assertRaisesRegex(ValueError, "专用凭据"):
            mgr.update_service("steam", config_updates={"api_key": "fixture"})
        self.assertNotIn("api_key", mgr.get_service_summary("steam")["config"])
        mgr.update_service("weather", config_updates={"enabled": False})
        with self.assertRaisesRegex(PluginError, "目录已变化"):
            await mgr.install_catalog_plugin("weather", expected_version="999.0")
        self.assertFalse((await mgr.install_catalog_plugin("weather"))["item"]["enabled"])
        path = mgr.plugins_dir / "weather" / "plugin.json"
        info = json.loads(path.read_text())
        info["version"] = "999.0"
        path.write_text(json.dumps(info))
        with self.assertRaisesRegex(PluginError, "降级"):
            await mgr.install_catalog_plugin("weather")

    async def test_broken_upgrade_keeps_working_plugin_when_catalog_offline(self):
        mgr = self.manager
        mgr.plugin_store.extensions_local_dir = self.root / "absent"
        result = await mgr.install_zip_plugin(package())
        self.assertIsNone(result["catalog"])
        demo = mgr.get_service_entry("demo")[0]
        with self.assertRaises(SyntaxError):
            await mgr.install_zip_plugin(package("def broken(", "2.0.0"))
        self.assertIs(mgr.get_service_entry("demo")[0], demo)
        self.assertEqual(mgr.reload_installed_plugins(), ["demo"])
        self.assertEqual(mgr.get_service_summary("demo")["plugin_version"], "1.0.0")
        self.assertEqual((await mgr.uninstall_plugin("demo"))["summary"]["installed_count"], 0)

    async def test_inflight_callbacks_after_uninstall(self):
        mgr = self.manager
        await mgr.install_zip_plugin(package())
        demo = mgr.get_service_entry("demo")[0]

        async def poll(key, config, save):
            await mgr.uninstall_plugin("demo")
            save({"sample": "late"})
            return {"status": "confirmed"}

        demo.poll_qr_login = poll
        with self.assertRaisesRegex(ValueError, "重新扫码"):
            await mgr.poll_qr_login("demo", "offline")
        self.assertFalse(mgr.secret_store.get_service("demo"))
        await mgr.install_zip_plugin(package())
        demo = mgr.get_service_entry("demo")[0]

        async def refresh(config, secrets):
            await mgr.uninstall_plugin("demo")
            return "stale"

        demo.refresh_cache = refresh
        self.assertEqual(await mgr.refresh_ambient_caches(), {})

    def test_permissions_and_download_policy(self):
        ctx = IntegrationContext("group", "group:sample", False)
        self.assertFalse(self.manager._can_use_action(ActionSpec("foo", "test", "unknown"), {"enabled": True}, ctx))
        for url in ("https://127.0.0.1/a", "https://localhost./a", "https://[::1]/a", "http://example.com/a"):
            with self.assertRaises(PluginError):
                validate_remote_plugin_url(url)
        self.assertEqual(validate_remote_plugin_url("https://example.com/a"), "https://example.com/a")
