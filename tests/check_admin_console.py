"""管理控制台的本地浏览器回归检查，复用私聊手账的临时数据库与隔离服务器。"""
from check_private_console import main
from console_browser import run_console_check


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


async def check_metrics(page, root):
    await page.goto(root + "#overview")
    await page.wait_for_selector("#metrics-body")
    await page.wait_for_load_state("networkidle")
    await page.evaluate("""() => {
      const m = {ts:"23:50:24",channel:"qq_private",scope_key:"private:hidden",ok:true,
        backend:"fixture",model:"gemini-4-carbon-medium",latency_ms:19507,sticker:"一条很长的表情".repeat(3),
        review_status:"自修" + "很长的审校情况".repeat(8) + "<img src=x>",memory_op:"更新",
        integrations_trace:[{kind:"ambient",short_name:"天气"},{kind:"ambient",short_name:"测试"}],
        trace:{delivery:"ok",queue_ms:0.23,recall_ms:840.4,window:"delta",route:"casual",memories:5,
          usage_totals:{main:{requests:2,ms:12113,input:986,output:null,cached:0}},
          calls:[{stage:"draft",ok:true,ms:12113,first_text_ms:810,chars:52}]}};
      renderMetrics([m,{ts:"23:42:13",channel:"web",latency_ms:12,ok:false,note:"TimeoutError: hidden"}]);
    }""")
    for width in (1440, 1024, 390, 320):
        await page.set_viewport_size({"width": width, "height": 900})
        table = page.locator(".metrics-table")
        assert await table.evaluate("el=>el.scrollWidth<=el.clientWidth+2"), width
        assert "19.51 秒" in await table.inner_text()
        assert "0.012 秒" in await table.inner_text()
        await page.locator("[data-metric='0']").click()
        dialog = page.locator("#metric-dialog")
        assert await dialog.is_visible()
        await page.evaluate("renderMetrics([])")
        text = await dialog.inner_text()
        for expected in ("19.51 秒", "0.84 秒", "<0.001 秒", "未上报", "自修", "缓存读取", "0.81 秒", "已送达"):
            assert expected in text, (width, expected, text[:200])
        assert "hidden" not in text and " ms" not in text and not await dialog.locator("img").count()
        assert await dialog.evaluate("el=>el.scrollWidth<=el.clientWidth+2"), width
        await page.keyboard.press("Escape")
        await dialog.wait_for(state="hidden")
        assert await page.locator("[data-metric='0']").evaluate("el=>el===document.activeElement")
    await page.locator("[data-metric='1']").click()
    text = await page.locator("#metric-dialog").inner_text()
    assert "TimeoutError" in text and "hidden" not in text
    await page.locator("#metric-close").click()


