"""Unit and HTTP API tests for the 2027 New Year easter egg."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from dafeiyu_lite import new_year
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.webui import ASSETS_DIR, WebUIServer


class NewYearTests(unittest.TestCase):
    def test_shanghai_calendar(self) -> None:
        for stamp, expected in (
            ("2026-12-31T15:59:59+00:00", False),
            ("2026-12-31T16:00:00+00:00", True),
            ("2027-06-15T12:00:00+08:00", True),
            ("2027-12-31T15:59:59+00:00", True),
            ("2027-12-31T16:00:00+00:00", False),
        ):
            self.assertEqual(new_year.eligible(datetime.fromisoformat(stamp)), expected)

    def test_pending_and_atomic_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "nested-runtime"
            with patch.object(new_year, "eligible", return_value=False):
                self.assertFalse(new_year.pending(folder))
                self.assertFalse(new_year.claim(folder))
                self.assertFalse(folder.exists())

            with patch.object(new_year, "eligible", return_value=True):
                self.assertTrue(new_year.pending(folder))
                with ThreadPoolExecutor(max_workers=8) as pool:
                    results = list(pool.map(new_year.claim, [folder] * 16))
                self.assertEqual(sum(results), 1)
                self.assertTrue((folder / new_year.SEEN_FILENAME).is_file())
                self.assertFalse(new_year.pending(folder))
                self.assertFalse(new_year.claim(folder))

    def test_missing_runtime_dir_returns_false(self) -> None:
        with patch.object(new_year, "eligible", return_value=True):
            self.assertFalse(new_year.pending(None))
            self.assertFalse(new_year.claim(None))

        async def run() -> None:
            app = web.Application()
            new_year.register(app, None, ASSETS_DIR)
            async with TestClient(TestServer(app)) as client:
                with patch.object(new_year, "eligible", return_value=True):
                    resp = await client.post("/api/new-year/claim", headers={"X-New-Year": "2027"})
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(await resp.json(), {"claimed": False})

        asyncio.run(run())

    def test_register_endpoints_and_404_when_missing_audio(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                runtime = root / "runtime"
                assets = root / "assets"
                assets.mkdir()

                app = web.Application()
                new_year.register(app, runtime, assets)

                async with TestClient(TestServer(app)) as client:
                    # Missing header -> 400
                    res = await client.post("/api/new-year/claim")
                    self.assertEqual(res.status, 400)

                    # Missing soundtrack -> clean 404
                    res = await client.get("/api/new-year/music")
                    self.assertEqual(res.status, 404)

                    # Present soundtrack -> 200 + private cache
                    (assets / new_year.SOUNDTRACK_FILENAME).write_bytes(b"ID3fake-mp3")
                    res = await client.get("/api/new-year/music")
                    self.assertEqual(res.status, 200)
                    self.assertEqual(res.headers.get("Cache-Control"), "private, max-age=86400")
                    self.assertEqual(await res.read(), b"ID3fake-mp3")

                    # Claim succeeds once in 2027 with Cache-Control: no-store
                    with patch.object(new_year, "eligible", return_value=True):
                        r1 = await client.post("/api/new-year/claim", headers={"X-New-Year": "2027"})
                        self.assertEqual(r1.status, 200)
                        self.assertEqual(r1.headers.get("Cache-Control"), "no-store")
                        self.assertEqual(await r1.json(), {"claimed": True})

                        r2 = await client.post("/api/new-year/claim", headers={"X-New-Year": "2027"})
                        self.assertEqual(r2.status, 200)
                        self.assertEqual(await r2.json(), {"claimed": False})

        asyncio.run(run())

    def test_webui_status_and_assets_integration(self) -> None:
        async def run() -> None:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                persona = root / "persona_v2.md"
                src = AppConfig().persona_path
                if not src.is_file():
                    src = src.with_name(f"{src.stem}.example{src.suffix}")
                shutil.copy2(src, persona)
                cfg = AppConfig(
                    db_path=root / "db.sqlite3",
                    runtime_dir=root / "runtime",
                    settings_path=root / "runtime" / "settings.json",
                    persona_path=persona,
                    stickers_dir=root / "stickers",
                )
                hub = RuntimeHub(cfg)
                server = WebUIServer(hub)
                try:
                    async with TestClient(TestServer(server.app)) as client:
                        # Static lazy assets & bundled mp3 are served cleanly
                        for path in ("/assets/new_year.js", "/assets/new_year.css", "/api/new-year/music"):
                            resp = await client.get(path)
                            self.assertEqual(resp.status, 200, path)

                        # Status exposes new_year_2027=False outside 2027
                        with patch.object(new_year, "eligible", return_value=False):
                            st = await (await client.get("/api/status")).json()
                            self.assertFalse(st["new_year_2027"])

                        # Status flips from True to False once claimed in 2027
                        with patch.object(new_year, "eligible", return_value=True):
                            st1 = await (await client.get("/api/status")).json()
                            self.assertTrue(st1["new_year_2027"])

                            claim_resp = await client.post(
                                "/api/new-year/claim",
                                headers={"X-New-Year": "2027"},
                            )
                            self.assertEqual(await claim_resp.json(), {"claimed": True})

                            st2 = await (await client.get("/api/status")).json()
                            self.assertFalse(st2["new_year_2027"])
                finally:
                    await hub.close()

        asyncio.run(run())

    def test_index_is_lazy_and_csp_clean(self) -> None:
        index_html = (ASSETS_DIR / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("new_year.js", index_html)
        self.assertNotIn("new_year.css", index_html)
        self.assertIn('id="replay-new-year"', index_html)

        ny_js = (ASSETS_DIR / "new_year.js").read_text(encoding="utf-8")
        ny_css = (ASSETS_DIR / "new_year.css").read_text(encoding="utf-8")
        for text in (ny_js, ny_css):
            self.assertNotIn("onclick=", text)
            self.assertNotIn(".onclick", text)
            self.assertNotIn(".oninput", text)
            self.assertNotIn("blob:", text)
            self.assertNotIn("createObjectURL", text)
            self.assertNotIn("transition: all", text)
            self.assertNotIn("transition:all", text)
        self.assertNotIn("filter:blur", ny_css)
        self.assertNotIn("filter: blur", ny_css)


if __name__ == "__main__":
    unittest.main()
