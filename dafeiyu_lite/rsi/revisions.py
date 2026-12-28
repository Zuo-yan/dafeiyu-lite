"""有限审批的文件快照。全部验证后才切换，保留其他写入者的后续修改。"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import time

from ..update_recovery import checked_path, write_json
from .guardrails import is_rsi_protected_path
from .models import PatchEdit
from .patcher import apply_edits_in_memory, compute_patch_sha256, render_unified_diff


class RecoveryError(RuntimeError):
    """异常退出后无法确认全部文件已经恢复，须暂停后续上线。"""


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprints(files: dict[str, bytes]) -> dict[str, str]:
    return {path: digest(data) for path, data in files.items()}


def revision_id(files: dict[str, bytes]) -> str:
    return digest(json.dumps(fingerprints(files), sort_keys=True).encode())


def _target(root: Path, name: str) -> Path:
    if (is_rsi_protected_path(name) or not name.startswith("dafeiyu_lite/")
            or not name.endswith(".py") or name != name.strip()):
        raise ValueError("有限提案只允许修改未受保护的 Python 源文件")
    return checked_path(root, name)


def read_sources(root: Path, names: Sequence[str]) -> dict[str, bytes]:
    files = {}
    for rel in names:
        path = _target(root, rel)
        if not path.is_file() or path.stat().st_size > 1_000_000:
            raise ValueError(f"{rel} 已不存在或大小异常，请重新生成提案")
        files[rel] = path.read_bytes()
    if not files or len(files) != len(names):
        raise ValueError("变更文件清单为空或重复")
    return files


def _verify(root: Path, expected: dict[str, bytes]) -> None:
    for name, content in expected.items():
        path = _target(root, name)
        if not path.is_file() or path.read_bytes() != content:
            raise ValueError(f"{name} 已有后续修改或不存在，已停止覆盖")


def _replace(path: Path, expected: bytes, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.rsi-{secrets.token_hex(6)}")
    try:
        with tmp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        shutil.copymode(path, tmp)
        if path.is_symlink() or path.resolve() != path or path.read_bytes() != expected:
            raise ValueError(f"{path.name} 在验证期间发生变化，已停止覆盖")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class Revision:
    """同一组路径的原始字节、经审批的目标字节及规范化差异。"""

    before: dict[str, bytes]
    after: dict[str, bytes]
    patch_sha: str

    @classmethod
    def prepare(cls, before: dict[str, bytes], edits: Sequence[PatchEdit], patch_sha: str) -> Revision:
        if not edits or {edit.rel_path for edit in edits} != before.keys():
            raise ValueError("变更与提案文件清单不一致")
        base = {k: v.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n") for k, v in before.items()}
        after = apply_edits_in_memory(base, list(edits))
        diff = render_unified_diff(base, after)
        if not diff or compute_patch_sha256(diff) != patch_sha or any(base[k] == after[k] for k in base):
            raise ValueError("差异与审批时不一致，请基于当前代码重新生成提案")
        return cls(before, {k: text.encode("utf-8") for k, text in after.items()}, patch_sha)

    def save(self, folder: Path, proposal_id: str) -> None:
        if folder.resolve() != folder:
            raise ValueError("备份目录包含符号链接")
        folder.mkdir(mode=0o700, parents=True, exist_ok=False)
        records = []
        for name, data in self.before.items():
            target = _target(folder, name)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            records.append({"rel_path": name, "sha256": digest(data), "applied_sha256": digest(self.after[name])})
        _verify(folder, self.before)
        write_json(folder / "manifest.json", {
            "proposal_id": proposal_id, "created_at": time.time(), "patch_sha256": self.patch_sha, "files": records,
        })

    @classmethod
    def load(cls, *, out_dir: Path, backup_rel: str, proposal_id: str, names: Sequence[str],
             edits: Sequence[PatchEdit], patch_sha: str) -> Revision:
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", proposal_id) or not re.fullmatch(
                rf"deploy_backups/{re.escape(proposal_id)}(?:-[a-f0-9]{{12}})?", backup_rel)):
            raise ValueError("回滚备份与提案不匹配")
        folder = out_dir / backup_rel
        manifest_path = folder / "manifest.json"
        if manifest_path.resolve() != manifest_path or not manifest_path.is_file():
            raise ValueError("回滚备份清单不存在或路径异常")
        doc = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or doc.get("proposal_id") != proposal_id or doc.get("patch_sha256", patch_sha) != patch_sha:
            raise ValueError("回滚备份的提案标识或补丁摘要不匹配")
        items = doc.get("files")
        if (not isinstance(items, list) or len(items) != len(names) or not all(isinstance(x, dict) for x in items)
                or {item.get("rel_path") for item in items} != set(names)):
            raise ValueError("回滚备份文件清单不完整")
        original = read_sources(folder, names)
        for item in items:
            if item.get("sha256") != digest(original[item["rel_path"]]):
                raise ValueError("回滚备份内容校验失败")
        # 旧版本只保存原始摘要，使用原补丁重建应有的已上线内容，不盲目覆盖。
        revision = cls.prepare(original, edits, patch_sha)
        for item in items:
            applied = digest(revision.after[item["rel_path"]])
            if item.get("applied_sha256", applied) != applied:
                raise ValueError("已应用文件摘要与提案不一致")
        return revision

    def check_base(self, root: Path) -> None:
        _verify(root, self.before)

    def check_applied(self, root: Path) -> None:
        _verify(root, self.after)

    @contextmanager
    def transaction(self, root: Path, *, reverse: bool = False) -> Iterator[Callable[[], None]]:
        """外层覆盖账本提交时段。失败只撤销本次已经写入且未再变化的文件。"""
        initial, target = (self.after, self.before) if reverse else (self.before, self.after)
        written = []

        def switch() -> None:
            _verify(root, initial)
            for name, data in target.items():
                compile(data, name, "exec", dont_inherit=True)
            for name, data in target.items():
                _replace(_target(root, name), initial[name], data)
                written.append(name)
            _verify(root, target)

        try:
            yield switch
        except BaseException:
            failed = []
            for name in reversed(written):
                try:
                    _replace(_target(root, name), target[name], initial[name])
                    _verify(root, {name: initial[name]})
                except (OSError, ValueError):
                    failed.append(name)
            if failed:
                raise RecoveryError("无法确认已恢复的文件：" + "、".join(failed))
            raise