async def check_navigation(page):
    async def jump(query, selector):
        await page.keyboard.press("Control+k")
        await page.fill("#quick-query", query)
        await page.keyboard.press("Enter")
        await page.wait_for_selector(selector)
        assert await page.locator("#quick-nav").is_hidden()

    await page.set_viewport_size({"width": 390, "height": 844})
    await jump("API 凭据", "#models-sub-credentials.active")
    await page.locator('[data-models-sub="credentials"]').focus()
    await page.keyboard.press("ArrowLeft")
    assert await page.locator("#models-sub-review").is_visible()
    await page.keyboard.press("Home")
    assert await page.locator("#models-sub-dispatch").is_visible()
    assert await page.locator("#dispatch-save-bar").evaluate("el=>getComputedStyle(el).position === 'static'")
    await page.wait_for_selector("#dock-stool", state="hidden")
    await page.wait_for_selector("#pet-actor", state="hidden")
    await jump("初识日期", "#life-bond[open] > summary:focus")
    await jump("记忆备份", "#mem-bak-summary-badge:focus")
    await jump("提醒", "#book-tasks-panel:not([hidden])")
    await jump("GitHub", "#updater-title:focus")
    await jump("Spotify", "#catalog-search:focus")
    assert await page.input_value("#catalog-search") == "spotify"
    assert await page.locator("#catalog-search").evaluate("el=>el.clientWidth>innerWidth/2")
    await jump("总览", "#tab-overview.active")
    for width in (320, 390, 768, 901, 1440):
        await page.set_viewport_size({"width": width, "height": 880})
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), width
    await page.keyboard.press("Control+k")
    await page.fill("#quick-query", "missing-entry")
    assert await page.locator("#quick-empty").is_visible()
    await page.keyboard.press("Escape")
    assert await page.locator("#quick-nav").is_hidden()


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
    # Reproduce a divergent history whose remote release is older than the running version.
    snap = hub.get_self_updater_status()
    snap.update(status="version_blocked", version_block="远端版本低于当前版本，无法反向更新",
                stage_message="远端版本低于当前版本，无法反向更新", behind_count=23,
                ahead_count=20, last_remote_sha="a"*40, remote_version="0.53.4")
    await page.evaluate("s => renderSelfUpdaterPanel(s)", snap)
    assert "无法反向更新" in await page.locator("#updater-panel").inner_text()
    for action in ("deploy", "stage", "merge-and-push"):
        assert await page.locator(f'[data-updater-action="{action}"]').is_disabled()
    assert await page.locator('[data-updater-action="check"]').is_enabled()
    await page.evaluate("s => renderSelfUpdaterPanel(s)", hub.get_self_updater_status())
    switch = page.locator("#updater-enabled")
    update_toggle = page.locator("#tab-changelog .updater-card .toggle-slider")
    await page.wait_for_selector("#updater-enabled:enabled")
    assert await switch.is_checked()
    await update_toggle.click()
    await page.wait_for_selector("#updater-enabled:enabled:not(:checked)")
    assert not hub.get_self_updater_status()["enabled"]
    await page.goto(root + "#rsi")
    await page.wait_for_selector("#rsi-enabled:enabled:checked")
    async with page.expect_response("**/api/rsi/settings") as response:
        await page.locator("#tab-rsi .toggle-slider").click()
    assert (await response.value).status == 200
    assert not hub.get_self_updater_status()["enabled"]
    await page.goto(root + "#changelog")
    await page.reload()
    await page.wait_for_selector("#updater-enabled:enabled:not(:checked)")
    assert await page.locator('[data-updater-action="check"]').is_disabled()
    await update_toggle.click()
    await page.wait_for_selector("#updater-enabled:enabled:checked")
    await page.click("#tab-changelog .updater-options summary")
    await page.select_option("#updater-mode", "manual")
    await page.click("#updater-form button[type=submit]")
    await page.wait_for_selector("#updater-fields:enabled")
    assert hub.get_self_updater_status()["sync_mode"] == "manual"
    await page.goto(root + "#rsi")
    await page.wait_for_selector("#rsi-enabled:enabled:not(:checked)")
    assert hub.get_self_updater_status()["enabled"]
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
    await page.goto(root + "#persona")
    await page.wait_for_selector("#persona-preview h2")
    editor = page.locator("#persona-editor")
    preview = page.locator("#persona-preview")
    assert await editor.is_hidden() and "大肥鱼基础人设" in await preview.inner_text()
    assert await preview.locator("strong").first.inner_text() == "形象介绍"
    assert "\\" not in await editor.input_value()
    original = await editor.input_value()
    await page.click("#btn-persona-edit")
    await editor.fill("# 草稿\\n\\n**强调**\\n- 示例\\n<img src=x>")
    await page.click("#btn-persona-edit")
    assert await editor.is_hidden() and not await preview.locator("img").count()
    assert await preview.locator("strong").inner_text() == "强调"
    await page.click("#btn-persona-edit")
    assert "草稿" in await editor.input_value()
    await page.click("#btn-persona-discard")
    assert await editor.is_hidden() and await editor.input_value() == original
    await page.click("#btn-persona-edit")
    await editor.fill("# 新的草稿")
    await page.click("#btn-persona-save")
    await page.wait_for_selector("#persona-preview h2:text('新的草稿')")
    assert hub.get_persona() == "# 新的草稿" and len(hub.list_persona_backups()) == 1
    await page.click("#btn-persona-edit")
    await page.click("#btn-persona-template")
    assert await editor.is_hidden() and await editor.input_value() == original
    assert hub.get_persona() == "# 新的草稿"
    await page.click("#btn-persona-save")
    await page.wait_for_selector("#persona-dirty", state="hidden")
    assert hub.get_persona() == original
    await page.goto(root + "#stickers")
    await page.click("#btn-open-upload")
    await page.set_input_files("#stk-upload-file", {
        "name": "test.gif", "mimeType": "image/gif",
        "buffer": bytes.fromhex("47494638396101000100800000000000ffffff2c00000000010001000002024401003b"),
    })
    await page.fill("#drawer-description", "测试静帧")
    await page.click("#btn-drawer-submit")
    await page.click('[data-stk-action="edit"]')
    assert await page.input_value("#drawer-description") == "测试静帧"
    await page.fill("#drawer-description", "测试画面描述")
    await page.click("#btn-drawer-submit")
    await page.wait_for_selector('#sticker-drawer.open', state="hidden")
    assert hub.store.get_sticker_by_alias("test").description == "测试画面描述"
    await check_metrics(page, root)
    await check_navigation(page)
    assert not errors, errors
    await page.close()


if __name__ == "__main__":
    run_console_check(main, exercise=exercise)
    print("Admin console checks passed")
