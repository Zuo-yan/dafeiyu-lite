"""轻量扩展插件热加载、市场目录拉取、SHA-256 校验与安全安装/卸载引擎。"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import io
import ipaddress
import json
import logging
import re
import secrets
import shutil
import socket
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp

from .base import BaseIntegration

logger = logging.getLogger(__name__)

DEFAULT_CATALOG_URL = (
    "https://raw.githubusercontent.com/lijial74-sudo/-/main/extensions/catalog.json"
)
PLUGIN_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
MAX_PLUGIN_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_PLUGIN_FILES = 20
ALLOWED_PLUGIN_EXTS = {".py", ".json", ".md", ".txt"}
INSTALLED_META_NAME = ".installed.json"
MANIFEST_NAME = "plugin.json"


class PluginError(ValueError):
    """面向控制台可读展示的插件校验/安装异常。"""


# 此标识只用于复用旧版配置与独立密钥。旧目录和远程目录均不得再装载同名代码。
BUILTIN_UPDATER_ID = "repo_auto_updater"


def validate_plugin_id(plugin_id: str) -> str:
    pid = str(plugin_id or "").strip()
    if pid == BUILTIN_UPDATER_ID:
        raise PluginError("GitHub 仓库同步已内置，请前往「更新」管理。")
    if not PLUGIN_ID_RE.fullmatch(pid):
        raise PluginError(
            f"非法插件 ID「{pid}」：仅允许小写字母开头、字母/数字/下划线，长度 2~32。"
        )
    return pid


def _validate_rel_path(rel_path: str) -> str:
    raw = str(rel_path or "").replace("\\", "/").strip()
    if not raw or raw.startswith("/") or raw.startswith("~"):
        raise PluginError(f"非法插件文件路径：{rel_path}")
    parts = [p for p in raw.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise PluginError(f"插件路径包含非法穿越片段：{rel_path}")
    clean = "/".join(parts)
    if ":" in parts[0]:
        raise PluginError(f"非法插件文件路径：{rel_path}")
    ext = Path(clean).suffix.lower()
    if ext not in ALLOWED_PLUGIN_EXTS:
        raise PluginError(f"不允许的插件文件后缀「{ext}」：{clean}")
    return clean


def parse_version_tuple(version: str) -> tuple[int, ...]:
    nums = re.findall(r"\d+", str(version or ""))
    if not nums:
        return (0,)
    return tuple(int(n) for n in nums[:4])


def is_newer_version(latest: str, current: str) -> bool:
    a = parse_version_tuple(latest)
    b = parse_version_tuple(current)
    max_len = max(len(a), len(b))
    a_pad = a + (0,) * (max_len - len(a))
    b_pad = b + (0,) * (max_len - len(b))
    return a_pad > b_pad


def _public_address(host: str) -> None:
    ip = ipaddress.ip_address(host)
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if not ip.is_global or ip.is_multicast or ip.is_unspecified or ip.is_loopback:
        raise PluginError("仅允许从公网地址下载插件")


def _public_socket(addr_info):
    # 在真正连接时检查解析结果，不依赖两次 DNS 查询返回相同的地址。
    family, kind, proto, _, addr = addr_info
    _public_address(addr[0])
    return socket.socket(family, kind, proto)


def validate_remote_plugin_url(url: str, *, allow_local: bool = False) -> str:
    """校验远程插件/目录 URL，默认严格拦截 HTTP 明文与内网/回环地址（防 SSRF）。"""
    clean = str(url or "").strip()
    if not clean:
        raise PluginError("远程插件 URL 不能为空")
    parsed = urlparse(clean)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or parsed.username is not None or parsed.password is not None or "\\" in clean:
        raise PluginError("插件 URL 无效或包含账号凭据")
    if scheme == "https":
        pass
    elif scheme == "http" and allow_local:
        pass
    else:
        raise PluginError("远程插件 URL 必须使用 https:// 协议")

    if not allow_local:
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            raise PluginError("出于安全限制，禁止从本地或内网地址下载插件")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass  # 域名稍后在 socket_factory 校验实际 IP
        else:
            _public_address(host)
    return clean


def _read_manifest(plugin_dir: Path) -> dict[str, Any]:
    manifest_path = plugin_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise PluginError(f"插件目录缺少 {MANIFEST_NAME}")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        raise PluginError(f"无法解析 {MANIFEST_NAME}：{err}") from err
    if not isinstance(raw, dict):
        raise PluginError(f"{MANIFEST_NAME} 必须是 JSON 对象")
    pid = validate_plugin_id(str(raw.get("plugin_id") or ""))
    display_name = str(raw.get("display_name") or "").strip()
    version = str(raw.get("version") or "").strip()
    entry = _validate_rel_path(str(raw.get("entry") or "plugin.py"))
    if not display_name:
        raise PluginError(f"{MANIFEST_NAME} 缺少 display_name")
    if not version:
        raise PluginError(f"{MANIFEST_NAME} 缺少 version")
    if not entry.endswith(".py"):
        raise PluginError(f"插件入口文件必须是 .py：{entry}")
    raw["plugin_id"] = pid
    raw["display_name"] = display_name
    raw["version"] = version
    raw["entry"] = entry
    return raw


def _read_installed_meta(plugin_dir: Path) -> dict[str, Any]:
    meta_path = plugin_dir / INSTALLED_META_NAME
    if not meta_path.is_file():
        return {}
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_installed_meta(plugin_dir: Path, meta: dict[str, Any]) -> None:
    meta_path = plugin_dir / INSTALLED_META_NAME
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _cleanup_plugin_modules(plugin_id: str, *, keep: str = "") -> None:
    pattern = re.compile(rf"dafeiyu_ext_{re.escape(plugin_id)}_[0-9a-f]{{8}}")
    for mod_name in [k for k in sys.modules if k != keep and pattern.fullmatch(k)]:
        sys.modules.pop(mod_name, None)


def _instantiate_from_module(mod: Any, manifest: dict[str, Any]) -> BaseIntegration:
    factory = getattr(mod, "create_integration", None)
    if callable(factory):
        instance = factory()
        if not isinstance(instance, BaseIntegration):
            raise PluginError("create_integration() 返回对象必须继承 BaseIntegration")
        return instance

    class_name = str(manifest.get("class_name") or "").strip()
    if class_name:
        cls = getattr(mod, class_name, None)
        if not inspect.isclass(cls) or not issubclass(cls, BaseIntegration) or cls is BaseIntegration:
            raise PluginError(f"插件入口未找到合法的 BaseIntegration 子类：{class_name}")
        return cls()

    candidates = [
        obj
        for _name, obj in inspect.getmembers(mod, inspect.isclass)
        if obj.__module__ == mod.__name__
        and issubclass(obj, BaseIntegration)
        and obj is not BaseIntegration
    ]
    if len(candidates) != 1:
        raise PluginError("插件入口必须提供 create_integration()、指定 class_name 或仅定义一个 BaseIntegration 子类")
    return candidates[0]()


async def _download_bytes_limited(
    session: aiohttp.ClientSession,
    url: str,
    *,
    max_bytes: int = MAX_PLUGIN_BYTES,
    allow_local: bool = False,
) -> bytes:
    for _ in range(6):
        safe = validate_remote_plugin_url(url, allow_local=allow_local)
        async with session.get(safe, allow_redirects=False) as resp:
            if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
                url = urljoin(safe, resp.headers["Location"])
                continue
            if resp.status != 200:
                raise PluginError(f"下载失败（HTTP {resp.status}）")
            buf = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise PluginError(f"下载文件超过大小上限（{max_bytes // 1024} KiB）")
            return bytes(buf)
    raise PluginError("下载插件时重定向过多")


def _normalize_zip_entries(zf: zipfile.ZipFile) -> list[tuple[str, zipfile.ZipInfo]]:
    infos = [zi for zi in zf.infolist() if not zi.is_dir()]
    if not infos:
        raise PluginError("插件压缩包为空")
    if len(infos) > MAX_PLUGIN_FILES:
        raise PluginError(f"插件文件数超过上限（最多 {MAX_PLUGIN_FILES} 个）")

    # 拦截符号链接（POSIX mode 0120000）与超大解压炸弹
    total_size = 0
    raw_paths: list[tuple[str, zipfile.ZipInfo]] = []
    for zi in infos:
        if (zi.external_attr >> 16) & 0o170000 == 0o120000:
            raise PluginError(f"出于安全限制，插件包禁止包含符号链接：{zi.filename}")
        norm = zi.filename.replace("\\", "/").strip()
        if not norm or norm.startswith("/") or ".." in norm.split("/"):
            raise PluginError(f"插件压缩包包含非法路径：{zi.filename}")
        total_size += max(0, int(zi.file_size))
        if total_size > MAX_PLUGIN_BYTES:
            raise PluginError(f"插件解压总体积超过上限（{MAX_PLUGIN_BYTES // 1024} KiB）")
        raw_paths.append((norm, zi))

    # 兼容根目录直含 plugin.json，或单层顶层目录包裹 plugin.json
    names = [p for p, _ in raw_paths]
    if MANIFEST_NAME in names:
        prefix = ""
    else:
        roots = {p.split("/", 1)[0] for p in names if "/" in p}
        if len(roots) == 1:
            only_root = next(iter(roots))
            if f"{only_root}/{MANIFEST_NAME}" in names:
                prefix = f"{only_root}/"
            else:
                raise PluginError(f"压缩包根目录或顶层目录内未找到 {MANIFEST_NAME}")
        else:
            raise PluginError(f"压缩包内未找到 {MANIFEST_NAME}")

    out: list[tuple[str, zipfile.ZipInfo]] = []
    seen = set()
    for norm, zi in raw_paths:
        if prefix and not norm.startswith(prefix):
            raise PluginError("压缩包有插件目录以外的文件")
        rel = norm[len(prefix) :] if prefix else norm
        if not rel or rel.endswith("/"):
            continue
        # 跳过 macOS 元数据垃圾文件
        if rel.startswith("__MACOSX/") or Path(rel).name == ".DS_Store":
            continue
        if Path(rel).name == INSTALLED_META_NAME:
            continue
        clean_rel = _validate_rel_path(rel)
        if clean_rel.casefold() in seen:
            raise PluginError(f"压缩包文件重名：{clean_rel}")
        seen.add(clean_rel.casefold())
        out.append((clean_rel, zi))
    return out


class PluginStore:
    """管理已安装插件的发现、动态加载、市场目录缓存与校验安装/卸载。"""

    CATALOG_CACHE_TTL_SEC = 300.0

    def __init__(
        self,
        plugins_dir: Path,
        *,
        extensions_local_dir: Path | None = None,
        catalog_url: str = DEFAULT_CATALOG_URL,
        allow_local_urls: bool = False,
    ) -> None:
        self.plugins_dir = Path(plugins_dir)
        self.extensions_local_dir = Path(extensions_local_dir) if extensions_local_dir else None
        self.catalog_url = (catalog_url or "").strip()
        self.allow_local_urls = bool(allow_local_urls)
        self._catalog_cache: tuple[float, dict[str, Any]] | None = None

    def _download_session(self, timeout: aiohttp.ClientTimeout) -> aiohttp.ClientSession:
        connector = aiohttp.TCPConnector(socket_factory=None if self.allow_local_urls else _public_socket)
        return aiohttp.ClientSession(timeout=timeout, connector=connector)

    def _install_verified(self, staging: Path, pid: str) -> tuple[BaseIntegration, dict[str, Any]]:
        """只从最终位置执行一次入口。新模块加载失败时保留原模块并恢复旧目录。"""
        dest = self.plugins_dir / pid
        if dest.is_symlink() or (dest.exists() and not dest.is_dir()):
            raise PluginError("插件目标目录异常")
        backup = self.plugins_dir / f".{pid}.bak-{secrets.token_hex(6)}"
        info = None
        if dest.exists():
            dest.rename(backup)
        try:
            staging.rename(dest)
            svc, info = self.load_plugin(dest)
            if not isinstance(svc.default_config(), dict):
                raise PluginError("插件默认配置必须为字典")
        except Exception:
            if info is not None:
                sys.modules.pop(info["module_name"], None)
            if dest.exists() and not staging.exists():
                dest.rename(staging)
            if backup.exists():
                backup.rename(dest)
            raise
        _cleanup_plugin_modules(pid, keep=info["module_name"])
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        return svc, info

    def discover_installed(self) -> list[dict[str, Any]]:
        if not self.plugins_dir.is_dir():
            return []
        found: list[dict[str, Any]] = []
        for entry in sorted(self.plugins_dir.iterdir()):
            if entry.name == BUILTIN_UPDATER_ID or entry.is_symlink() or not entry.is_dir() or entry.name.startswith("."):
                continue
            if not (entry / MANIFEST_NAME).is_file():
                continue
            try:
                manifest = _read_manifest(entry)
                if entry.name != manifest["plugin_id"]:
                    raise PluginError("目录名和清单标识不一致")
                meta = _read_installed_meta(entry)
                found.append({"dir": entry, "manifest": manifest, "meta": meta})
            except Exception as err:
                logger.warning("忽略损坏的扩展插件目录 %s：%s", entry.name, err)
        return found

    def load_plugin(self, plugin_dir: Path, *, register_module: bool = True) -> tuple[BaseIntegration, dict[str, Any]]:
        manifest = _read_manifest(plugin_dir)
        pid = manifest["plugin_id"]
        entry_path = (plugin_dir / manifest["entry"]).resolve()
        if not entry_path.is_file():
            raise PluginError(f"插件入口文件不存在：{manifest['entry']}")
        try:
            entry_path.relative_to(plugin_dir.resolve())
        except ValueError as err:
            raise PluginError("插件入口文件越界") from err

        nonce = secrets.token_hex(4)
        mod_name = f"dafeiyu_ext_{pid}_{nonce}"
        spec = importlib.util.spec_from_file_location(mod_name, str(entry_path))
        if spec is None or spec.loader is None:
            raise PluginError(f"无法构建插件模块加载器：{manifest['entry']}")
        mod = importlib.util.module_from_spec(spec)
        # dataclasses 等标准库在模块执行期间就需要按 __module__ 找到命名空间。
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
            instance = _instantiate_from_module(mod, manifest)
            if instance.service_id != pid:
                raise PluginError(
                    f"插件 service_id（{instance.service_id}）与清单 plugin_id（{pid}）不一致"
                )
            instance.plugin_version = str(manifest["version"])
        except Exception:
            sys.modules.pop(mod_name, None)
            raise
        if not register_module:
            sys.modules.pop(mod_name, None)

        meta = _read_installed_meta(plugin_dir)
        return instance, {"manifest": manifest, "meta": meta, "module_name": mod_name}

    def _read_local_catalog(self) -> dict[str, Any] | None:
        if not self.extensions_local_dir:
            return None
        path = self.extensions_local_dir / "catalog.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as err:
            logger.warning("读取本地插件市场 catalog.json 失败：%s", err)
            return None
        if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
            return None
        data["source"] = "local"
        return data

    async def fetch_catalog(self, *, force_remote: bool = False) -> dict[str, Any]:
        now = time.time()
        if not force_remote and self._catalog_cache and (now - self._catalog_cache[0]) < self.CATALOG_CACHE_TTL_SEC:
            return dict(self._catalog_cache[1])

        # 默认优先读取随开源仓库内置的本地 extensions/ 目录（零外网延迟、离线秒装）
        if not force_remote:
            local = self._read_local_catalog()
            if local is not None:
                local["fetched_at"] = now
                self._catalog_cache = (now, local)
                return dict(local)

        last_err = ""
        if self.catalog_url:
            try:
                safe_url = validate_remote_plugin_url(self.catalog_url, allow_local=self.allow_local_urls)
                timeout = aiohttp.ClientTimeout(total=8.0)
                async with self._download_session(timeout) as session:
                    raw = await _download_bytes_limited(session, safe_url, max_bytes=512 * 1024, allow_local=self.allow_local_urls)
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
                    raise PluginError("远程 catalog.json 格式无效")
                data["source"] = "remote"
                data["catalog_url"] = safe_url
                data["fetched_at"] = now
                self._catalog_cache = (now, data)
                return dict(data)
            except Exception as err:
                last_err = f"{type(err).__name__}：远端目录不可用"
                logger.info("远程拓展目录拉取失败，尝试回退本地 catalog.json：%s", last_err)

        local = self._read_local_catalog()
        if local is not None:
            local["fetched_at"] = now
            local["remote_error"] = last_err
            self._catalog_cache = (now, local)
            return dict(local)

        raise PluginError(f"无法获取拓展功能目录（{last_err or '未配置有效目录源'}）")

    async def install_from_catalog(self, plugin_id: str, *, expected_version: str = "") -> tuple[BaseIntegration, dict[str, Any]]:
        pid = validate_plugin_id(plugin_id)
        catalog = await self.fetch_catalog(force_remote=False)
        entry = next(
            (p for p in (catalog.get("plugins") or []) if isinstance(p, dict) and p.get("plugin_id") == pid),
            None,
        )
        if expected_version and (not entry or entry.get("version") != expected_version):
            raise PluginError("目录已变化，请刷新远端目录，核对版本后再安装")
        if entry is None:
            raise PluginError(f"插件市场中未找到插件：{pid}")
        if entry.get("status") != "available":
            raise PluginError(f"插件「{entry.get('display_name') or pid}」暂未发布（规划中）")
        files = entry.get("files")
        if not isinstance(files, list) or not files:
            raise PluginError(f"插件「{pid}」的市场清单缺少 files 校验列表")
        if len(files) > MAX_PLUGIN_FILES:
            raise PluginError(f"插件「{pid}」文件数量超过上限")

        base_raw_url = str(catalog.get("base_raw_url") or "").rstrip("/")
        if base_raw_url:
            base_raw_url = validate_remote_plugin_url(base_raw_url, allow_local=self.allow_local_urls).rstrip("/")

        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        total_bytes = 0
        with tempfile.TemporaryDirectory(prefix=f"dfy-plug-{pid}-", dir=str(self.plugins_dir)) as tmp:
            staging = Path(tmp) / pid
            staging.mkdir(parents=True, exist_ok=True)
            timeout = aiohttp.ClientTimeout(total=10.0)
            seen = set()
            async with self._download_session(timeout) as session:
                for f_item in files:
                    if not isinstance(f_item, dict):
                        raise PluginError("市场清单 files 条目格式无效")
                    rel = _validate_rel_path(str(f_item.get("path") or ""))
                    if rel.casefold() in seen or Path(rel).name == INSTALLED_META_NAME:
                        raise PluginError(f"插件清单包含重名或保留文件：{rel}")
                    seen.add(rel.casefold())
                    expected_sha = str(f_item.get("sha256") or "").strip().lower()
                    if not re.fullmatch("[0-9a-f]{64}", expected_sha):
                        raise PluginError(f"插件文件缺少合法 SHA-256 校验值：{rel}")

                    content: bytes | None = None
                    download_err = ""
                    prefer_local = (catalog.get("source") == "local")
                    if prefer_local and self.extensions_local_dir:
                        local_file = self.extensions_local_dir / pid / rel
                        if local_file.is_file():
                            content = local_file.read_bytes()

                    if content is None and base_raw_url:
                        file_url = f"{base_raw_url}/{pid}/{rel}"
                        try:
                            content = await _download_bytes_limited(session, file_url, allow_local=self.allow_local_urls)
                        except Exception as err:
                            download_err = str(err) if isinstance(err, PluginError) else type(err).__name__

                    if content is None and not prefer_local and self.extensions_local_dir:
                        local_file = self.extensions_local_dir / pid / rel
                        if local_file.is_file():
                            content = local_file.read_bytes()

                    if content is None:
                        raise PluginError(f"下载插件文件 {rel} 失败：{download_err or '无可用下载源'}")

                    total_bytes += len(content)
                    if total_bytes > MAX_PLUGIN_BYTES:
                        raise PluginError(f"插件总大小超过上限（{MAX_PLUGIN_BYTES // 1024} KiB）")

                    actual_sha = hashlib.sha256(content).hexdigest().lower()
                    if actual_sha != expected_sha:
                        raise PluginError(
                            f"插件文件 {rel} SHA-256 校验失败（预期 {expected_sha[:10]}…，实际 {actual_sha[:10]}…），已拒绝安装"
                        )

                    dst = staging / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(content)

            # 校验目录与包内清单一致后才能执行入口。
            manifest = _read_manifest(staging)
            if manifest["plugin_id"] != pid:
                raise PluginError(f"清单 plugin_id（{manifest['plugin_id']}）与目标（{pid}）不匹配")

            if manifest["version"] != entry.get("version"):
                raise PluginError("插件版本与目录不一致，请刷新目录")
            installed = self.plugins_dir / pid
            if (installed / MANIFEST_NAME).is_file():
                current = _read_manifest(installed)
                if is_newer_version(current["version"], manifest["version"]):
                    raise PluginError("目录版本低于已安装版本，已阻止降级，请刷新远端目录")

            meta = {
                "plugin_id": pid,
                "version": manifest["version"],
                "source": "catalog",
                "source_url": f"{base_raw_url}/{pid}" if base_raw_url else "local",
                "installed_at": time.time(),
            }
            _write_installed_meta(staging, meta)

            return self._install_verified(staging, pid)

    def install_from_zip_bytes(
        self,
        zip_bytes: bytes,
        *,
        source: str = "upload",
        source_url: str = "",
    ) -> tuple[BaseIntegration, dict[str, Any]]:
        if not zip_bytes:
            raise PluginError("插件压缩包为空")
        if len(zip_bytes) > MAX_PLUGIN_BYTES:
            raise PluginError(f"插件压缩包超过大小上限（{MAX_PLUGIN_BYTES // 1024} KiB）")
        try:
            zf_ctx = zipfile.ZipFile(io.BytesIO(zip_bytes))
        except zipfile.BadZipFile as err:
            raise PluginError("不是有效的 .zip 压缩包") from err

        self.plugins_dir.mkdir(parents=True, exist_ok=True)
        with zf_ctx as zf:
            entries = _normalize_zip_entries(zf)
            with tempfile.TemporaryDirectory(prefix="dfy-zip-", dir=str(self.plugins_dir)) as tmp:
                staging = Path(tmp) / "pkg"
                staging.mkdir(parents=True, exist_ok=True)
                for clean_rel, zi in entries:
                    dst = staging / clean_rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(zf.read(zi))

                manifest = _read_manifest(staging)
                pid = manifest["plugin_id"]

                meta = {
                    "plugin_id": pid,
                    "version": manifest["version"],
                    "source": source,
                    "source_url": source_url,
                    "installed_at": time.time(),
                }
                _write_installed_meta(staging, meta)

                return self._install_verified(staging, pid)

    async def install_from_url(self, url: str) -> tuple[BaseIntegration, dict[str, Any]]:
        safe_url = validate_remote_plugin_url(url, allow_local=self.allow_local_urls)
        timeout = aiohttp.ClientTimeout(total=15.0)
        async with self._download_session(timeout) as session:
            zip_bytes = await _download_bytes_limited(session, safe_url, max_bytes=MAX_PLUGIN_BYTES, allow_local=self.allow_local_urls)
        return self.install_from_zip_bytes(zip_bytes, source="url", source_url=urlparse(safe_url).hostname or "")

    def uninstall_plugin(self, plugin_id: str) -> None:
        pid = validate_plugin_id(plugin_id)
        target_dir = self.plugins_dir / pid
        if target_dir.is_symlink():
            raise PluginError("插件目录异常，无法卸载")
        if target_dir.exists():
            # 先移出发现范围；移动失败时保留原服务。
            removed = self.plugins_dir / f".{pid}.removed-{secrets.token_hex(6)}"
            target_dir.rename(removed)
            shutil.rmtree(removed, ignore_errors=True)
        _cleanup_plugin_modules(pid)
