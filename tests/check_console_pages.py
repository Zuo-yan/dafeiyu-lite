"""Offline layout and auth checks for the complete console. Pass an optional screenshot directory."""
import json
from pathlib import Path
import secrets
import sys
import time

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from console_browser import chromium_path, fixture_env, run_console_check
from check_private_console import exercise_fixture
from dafeiyu_lite import __version__
from dafeiyu_lite.rsi.patcher import compute_patch_sha256, render_unified_diff
from dafeiyu_lite.rsi.revisions import fingerprints, read_sources
from dafeiyu_lite.rsi.proposals import LimitedProposal, RsiProposalStore
from dafeiyu_lite.web_auth import password_digest

TABS = ("overview", "models", "cognition", "notebook", "persona", "stickers",
        "memories", "integrations", "sandbox", "guardrails", "changelog", "rsi")
WIDTHS = (1360, 900, 768, 390, 320)


def seed(root):
    salt = secrets.token_bytes(16)
    (root / "dafeiyu-web-auth").write_text(json.dumps({
        "salt": salt.hex(), "digest": password_digest(secrets.token_hex(), salt).hex(),
        "session_key": secrets.token_hex(32),
    }), encoding="utf-8")
    store = RsiProposalStore(root / "rsi_lab")
    name = "dafeiyu_lite/companionship.py"
    before = read_sources(Path(__file__).resolve().parents[1], [name])
    source = before[name].decode().replace("\r\n", "\n")
    search = "def peer_context("
    replacement = "# offline example\n" + search
    diff = render_unified_diff({name: source}, {name: source.replace(search, replacement)})
    now = time.time()
    for i, title in enumerate(("优化跨会话记忆的匹配规则", "合并重复的记忆线索")):
        store.upsert(LimitedProposal(
            proposal_id=f"demo_{i}", change_type="improvement", plain_title=title,
            plain_what="在启动时预编译匹配规则，供后续检索使用。",
            plain_why="减少重复处理。", plain_impact="需验证跨会话读取边界。",
            target_files=[name], risk_level="low",
            edits=[{"path": name, "search": search, "replace": replacement}],
            base_hashes=fingerprints(before), diff_text=diff, diff_lines=1,
            patch_sha256=compute_patch_sha256(diff) if not i else "ab" * 32, model_id="offline",
            status="pending_review" if i else "test_failed",
            test_checks=[] if i else [{"name": "回归测试", "ok": False, "detail": "tests.test_companionship"}],
            created_at=now-i, updated_at=now-i,
        ))


async def check_reader(page):
    await page.goto(page.url.split("#")[0] + "#memories")
    await page.locator('#tab-memories.active').wait_for()
    await page.locator('#scope-pills [data-scope="private:fixture"]').click()
    rows = page.locator("#turn-list .turn-bubble")
    await rows.nth(49).wait_for()
    await page.locator('#btn-hist-more').click()
    await rows.nth(50).wait_for()
    await page.locator('#hist-search').fill("海风样本")
    await page.locator('#hist-search').press('Enter')
    await page.wait_for_function("document.querySelectorAll('#turn-list .turn-bubble').length === 1")
    assert "海风样本" in await rows.first.inner_text()
    await page.locator('#btn-open-history').click()
    await page.locator('#history-modal.open #turn-reader').wait_for()
    await page.keyboard.press("Escape")
    await page.locator('#reader-slot #turn-reader').wait_for()
    assert await page.locator('#hist-search').input_value() == "海风样本"
    await page.locator('#chat-reset').click()
    await rows.nth(49).wait_for()
    await page.locator('#chat-media').select_option('sticker')
    await page.locator('#turn-list .empty-state').wait_for()
    await page.locator('#chat-latest').click()
    await rows.nth(49).wait_for()
    await page.locator('#scope-pills [data-scope="group:fixture"]').click()
    await page.get_by_text("群聊示例消息", exact=True).first.wait_for()
    assert "海风样本" not in await page.locator('#turn-list').inner_text()
    await page.locator('#scope-pills [data-scope="private:fixture"]').click()
    await rows.nth(49).wait_for()
    for key in ("saved", "context", "graph", "backup", "chat"):
        await page.locator(f'[data-section="{key}"]').click()
        await page.locator(f'#tab-memories [data-panel="{key}"]').wait_for()


