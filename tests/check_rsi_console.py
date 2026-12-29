"""Local-only browser check. Real app, temporary fixture, fake completion, no live actions."""
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright

from console_browser import chromium_path, run_console_check

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
from dafeiyu_lite.config import AppConfig
from dafeiyu_lite.runtime_hub import RuntimeHub
from dafeiyu_lite.webui import WebUIServer
from dafeiyu_lite.rsi.webui_service import RsiWebService


def setup(tmp):
    root = Path(tmp)
    (root / "persona_v2.example.md").write_bytes((ROOT / "data/persona_v2.example.md").read_bytes())
    hub = RuntimeHub(AppConfig(
        data_dir=root, runtime_dir=root / "runtime", db_path=root / "runtime/test.db",
        settings_path=root / "runtime/settings.json", persona_path=root / "persona_v2.md",
        persona_backup_dir=root / "personas", stickers_dir=root / "stickers",
        stickers_manifest_path=root / "empty.json", extensions_local_dir=root / "extensions",
        agy_sandbox_dir=root / "agy", codex_sandbox_dir=root / "codex",
        codex_bin=None, agy_bin=None, embedding_enabled=False, decision_enabled=False,
    ), load_persisted=False)
    app = WebUIServer(hub)
    repo = root / "test_app"
    pkg = repo / "dafeiyu_lite"
    pkg.mkdir(parents=True)
    (pkg / "reminder_text.py").write_text("def sample():\n    return 0\n", encoding="utf-8")

    (pkg / "__init__.py").touch()

    async def fake_model(**kw):
        assert "提醒解析" in kw["prompt_text"]
        suggestion = svc.feedback_store.list_items()[0]
        data = {"proposals": [{
            "change_type": "bugfix", "plain_title": "离线示例 · 提醒解析", "feedback_ids": [suggestion.feedback_id],
            "plain_what": "验证待确认提案的交互。", "plain_why": "检查确认框和审批请求。", "plain_impact": "只使用临时文件。",
            "edits": [{"path": "dafeiyu_lite/reminder_text.py", "search": "return 0", "replace": "return 1"}],
        }]}
        return json.dumps(data, ensure_ascii=False), "offline", 0.01, {}

    svc = RsiWebService(SimpleNamespace(backend=SimpleNamespace(complete_text=fake_model)), repo_root=repo,
                        out_dir=root / "runtime/rsi_lab")
    app.rsi_service = svc
    return hub, app


