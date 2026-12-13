---
description: 大肥鱼轻量单服务 QQ 机器人 (dafeiyu-lite) 核心架构红线、CSP 约束、小机内存护栏与发布规范
---

# dafeiyu-lite 项目工程红线

## 1. 公网 Caddy CSP 与鉴权保护
- 公网控制台（`https://dafeiyu.zuoyan.shop/`）启用严格 CSP（`default-src 'self'; img-src 'self' data:`）且反代至本地 WebUI。
- **严禁引入任何外部 CDN 资源**（字体、图标、JS/CSS 库均须内联或本地静态托管）。
- **严禁使用 `blob:` / `URL.createObjectURL`** 做本地图片预览（手机端与公网会被 CSP 拦截），统一使用 `FileReader.readAsDataURL()`，后端图片格式校验优先以文件魔数 `image_extension()` 为准。
- **严禁在 HTML/JS 中引入内联事件处理属性**（如 `onclick=`），统一通过 `addEventListener` 绑定。
- 部署前必须核对远端 `dafeiyu_lite/web_auth.py` 与本地 SHA256 一致，严禁覆盖或削弱公网登录鉴权中间件。

## 2. 极简人设与动态上下文隔离
- `data/persona_v2.md` 必须保持极简且 `< 1500` 字节，禁止把运行态信息、路由说明或工具列表硬编码进人设文件。
- 模型路由自知、时空自知（美国俄勒冈太平洋时间 ↔ 中国北京时间）等动态状态必须每轮通过 `persona.py` / `runtime_hub.py` 动态注入。
- 生产服务器系统时区为 `Etc/UTC`，凡涉及时间展示或计算一律显式使用 `zoneinfo.ZoneInfo`，禁止依赖系统本地时钟。

## 3. 小机内存护栏与 `agy_acp` 协议卫生
- 生产机仅 952 MiB 物理内存（`dafeiyu-lite.service` 配置 `MemoryHigh=680M / MemoryMax=820M`）。
- **禁止在 `chat_turn()` 推理期间并发启动 `agy usage` 子进程**：必须传 `defer_refresh=True`，并在释放 `limiter.lock` 后的空闲窗口错峰刷新，叠加失败冷却期；`agy usage --json` 超时时直接抛出止损，严禁紧接着再跑第二次 `agy usage`。
- `AgyAcpBackend` 必须区分控制面超时（`initialize` / `session/new` / `session/set_model`，触发 `_terminate_proc()` 重建自愈）与推理超时（发送 `session/cancel` 后立即交棒容灾路由），且 `_rpc_call` 必须按 `expected_session_id` 过滤 `session/update` 防止旧会话流式串台。

## 4. 安全与线上零打扰
- 严禁打印、记录或提交任何密钥、密码、OpenID 或 OAuth 凭据。
- 严禁向真实 QQ 群或私聊发送测试消息；联调仅可使用离线单测或 WebUI 试聊沙箱。
- 打包部署严禁覆盖远端 `runtime/`（含 SQLite 与 `settings.json`）、`data/stickers/` 线上表情包或 `/etc/dafeiyu-lite.env`。

## 5. 版本递增与控制台同步
- 每次改动并验证通过后，必须同步递增 `VERSION`、`dafeiyu_lite/__init__.py`、`README.md` 中的版本号并在回复中明确汇报。
- 凡新增用户可感知的运行状态或配置项（如模型路由、护栏、时空自知），应同步评估并在 WebUI 控制台提供对应展示或配置入口。

## 6. 公开仓库红线
- 本仓库为**公开仓库**，严禁提交 `.env`、`runtime/`（含 SQLite 数据库与 `settings.json`）、`/etc/dafeiyu-web-auth.json`、任何密钥/AppSecret/OpenID/私密域名账号或服务器真实 IP。
- 如生产环境的表情包库新增图片或修改了情绪标签/场景元数据，发布代码前应通过 `scripts/export_sticker_manifest.py` 只读导出刷新 `data/stickers_manifest.json`（禁止直接提交 `runtime/dafeiyu_lite.sqlite3`）。
