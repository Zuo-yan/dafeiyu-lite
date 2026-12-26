"""Upload individual memory snapshots via optional, server-managed rclone remotes."""

import asyncio
import configparser
import os
from pathlib import Path
import secrets
import shutil
import stat

from .memory_backup import MAX_UPLOAD_BYTES, MemoryBackupManager


PROVIDERS = {"gdrive": "drive", "onedrive": "onedrive"}


class CloudBackup:
    def __init__(self, runtime_dir: Path, snapshots: MemoryBackupManager):
        self.config_file = runtime_dir / "cloud" / "rclone.conf"
        self.snapshots = snapshots
        self.lock = asyncio.Lock()
        self.last = {}

    def unavailable(self, provider: str) -> str:
        if provider not in PROVIDERS:
            return "不支持的网盘"
        if not shutil.which("rclone"):
            return "服务器未安装 rclone"
        config = configparser.RawConfigParser()
        try:
            config.read(self.config_file, encoding="utf-8")
            if config.get(provider, "type", fallback="") != PROVIDERS[provider]:
                return f"请配置 {provider} 连接"
        except (OSError, UnicodeError, configparser.Error):
            return "无法读取网盘配置"
        return ""

    async def upload(self, provider: str, name: str) -> None:
        path = self.snapshots.safe_path(name)
        async with self.lock:
            reason = self.unavailable(provider)
            if reason:
                raise ValueError(reason)
            # Hold the original file open across local pruning. Never pass a
            # user-supplied path or remote to rclone as an argument.
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                raise ValueError("快照不存在或不可读取") from None
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_UPLOAD_BYTES:
                    raise ValueError("请使用可导入的快照文件（最大 12 MiB）")
                dest = f"{provider}:Dafeiyu/Memory/{secrets.token_hex(6)}_{path.name}"
                try:
                    proc = await asyncio.create_subprocess_exec(
                        "rclone", "rcat", dest, "--size", str(info.st_size),
                        "--config", str(self.config_file), "--ask-password=false",
                        "--timeout", "30s", "--contimeout", "10s",
                        stdin=stream, stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                        env={k: os.environ[k] for k in ("HOME", "PATH", "LANG") if k in os.environ},
                    )
                except OSError:
                    raise ValueError("无法启动 rclone") from None
                try:
                    code = await asyncio.wait_for(proc.wait(), timeout=90)
                except TimeoutError:
                    raise ValueError("上传超时，请检查网盘后重试") from None
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                if code:
                    raise ValueError("上传失败，请检查网盘授权、网络与剩余空间")