async def exercise(browser, base, svc):
    page = await browser.new_page(viewport={"width": 1420, "height": 940}, reduced_motion="reduce")
    page.set_default_timeout(15000)
    errors, calls = [], []
    page.on("pageerror", lambda err: errors.append(str(err)))

    async def local_only(route):
        if not route.request.url.startswith(base):
            await route.abort()
            return
        path = urlsplit(route.request.url).path
        if path.startswith("/api/rsi/"):
            calls.append([route.request.method, path])
        await route.continue_()

    await page.route("**/*", local_only)
    await page.goto(base + "#rsi")
    await page.wait_for_selector("#btn-rsi-propose:enabled")
    # 顶部模式切换器首屏可见，点击「完全递归」展示说明，切回「有限自我改进」收起
    await page.locator("#rsi-mode-switch .mode-seg-btn[data-rsi-mode='limited'][aria-pressed='true']").wait_for()
    await page.locator("#rsi-mode-switch .mode-seg-btn[data-rsi-mode='full']").click()
    await page.locator("#rsi-mode-notice:not([hidden])").wait_for()
    await page.locator("#rsi-mode-switch .mode-seg-btn[data-rsi-mode='limited']").click()
    await page.locator("#rsi-mode-notice").wait_for(state="hidden")
    async def section(name):
        await page.locator("#review-nav").get_by_role("button", name=name, exact=True).click()

    await section("建议箱")
    await page.fill("#rsi-feedback-input", "提醒解析的离线样本需要修一下")
    await page.click("#btn-rsi-feedback-add")
    await page.locator("#rsi-feedback-list .rsi-fb-card").wait_for()
    await page.click("#btn-rsi-propose")
    await page.locator(".rsi-proposal-card").wait_for()
    await page.locator(".rsi-proposal-card .review-stepper").wait_for()
    await page.get_by_role("button", name="查看代码改动", exact=True).click()
    assert "return 1" in await page.inner_text(".rsi-proposal-card .rsi-diff-pre")
    pending = svc.proposal_store.list_proposals()[0]
    assert pending.status == "pending_review" and len(pending.feedback_ids) == 1

    folder = svc.out_dir / "candidates"
    folder.mkdir()
    (folder / "fixture.json").write_text(json.dumps({"candidate_id": "fixture", "ticket_id": "Demo"}))
    (folder / "fixture.diff").write_text("offline fixture")
    await page.click("#btn-rsi-refresh")
    await section("实验室")
    await page.locator("summary", has_text="已验证候选补丁与实验账本").click()
    await page.locator("#rsi-candidates-list article").wait_for()

    for width in (1420, 390, 320):
        await page.set_viewport_size({"width": width, "height": 900})
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth+1"), width
    await page.set_viewport_size({"width": 1420, "height": 940})
    await section("提案")
    target = svc.repo_root / "dafeiyu_lite/reminder_text.py"
    original = target.read_bytes()

    def button(text):
        return page.get_by_role("button", name=text, exact=True)

    async def action(text, path, expected=None):
        before = [item for item in calls if item[0] != "GET"]
        await button(text).click()
        await page.locator("#confirm-modal.open").wait_for()
        if expected is None:
            await page.click("#btn-confirm-cancel")
            await page.locator("#confirm-modal.open").wait_for(state="hidden")
            assert before == [item for item in calls if item[0] != "GET"]
            return
        async with page.expect_response(lambda r: r.url.endswith(path)) as response:
            await page.click("#btn-confirm-ok")
        assert (await response.value).status == expected
        assert len([item for item in calls if item[0] != "GET"]) == len(before) + 1

    async def preview(label, expected):
        async with page.expect_response(lambda r: r.url.endswith("/test")) as response:
            await button(label).click()
        result = await response.value
        assert result.status == expected, await result.text()
        assert target.read_bytes() == original
        assert svc.get_status()["ledger"]["activations_24h"] == 0

    await preview("仅运行测试", 422)
    await page.get_by_text("未找到覆盖每个目标文件的回归测试", exact=False).last.wait_for()
    retry = button("仅重试测试")
    await retry.wait_for()
    assert target.read_bytes() == original

    # 暂停时审批不可用，重新开启后可重试。首次故意不给测试模块。
    switch = page.locator("#tab-rsi .toggle-slider")
    for enabled in (False, True):
        async with page.expect_response("**/api/rsi/settings") as saved:
            await switch.click()
        assert (await saved.value).status == 200
        await page.wait_for_function("v => document.querySelector('#btn-rsi-propose').disabled === !v", arg=enabled)
        assert await retry.is_enabled() == enabled

    tests = svc.repo_root / "tests"
    tests.mkdir()
    (tests / "test_reminders.py").write_text(
        "import unittest\nfrom dafeiyu_lite.reminder_text import sample\n"
        "class TestReminder(unittest.TestCase):\n    def test_sample(self): self.assertIn(sample(), (0, 1))\n",
        encoding="utf-8")
    await preview("仅重试测试", 200)
    await action("确认上线", "/approve")
    assert target.read_bytes() == original
    await action("确认上线", "/approve", 200)
    await button("撤回并回滚").wait_for()
    assert b"return 1" in target.read_bytes()
    assert svc.get_status()["ledger"]["activations_24h"] == 1
    await action("撤回并回滚", "/rollback")
    assert b"return 1" in target.read_bytes()
    await action("撤回并回滚", "/rollback", 200)
    await page.locator(".rsi-proposal-card").get_by_text("已回滚", exact=True).wait_for()
    assert target.read_bytes() == original
    assert svc.get_status()["ledger"]["activations_24h"] == 1

    await section("实验室")
    await action("清理", "/candidates/fixture")
    assert (folder / "fixture.diff").exists()
    await action("清理", "/candidates/fixture", 200)
    await page.locator("#rsi-candidates-list article").wait_for(state="hidden")
    assert not (folder / "fixture.diff").exists()
    assert not (folder / "fixture.json").exists()
    assert not errors, errors
    await page.close()
    print("RSI console OK: feedback, generation, diff, cancel x3, refusal, pause, retry, apply, ledger, rollback, cleanup, widths")


async def main(tmp):
    browser_path = chromium_path()
    hub, app = setup(tmp)
    try:
        async with TestServer(app.app, host="127.0.0.1") as server, async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=browser_path, args=["--disable-background-networking"])
            try:
                await exercise(browser, str(server.make_url("/")), app.rsi_service)
            finally:
                await browser.close()
    finally:
        await app.stop()
        await hub.close()


if __name__ == "__main__":
    os.environ.pop("DAFEIYU_MANAGED_UPDATES", None)
    run_console_check(main)
