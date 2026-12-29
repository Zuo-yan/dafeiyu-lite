"""离线控制台检查共用的浏览器和临时用户环境。"""
import asyncio
import os
from pathlib import Path
import shutil
import tempfile


def run_console_check(check, *args, **kwargs) -> None:
    """先让 asyncio.run 等待后台 SQLite 读取线程退出，再删除临时数据库。"""
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(check(tmp, *args, **kwargs))


def chromium_path() -> str | None:
    """优先复用现有 Chromium 或 Windows 浏览器，其次用 Playwright 管理的版本。"""
    chromium = shutil.which("chromium")
    if chromium or os.name != "nt":
        return chromium
    for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        root = os.environ.get(env_key)
        if not root:
            continue
        for relative in ("Google/Chrome/Application/chrome.exe", "Microsoft/Edge/Application/msedge.exe"):
            binary = Path(root) / relative
            if binary.is_file():
                return str(binary)
    return None


def fixture_env(home: str) -> dict[str, str]:
    """不向应用传入实际账号配置。Windows 的 Path.home() 需要 USERPROFILE。"""
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT") if key in os.environ}
    env.update(HOME=home, USERPROFILE=home, TEMP=home, TMP=home, TMPDIR=home, QQ_OWNER_PRIVATE_OPENID="fixture")
    return env
