"""离线私聊手账端到端检查。用临时 SQLite 和回环 HTTP，浏览器禁止访问外网。"""
import asyncio
import os
from pathlib import Path
import shutil
import sys
import tempfile
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.webui import WebUIServer


async def exercise(browser, server, hub, output=None):
    base = str(server.make_url("/"))
    page = await browser.new_page(reduced_motion="reduce", viewport={"width": 1440, "height": 930})
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.set_default_timeout(4000)

    async def local_only(route):
        if route.request.url.startswith(base):
            await route.continue_()
        else:
            await route.abort()

    await page.route("**/*", local_only)
    await page.goto(base + "#notebook")
    await page.wait_for_selector("#book-title")
    assert "想和你" in await page.inner_text("#book-title")
    await page.fill("#book-term", "充电")
    await page.fill("#book-meaning", "去公园散步")
    await page.click("#book-submit")
    await page.get_by_text("去公园散步", exact=True).wait_for()
    await page.locator("#book-words").get_by_text("修改", exact=True).first.click()
    await page.fill("#book-meaning", "在楼下散步")
    await page.click("#book-submit")
    await page.get_by_text("在楼下散步", exact=True).wait_for()
    assert "在楼下散步" in hub.notebook.vocabulary("private:fixture", "充电").note
    await page.fill("#book-term", "草稿不能丢")
    await page.click("#book-refresh")
    await page.wait_for_load_state("networkidle")
    assert await page.input_value("#book-term") == "草稿不能丢"
    await page.fill("#book-term", "")
    assert await page.locator("#book-lines .book-line").count() == 3
    await page.evaluate("document.querySelector('#book-meaning').blur()")
    for width in (1440, 1180, 1024, 901, 768, 390, 320):
        await page.set_viewport_size({"width": width, "height": 930})
        await page.evaluate("window.scrollTo(0, 0)")
        issues = await page.evaluate("""() => {
            const main = document.querySelector('#tab-notebook');
            const problems = [...main.querySelectorAll('*')].filter(e =>
                e.clientWidth && e.scrollWidth > e.clientWidth + 2 && getComputedStyle(e).overflowX === 'visible'
            ).map(e=>e.id || e.className);
            if (document.documentElement.scrollWidth > innerWidth + 2) problems.push('document');
            return problems;
        }""")
        assert not issues, (width, issues)
        if output and width in (1440, 390):
            await page.screenshot(path=str(output / f"notebook{width}.png"), full_page=True)
    await page.select_option("#book-kind", "phrase")
    assert not await page.is_visible("#book-meaning")
    await page.locator("#book-lines button").first.click()
    await page.click("#btn-confirm-ok")
    await page.wait_for_function("document.querySelectorAll('#book-lines .book-line').length===2")
    assert not errors, errors
    await page.close()


async def main(output=None):
    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"QQ_OWNER_PRIVATE_OPENID": "fixture", "PATH": os.environ["PATH"], "HOME": tmp}, clear=True):
        root = Path(tmp)
        hub = RuntimeHub(AppConfig(
            runtime_dir=root, db_path=root / "fixture.db", settings_path=root / "settings.json",
            stickers_manifest_path=root / "empty.json", stickers_dir=root / "stickers",
            extensions_local_dir=root / "extensions", embedding_enabled=False, decision_enabled=False,
        ), load_persisted=False)
        try:
            book = hub.notebook
            for kind, term, meaning in [("nickname", "小岚", ""), ("phrase", "稳稳拿下", ""), ("term", "小岛", "常去的图书馆")]:
                book.change(dict(op="save", kind=kind, term=term, meaning=meaning), from_chat=True)
            for day in range(8, 15):
                for hm, text in (("07:15", "清早绕着湖跑了一圈，风很轻。"), ("14:32", "终于看到了今年第一场雪！"),
                                 ("21:05", "晚上想给奶盖换个暖一点的垫子。")):
                    hub.store.append_turn("private:fixture", role="user", sender_id="fixture", content=text,
                                          diary_stamp=(f"2026-12-{day:02d}", hm))
            async with TestServer(WebUIServer(hub).app) as server:
                async with async_playwright() as playwright:
                    browser = await playwright.chromium.launch(executable_path=shutil.which("chromium"))
                    await exercise(browser, server, hub, output)
                    await browser.close()
        finally:
            await hub.close()


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]) if len(sys.argv) > 1 else None))
