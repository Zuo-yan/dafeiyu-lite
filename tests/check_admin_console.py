"""管理控制台的本地浏览器回归检查，复用私聊手账的临时数据库与隔离服务器。"""
import asyncio

from check_private_console import main


async def check_palette(page, mode, selectors):
    # 对透明卡片逐层合成底色。只验证使用纯色背景的文字区域，不估算图片或图表。
    issues = await page.evaluate("""selectors => {
      const rgba = value => value.match(/[\\d.]+/g).map(Number);
      const over = (a,b) => {
        const x = a[3] ?? 1, y = (b[3] ?? 1) * (1-x);
        return [...a.slice(0,3).map((n,i)=>(n*x+b[i]*y)/(x+y||1)), x+y];
      };
      const lum = v => v.slice(0,3).reduce((s,n,i) =>
        s+[.2126,.7152,.0722][i]*(n<=10.31475 ? n/3294.6 : ((n/255+.055)/1.055)**2.4), 0);
      const errors = [];
      for (const selector of selectors) {
        const el = document.querySelector(selector);
        if (!el?.offsetWidth) { errors.push([selector,'hidden']); continue; }
        let bg = [0,0,0,0];
        for (let p=el; p && bg[3]<.999; p=p.parentElement)
          bg = over(bg,rgba(getComputedStyle(p).backgroundColor));
        const f = lum(over(rgba(getComputedStyle(el).color),bg)), b = lum(bg);
        const ratio = (Math.max(f,b)+.05)/(Math.min(f,b)+.05);
        if (ratio < 4.5 || (document.documentElement.dataset.theme==='dark' && b > .35))
          errors.push([selector,ratio,b]);
      }
      return errors;
    }""", selectors)
    assert not issues, (mode, issues)


async def exercise(browser, server, hub, output):
    root = str(server.make_url("/"))
    page = await browser.new_page(reduced_motion="reduce", color_scheme="dark", viewport={"width": 1440, "height": 930})
    page.set_default_timeout(6000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))

    async def local(route):
        if route.request.url.startswith(root):
            await route.continue_()
        else:
            await route.abort()

    await page.route("**/*", local)
    await page.goto(root + "#models")
    await page.wait_for_selector('html[data-theme="dark"] .route-node')
    for mode in ("dark", "light"):
        await page.evaluate("mode => DafeiyuTheme.setMode(mode)", mode)
        await page.goto(root + "#models")
        await page.wait_for_selector(".route-node")
        await page.evaluate("renderRoutingHealth([{ok:true,latency_ms:19507}])")
        await check_palette(page, mode, [".route-step", ".route-model-line strong", ".route-pool-tag",
                                         ".rh-k", ".rh-v", "#rt-health-latency"])
        await page.goto(root + "#changelog")
        await page.wait_for_selector(".changelog-card.is-latest")
        await check_palette(page, mode, [".is-latest .changelog-card-title", ".is-latest .changelog-highlights li"])
    await page.goto(root + "#notebook")
    await page.wait_for_selector("#book-title")
    assert not await page.locator("#book-auto-learn-enabled, #book-diary-enabled").count()
    assert await page.get_by_text("自动学习 · 常开", exact=True).is_visible()
    assert await page.get_by_text("自动收录 · 常开", exact=True).is_visible()
    assert await page.locator("#book-words-enabled").is_enabled()
    await page.goto(root + "#cognition")
    await page.locator('[data-life-act="feed_rice"]').click()
    await page.wait_for_function("document.querySelector('#life-cooldown').textContent.includes('后可用')")
    assert await page.locator('[data-life-act]:disabled').count() == 4
    assert "网页互动" in await page.locator("#life-mood-history-list").inner_text()
    await page.reload()
    await page.wait_for_selector('[data-life-act="praise"]:disabled')
    assert not errors, errors
    await page.close()


if __name__ == "__main__":
    asyncio.run(main(exercise=exercise))
    print("Admin console checks passed")

