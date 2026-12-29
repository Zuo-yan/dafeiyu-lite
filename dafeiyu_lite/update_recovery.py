"""只依赖标准库。部署前保存这份恢复程序，升级后的应用即使不能导入也可恢复。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


MANAGED_TOP_ITEMS: tuple[str, ...] = (
    "VERSION",
    "README.md",
    "DEPLOY.md",
    "requirements.txt",
    "data/persona_v2.example.md",
    "data/group_reply_schema.json",
    "data/stickers_manifest.json",
    "dafeiyu_lite",
    "extensions",
    "scripts",
    "tests",
    "docs",
    "deploy",
)

ALWAYS_PROTECTED_TOP: frozenset[str] = frozenset({
    "runtime",
    ".venv",
    "venv",
    ".git",
    ".env",
    "__pycache__",
})

ALWAYS_PROTECTED_PREFIXES: tuple[str, ...] = (
    "runtime/",
    ".venv/",
    "venv/",
    ".git/",
    "data/stickers/",
    "data/persona_v2.md",
    "data/persona.md",
)

WEB_AUTH_REL_PATH = "dafeiyu_lite/web_auth.py"

def is_protected_rel_path(rel_path: str, *, allow_web_auth_update: bool = False) -> bool:
    norm = str(rel_path or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm or norm.startswith("/"):
        return True
    parts = norm.split("/")
    if any(p in ("", ".", "..", "__pycache__") for p in parts):
        return True
    if not any(norm == root or norm.startswith(root + "/") for root in MANAGED_TOP_ITEMS):
        return True
    if any(part == ".git" or part.startswith(".env") for part in parts):
        return True
    if parts[0] in ALWAYS_PROTECTED_TOP or parts[0].startswith(".env"):
        return True
    for pref in ALWAYS_PROTECTED_PREFIXES:
        if norm == pref.rstrip("/") or norm.startswith(pref):
            return True
    if not allow_web_auth_update and norm == WEB_AUTH_REL_PATH:
        return True
    if norm.endswith((".pyc", ".pyo", ".sqlite3", ".sqlite", ".db", ".pem", ".key")):
        return True
    return False


def _sync_file_atomic(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.upd-{secrets.token_hex(4)}"
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(128 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.chmod(0o600)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def checked_path(root: Path, rel: str) -> Path:
    if not rel or "\\" in rel or is_protected_rel_path(rel):
        raise ValueError("备份包含未受管或受保护的路径")
    target = root / rel
    if target.is_symlink() or target.resolve() != target:
        raise ValueError("恢复路径包含符号链接")
    return target


def restore_backup(root: Path, archive: Path, manifest: Path, *, written: dict | None = None) -> int:
    """先完整读取并校验归档，再逐文件替换。只清理本次部署写入且此后未变动的新增文件。"""
    if archive.is_symlink() or not archive.is_file():
        raise ValueError("找不到可信的代码备份")
    if written is None and manifest.is_file():
        data = json.loads(manifest.read_text(encoding="utf-8"))
        written = data if isinstance(data, dict) else {}
    restored = {}
    with tempfile.TemporaryDirectory(dir=manifest.parent, prefix="restore-") as folder:
        with tarfile.open(archive, "r:gz") as tf:
            for item in tf:
                if not item.isfile() or item.name in restored:
                    raise ValueError("备份结构异常")
                if item.name == WEB_AUTH_REL_PATH:
                    continue  # 旧归档仍可能带有自定义登录模块
                checked_path(root, item.name)
                tmp = Path(folder) / item.name
                tmp.parent.mkdir(parents=True, exist_ok=True)
                with tf.extractfile(item) as src, tmp.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                tmp.chmod(item.mode & 0o777)
                restored[item.name] = file_hash(tmp)
        if "VERSION" not in restored or "dafeiyu_lite/__init__.py" not in restored:
            raise ValueError("快照缺少版本文件或核心模块")
        for rel in restored:
            dest = checked_path(root, rel)
            dest.parent.mkdir(parents=True, exist_ok=True)
            _sync_file_atomic(Path(folder) / rel, dest)
        for rel, digest in (written or {}).items():
            if rel not in restored and not is_protected_rel_path(rel):
                dest = checked_path(root, rel)
                if dest.is_file() and file_hash(dest) == digest:
                    dest.unlink()
        write_json(manifest, restored)
    return len(restored)


def _readiness_ok(readiness: dict) -> bool:
    """校验结构化就绪状态：区分进程存活、QQ 连接与模型可用，且不因短暂额度未知/不可用误判失败。"""
    if readiness.get("process_alive") is False:
        return False
    if readiness.get("hub_started") is False:
        return False
    if readiness.get("startup_complete") is False:
        return False
    if readiness.get("model_usable") is False:
        return False
    if readiness.get("chat_ready") is False:
        return False
    if readiness.get("qq_required") is True and readiness.get("qq_connected") is False:
        return False
    return True


def _check_status_readiness(opener: urllib.request.OpenerDirector, port: int, expected: str) -> bool:
    """向本机 /api/status 核验聊天核心就绪状态，避免仅凭端口监听就认定可用；404 时兼容最小健康端点。"""
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/status", timeout=3) as resp:
            status_data = json.loads(resp.read(65536))
    except urllib.error.HTTPError as err:
        return err.code == 404
    except (OSError, ValueError):
        return False
    if not isinstance(status_data, dict):
        return False
    if "version" in status_data and status_data.get("version") != expected:
        return False
    readiness = status_data.get("readiness")
    if isinstance(readiness, dict):
        return _readiness_ok(readiness)
    return True


def poll_health(
    port: int,
    expected: str,
    previous_boot: str,
    timeout: float = 65,
    *,
    interval: float = 2.0,
) -> bool:
    deadline = time.monotonic() + timeout
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        try:
            with opener.open(f"http://127.0.0.1:{port}/api/self-updater/health", timeout=3) as resp:
                data = json.loads(resp.read(4096))
                if (isinstance(data, dict) and data.get("version") == expected
                        and isinstance(data.get("boot"), str) and data["boot"] and data["boot"] != previous_boot):
                    readiness = data.get("readiness")
                    if isinstance(readiness, dict):
                        if _readiness_ok(readiness):
                            return True
                    elif "chat_ready" in data or "model_usable" in data or "hub_started" in data:
                        if _readiness_ok(data):
                            return True
                    elif _check_status_readiness(opener, port, expected):
                        return True
        except (OSError, ValueError):
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))
    return False


def rsi_restart_status(root: Path) -> dict:
    path = root / "runtime" / "rsi_lab" / "restart.json"
    if not path.exists():
        return {}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if state["state"] in ("restarting", "recovering") and time.time() - float(state["updated_at"]) > 300:
            state.update(state="recovery_failed", message="重启健康检查超时，请人工检查服务与备份")
        return state
    except (OSError, ValueError, TypeError, KeyError):
        return {"state": "recovery_failed", "message": "无法读取重启健康检查状态"}


def _rsi_files(root: Path, request: dict) -> list[tuple[Path, Path, str, str]]:
    """独立恢复程序不能导入刚被替换的业务模块。只接受本轮绑定的快照和有限文件清单。"""
    pid, name = request["proposal_id"], request["backup"]
    if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pid)
            or not re.fullmatch(rf"{re.escape(pid)}(?:-[a-f0-9]{{12}})?", name)):
        raise ValueError("无效提案备份")
    folder = root / "runtime" / "rsi_lab" / "deploy_backups" / name
    manifest = folder / "manifest.json"
    if manifest.resolve() != manifest or file_hash(manifest) != request["manifest_hash"]:
        raise ValueError("提案备份清单已变化")
    data = json.loads(manifest.read_text(encoding="utf-8"))
    if data["proposal_id"] != pid or not 1 <= len(data["files"]) <= 2:
        raise ValueError("提案备份不完整")
    files = []
    for item in data["files"]:
        rel = item["rel_path"]
        if (not re.fullmatch(r"dafeiyu_lite/(?:[a-zA-Z0-9_]+/)*[a-zA-Z0-9_]+\.py", rel)
                or rel.lower().startswith(("dafeiyu_lite/rsi/", "dafeiyu_lite/web_auth.py",
                                           "dafeiyu_lite/api_secrets.py", "dafeiyu_lite/update_recovery.py"))):
            raise ValueError("恢复路径未获许可")
        src, dst = checked_path(folder, rel), checked_path(root, rel)
        if file_hash(src) != item["sha256"] or any(dst == old[1] for old in files):
            raise ValueError("备份损坏或重复")
        files.append((src, dst, item["sha256"], item.get("applied_sha256", "")))
    return files


def _run_rsi_watchdog(root: Path, request: dict) -> int:
    """只验证本轮应用或回滚。恢复后仍不健康时停止，不执行第二次回退。"""
    lab = root / "runtime" / "rsi_lab"
    state = rsi_restart_status(root)
    if not state.get("operation") or state["operation"] != request.get("operation"):
        return 1

    def finish(status: str, message: str) -> None:
        state.update(state=status, message=message, updated_at=time.time())
        write_json(lab / "restart.json", state)

    try:
        recovering = request["action"] != "deploy"
        healthy = poll_health(request["port"], request["expected"], request["boot"])
        files = _rsi_files(root, request)
        if any(file_hash(dst) != (old if recovering else new) for _, dst, old, new in files):
            raise ValueError("重启期间源码发生变化")
        if healthy:
            if request["action"] == "recover":
                finish("restored", "新代码启动失败，已还原提案前的文件并通过重启健康检查")
            else:
                finish("verified", "重启后服务健康，文件与本次操作一致")
            return 0
        if recovering:
            raise RuntimeError("恢复后服务健康检查失败")
        # 首次部署未通过。全部文件及备份均已校验，写入前再核对每个目标。
        with tempfile.TemporaryDirectory(dir=lab) as tmp:
            saved = []
            try:
                for i, (src, dst, old, new) in enumerate(files):
                    copy = Path(tmp) / str(i)
                    shutil.copy2(dst, copy)
                    if file_hash(copy) != new or file_hash(dst) != new or file_hash(src) != old:
                        raise ValueError("恢复时检测到并发修改")
                    _sync_file_atomic(src, dst)
                    saved.append((copy, dst, old))
                if any(file_hash(dst) != old for _, dst, old, _ in files):
                    raise ValueError("恢复后校验失败")
            except Exception:
                for copy, dst, old in reversed(saved):
                    if dst.is_file() and file_hash(dst) == old:
                        _sync_file_atomic(copy, dst)
                raise
        finish("recovering", "启动未通过，已恢复原文件，正等待恢复后健康检查")
        write_json(root / "runtime" / "updater" / "restart.request", dict(request, action="recover"))
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        finish("recovery_failed", "无法确认提案恢复或服务健康，已停止自动操作，请核对源码与备份")
        return 1


def run_watchdog(root: Path) -> int:
    """由固定的 systemd 单元调用。该进程与机器人同用户，不执行配置中的命令。"""
    folder = root / "runtime" / "updater"
    request = json.loads((folder / "active.json").read_text(encoding="utf-8"))
    if request.get("kind") == "rsi":
        return _run_rsi_watchdog(root, request)
    state_path = folder / "state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    recovering = request.get("recovering", False)
    try:
        ok = poll_health(request["port"], request["expected"], request["boot"])
        if ok:
            status = "rolled_back" if recovering else "deployed"
            state.update(status=status, stage=status, running=False, local_version=request["expected"],
                         stage_message="已回滚并通过健康检查" if recovering else "已重启并通过健康检查")
        elif recovering:
            raise RuntimeError("回滚后服务仍未就绪，请人工检查")
        else:
            name = request["backup"]
            if name != Path(name).name:
                raise ValueError("无效的备份路径")
            restore_backup(root, folder / "backups" / name, folder / "managed_files.json")
            state.update(skipped_sha=state.get("last_applied_sha"), last_applied_sha="", needs_reclone=True,
                         ready_to_deploy=False, running=False, stage="restarting", status="restarting",
                         pending_commits=[], last_remote_sha="", behind_count=0, last_verify_report={},
                         last_error="新版本未通过健康检查，已恢复代码并暂停该提交",
                         stage_message="正在重启旧版本", last_checked_at=time.time())
            request.update(recovering=True, expected=(root / "VERSION").read_text().strip())
            history = state.setdefault("history", [])
            if history and history[0].get("action") == "deploy" and history[0].get("backup") == name:
                history[0].update(ok=False, summary="重启健康检查未通过")
            history.insert(0, {"ts": time.time(), "trigger": "watchdog", "action": "rollback",
                               "ok": True, "to_version": request["expected"], "backup": name,
                               "summary": "新版本健康检查失败，已恢复代码快照"})
            del history[15:]
            write_json(state_path, dict(state, updated_at=time.time()))
            write_json(folder / "restart.request", request)
            return 0
    except Exception as err:
        state.update(status="rollback_failed", stage="failed", running=False,
                     stage_message="恢复失败，请检查服务日志", last_error=str(err)[:220])
    write_json(state_path, dict(state, updated_at=time.time()))
    return int(state["status"] == "rollback_failed")


if __name__ == "__main__":
    raise SystemExit(run_watchdog(Path(sys.argv[1]).resolve()))