async def check_life(page):
    await page.goto(page.url.split("#")[0] + "#cognition")
    # The phone layout intentionally hides earlier slots until expanded.
    await page.locator('.life-tl-item:visible').first.wait_for()
    expand = page.locator('#timeline-expand')
    if await expand.is_visible():
        await page.locator('.life-tl-item.is-now').wait_for()
        await expand.click()
        await page.locator('.life-tl-item').first.wait_for()
        await expand.click()
    for key in ("impression", "address", "tuning", "today"):
        await page.locator(f'[data-section="{key}"]').click()
        await page.locator(f'#tab-cognition [data-panel="{key}"]').wait_for()
    for n in (1, 40):
        await page.evaluate("""n => {
          const list = document.querySelector('.life-timeline-list');
          const item = list.firstElementChild;
          list.replaceChildren(...Array.from({length:n}, () => item.cloneNode(true)));
        }""", n)
        for width in (1360, 1024):
            await page.set_viewport_size({"width": width, "height": 900})
            delta, overflow = await page.evaluate("""() => {
              const box = sel => document.querySelector(sel).getBoundingClientRect();
              const list = document.querySelector('.life-timeline-list');
              return [Math.abs(box('.life-status-col').bottom - box('.life-timeline-col').bottom),
                      list.scrollHeight > list.clientHeight + 1];
            }""")
            assert delta < 2 and overflow == (n > 1), (width, n, delta, overflow)


async def exercise(browser, server: TestServer, hub, output):
    base = str(server.make_url("/")).rstrip("/")
    for i in range(55):
        hub.store.append_turn("private:fixture", role="user", sender_id="fixture",
                              content="海风样本" if i == 52 else f"记录 {i + 1}")
    hub.store.append_turn("group:fixture", role="user", sender_id="fixture", content="群聊示例消息")
    errors = []
    checked = 0
    for public in (False, True):
        ctx = await browser.new_context(
            reduced_motion="reduce", extra_http_headers={"X-Dafeiyu-Public": "1"} if public else {})
        try:
            async def local(route):
                if route.request.url.startswith(base + "/"):
                    await route.continue_()
                else:
                    await route.abort()

            await ctx.route("**/*", local)
            page = await ctx.new_page()
            page.set_default_timeout(12000)
            page.on("pageerror", lambda err: errors.append(type(err).__name__))
            path = "/_login/assets/changelog.json" if public else "/api/changelog"
            response = await ctx.request.get(base + path)
            assert response.status == 200 and (await response.json())["current_version"] == __version__
            if public:
                assert (await ctx.request.get(base + "/api/rsi/status")).status == 401
            await page.goto(base + ("/_login" if public else "/#overview"))
            if not public:
                await page.locator(".logotype svg").first.wait_for()
                assert await page.evaluate("!!document.querySelector('link[href*=workspace]').sheet")
                assert set(await page.locator(".tab-panel").evaluate_all(
                    "nodes => nodes.map(n => n.id.slice(4))")) == set(TABS)
            for theme in ("light", "dark"):
                await page.emulate_media(color_scheme=theme)
                await page.evaluate("t => document.documentElement.dataset.theme = t", theme)
                for width in WIDTHS:
                    await page.set_viewport_size({"width": width, "height": 900})
                    for tab in (("login",) if public else TABS):
                        if not public:
                            await page.locator(f'.nav-item[data-tab="{tab}"]').first.evaluate("e => e.click()")
                            await page.locator(f"#tab-{tab}.active").wait_for()
                            if tab == "rsi":
                                await page.locator("#review-nav").wait_for()
                                await page.locator(".review-detail .review-notice").wait_for()
                                assert "旧记录" in await page.locator(".review-notice").inner_text()
                        else:
                            await page.locator("#password").wait_for()
                        await page.wait_for_timeout(150)
                        checked += 1
                        extra = await page.evaluate("document.documentElement.scrollWidth - innerWidth")
                        if extra > 1:
                            errors.append(f"{tab}/{theme}/{width}: overflow {extra}")
                        if output and width in (390, 1360):
                            await page.evaluate("window.scrollTo(0,0)")
                            await page.screenshot(path=output / f"{tab}-{theme}-{width}.png")
            if not public:
                await check_reader(page)
                await check_life(page)
        finally:
            await ctx.close()
    assert not errors, errors
    print(f"PASS {checked} layouts, both changelog endpoints and anonymous access")


async def main(tmp, output):
    from unittest.mock import patch

    root = Path(tmp)
    seed(root)
    # Use the bundled catalog; an empty fixture directory would trigger a remote fetch.
    extensions = root / "extensions"
    extensions.mkdir(exist_ok=True)
    catalog = Path(__file__).resolve().parents[1] / "extensions/catalog.json"
    (extensions / "catalog.json").write_bytes(catalog.read_bytes())
    if output:
        output.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=chromium_path(), args=["--disable-background-networking"])
        try:
            env = dict(fixture_env(tmp), CREDENTIALS_DIRECTORY=tmp)
            with patch("check_private_console.fixture_env", return_value=env):
                await exercise_fixture(tmp, browser, exercise, output)
        finally:
            await browser.close()


if __name__ == "__main__":
    run_console_check(main, Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else None)
