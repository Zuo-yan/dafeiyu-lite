"""服务器低峰定时巡检与候选补丁落盘控制器（Patrol Runner）。

核心纪律：
1. 单实例互斥锁：防止 systemd timer 与人工触发并发叠加占用 952 MiB VPS 内存；
2. 零直接覆写：所有候选验证在隔离沙箱完成，通过全部 7 层门禁的补丁导出为
   `runtime/rsi_lab/candidates/<candidate_id>.diff` 与 `.json`（可选保存为本地候选分支），
   绝不修改正在运行的源码工作区，也绝不自动向远端 `main` 推送；
3. 可观测落盘：每次巡检更新 `last_patrol.json` 与 `findings.json`，支持随时审阅与复查。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from .diagnostics import DiagnosticFinding, scan_codebase_diagnostics
from .engine import CodeRsiEngine, ExperimentRunResult
from .evaluator import CodeEvaluator
from .ledger import RsiLedger
from .models import CandidateRecord, MetaPolicy, ProblemTicket
from .proposer import BUILTIN_META_POLICIES, PatchProvider
from .patcher import compute_patch_sha256, render_unified_diff
from .sandbox import SandboxWorkspace, read_files_snapshot, resolve_git_head_sha, source_digest


class PatrolLockError(RuntimeError):
    """已有巡检实例正在运行。"""


class PatrolLock:
    """进程退出时由操作系统自动解锁，避免检查 PID 再删除锁文件造成竞争。"""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            raise PatrolLockError("当前任务已持有巡检锁")
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(fd)
            raise PatrolLockError("另一个自我改进任务正在执行，请稍后重试") from error
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> "PatrolLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


@dataclass(slots=True)
class PatrolSummary:
    """一次巡检的结构化落盘汇总。"""

    started_at: float
    finished_at: float
    git_branch: str
    git_head: str
    version: str
    findings_total: int
    findings_by_severity: dict[str, int]
    tickets_attempted: int = 0
    accepted_candidates: list[dict[str, Any]] = field(default_factory=list)
    simulations: list[dict[str, Any]] = field(default_factory=list)
    rejected_candidates: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    mode: str = "scan"

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_sec": round(max(0.0, self.finished_at - self.started_at), 2),
            "git_branch": self.git_branch,
            "git_head": self.git_head,
            "version": self.version,
            "mode": self.mode,
            "findings_total": self.findings_total,
            "findings_by_severity": dict(self.findings_by_severity),
            "tickets_attempted": self.tickets_attempted,
            "simulations": list(self.simulations),
            "accepted_count": len(self.accepted_candidates),
            "rejected_count": len(self.rejected_candidates),
            "accepted_candidates": list(self.accepted_candidates),
            "rejected_candidates": list(self.rejected_candidates),
            "errors": list(self.errors),
        }


_GIT_META_LOCK = threading.RLock()
_GIT_META_CACHE: dict[Path, tuple[float, tuple[int, int, int, int, int, int], tuple[str, str]]] = {}
_GIT_META_TTL_SEC = 5.0
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{12,64}$")


def clear_git_meta_cache() -> None:
    """清空 Git 元数据缓存（用于测试或分支切换后强制重读）。"""
    with _GIT_META_LOCK:
        _GIT_META_CACHE.clear()


def _resolve_git_dirs(repo_root: Path) -> tuple[Path | None, Path | None]:
    """解析普通仓库与 git worktree 的 (git_dir, common_dir)，零子进程。"""
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git, dot_git
    if dot_git.is_file():
        try:
            first = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            if first.startswith("gitdir:"):
                raw = first[len("gitdir:"):].strip()
                git_dir = Path(raw)
                if not git_dir.is_absolute():
                    git_dir = (repo_root / git_dir).resolve()
                common_dir = git_dir
                cd_file = git_dir / "commondir"
                if cd_file.is_file():
                    cd_raw = cd_file.read_text(encoding="utf-8", errors="replace").strip()
                    if cd_raw:
                        cd_path = Path(cd_raw)
                        common_dir = cd_path if cd_path.is_absolute() else (git_dir / cd_path).resolve()
                return git_dir, common_dir
        except OSError:
            return None, None
    return None, None


def _stat_pair(path: Path | None) -> tuple[int, int]:
    if path is None:
        return (-1, -1)
    try:
        st = path.stat()
        return (st.st_size, st.st_mtime_ns)
    except OSError:
        return (-1, -1)


def _lookup_packed_ref(common_dir: Path, ref_name: str) -> str:
    packed = common_dir / "packed-refs"
    if not packed.is_file():
        return ""
    try:
        for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("^"):
                continue
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1].strip() == ref_name and _HEX_SHA_RE.fullmatch(parts[0].strip()):
                return parts[0].strip()[:12]
    except OSError:
        return ""
    return ""


def _read_git_meta_fast(repo_root: Path) -> tuple[tuple[str, str] | None, tuple[int, int, int, int, int, int]]:
    """纯 Python 读取 .git/HEAD 与目标引用，避免正常状态查询派生 Git 子进程。"""
    git_dir, common_dir = _resolve_git_dirs(repo_root)
    if git_dir is None or common_dir is None:
        return ("unknown", "unknown"), (-1, -1, -1, -1, -1, -1)
    head_file = git_dir / "HEAD"
    head_stat = _stat_pair(head_file)
    if head_stat == (-1, -1):
        return ("unknown", "unknown"), (*head_stat, -1, -1, -1, -1)
    try:
        head_raw = head_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None, (*head_stat, -1, -1, -1, -1)
    if head_raw.startswith("ref:"):
        ref_name = head_raw[4:].strip()
        branch = ref_name[len("refs/heads/"):] if ref_name.startswith("refs/heads/") else ref_name
        ref_file = common_dir / ref_name
        if not ref_file.is_file():
            alt_ref = git_dir / ref_name
            if alt_ref.is_file():
                ref_file = alt_ref
        ref_stat = _stat_pair(ref_file)
        packed_stat = _stat_pair(common_dir / "packed-refs")
        sig = (*head_stat, *ref_stat, *packed_stat)
        sha = ""
        if ref_stat != (-1, -1):
            try:
                raw_sha = ref_file.read_text(encoding="utf-8", errors="replace").strip()
                if _HEX_SHA_RE.fullmatch(raw_sha):
                    sha = raw_sha[:12]
            except OSError:
                sha = ""
        if not sha:
            sha = _lookup_packed_ref(common_dir, ref_name)
        if sha:
            return (branch or "unknown", sha), sig
        return None, sig
    if _HEX_SHA_RE.fullmatch(head_raw):
        sig = (*head_stat, -1, -1, -1, -1)
        return ("HEAD", head_raw[:12]), sig
    return None, (*head_stat, -1, -1, -1, -1)


def _git_meta(repo_root: Path, *, use_cache: bool = True) -> tuple[str, str]:
    root = Path(repo_root).resolve()
    now = time.monotonic()
    fast_val, sig = _read_git_meta_fast(root)
    if use_cache:
        with _GIT_META_LOCK:
            cached = _GIT_META_CACHE.get(root)
            if cached is not None:
                cached_at, cached_sig, cached_meta = cached
                if cached_sig == sig and (now - cached_at) < _GIT_META_TTL_SEC:
                    return cached_meta
    if fast_val is not None:
        with _GIT_META_LOCK:
            _GIT_META_CACHE[root] = (now, sig, fast_val)
        return fast_val

    # 兜底：仅在非标准 Git 引用后端（如 reftable）下回退 git rev-parse
    try:
        proc_branch = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        proc_head = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        branch = proc_branch.stdout.strip() if proc_branch.returncode == 0 else "unknown"
        head = proc_head.stdout.strip()[:12] if proc_head.returncode == 0 else "unknown"
        result = (branch or "unknown", head or "unknown")
    except Exception:
        result = ("unknown", "unknown")
    with _GIT_META_LOCK:
        _GIT_META_CACHE[root] = (now, sig, result)
    return result


def _read_version(repo_root: Path) -> str:
    vp = Path(repo_root) / "VERSION"
    if vp.is_file():
        return vp.read_text(encoding="utf-8").strip()
    return "unknown"


def export_verified_candidate(
    *,
    out_dir: Path,
    ticket: ProblemTicket,
    record: CandidateRecord,
    git_head: str,
    save_local_branch: bool = False,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """将通过全部 7 门禁的候选补丁落盘为可复审 `.diff` + `.json`（可选保存为本地候选分支）。"""
    report = record.eval_report
    if (not report or not report.accepted or report.contract.task_id != ticket.ticket_id
            or compute_patch_sha256(record.diff_text) != record.patch_sha256):
        raise ValueError("缺少匹配的候选验证记录")
    if report.contract.simulation:
        return {"candidate_id": record.candidate_id, "ticket_id": ticket.ticket_id,
                "simulation": True, "state": "accepted", "local_branch": "", "diff_file": "",
                "note": "仅验证人工注入的故障，不导出补丁或候选分支"}
    cand_dir = Path(out_dir) / "candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)

    safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", record.candidate_id)
    diff_path = cand_dir / f"{safe_id}.diff"
    meta_path = cand_dir / f"{safe_id}.json"

    diff_path.write_text(record.diff_text, encoding="utf-8", newline="\n")

    local_branch = ""
    if save_local_branch and repo_root is not None and (Path(repo_root) / ".git").exists():
        local_branch = _save_candidate_to_local_branch(
            repo_root=Path(repo_root),
            ticket_id=ticket.ticket_id,
            record=record,
            diff_path=diff_path,
        )

    payload = {
        "candidate_id": record.candidate_id,
        "experiment_id": record.experiment_id,
        "ticket_id": ticket.ticket_id,
        "ticket_title": ticket.title,
        "category": ticket.category,
        "state": str(record.state),
        "meta_policy_id": record.author_meta_policy_id,
        "model_id": record.model_id,
        "round_index": record.round_index,
        "patch_sha256": record.patch_sha256,
        "base_git_head": git_head,
        "diff_lines": record.diff_lines,
        "changed_files": list(record.changed_files),
        "hypothesis": record.hypothesis,
        "rationale": record.rationale,
        "benchmark": (
            record.eval_report.benchmark.to_dict()
            if (record.eval_report is not None and record.eval_report.benchmark is not None)
            else None
        ),
        "diff_file": str(diff_path),
        "local_branch": local_branch,
        "branch_saved": bool(local_branch),
        "branch_note": "已验证并保存本地分支" if local_branch else (
            "未能验证候选分支，仅保留补丁" if save_local_branch else "未请求导出分支"
        ),
        "created_at": time.time(),
    }
    meta_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _save_candidate_to_local_branch(
    *,
    repo_root: Path,
    ticket_id: str,
    record: CandidateRecord,
    diff_path: Path,
) -> str:
    """在临时 worktree 中把已通过验证的补丁提交到本地候选分支（绝不修改当前工作区，绝不 push）。"""
    safe_ticket = re.sub(r"[^a-zA-Z0-9_-]+", "-", ticket_id).strip("-")[:32] or "ticket"
    branch_name = f"rsi-candidate/{safe_ticket}-{record.patch_sha256[:8]}"
    contract = record.eval_report.contract
    if contract.simulation or resolve_git_head_sha(repo_root) != contract.base_sha:
        return ""

    def git(cwd: Path, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=45, check=True).stdout.strip()

    # 在 detached HEAD 上应用、核对并提交后再发布分支，失败不能留下指向基线的空分支。
    try:
        with SandboxWorkspace(repo_root, base_sha=contract.base_sha, prefer_git_worktree=True) as sb_root:
            if not (sb_root / ".git").exists():
                return ""
            before = read_files_snapshot(sb_root, contract.allowed_files)
            if source_digest(before) != contract.source_digest:
                return ""
            crlf = set()
            for rel in record.changed_files:
                if rel not in before:
                    return ""
                path = sb_root / rel
                if b"\r\n" in path.read_bytes():
                    crlf.add(rel)
                    path.write_text(before[rel], encoding="utf-8", newline="\n")
            git(sb_root, "-c", "core.autocrlf=false", "apply", "--whitespace=nowarn", str(diff_path.resolve()))
            after = read_files_snapshot(sb_root, contract.allowed_files)
            if compute_patch_sha256(render_unified_diff(before, after)) != record.patch_sha256:
                return ""
            for rel in crlf:
                (sb_root / rel).write_text(after[rel], encoding="utf-8", newline="\r\n")
            git(sb_root, "add", "--", *record.changed_files)
            tree = git(sb_root, "write-tree")
            if tree == git(sb_root, "rev-parse", "HEAD^{tree}"):
                return ""
            ref = f"refs/heads/{branch_name}"
            if not git(sb_root, "branch", "--list", branch_name):
                git(sb_root, "-c", "user.name=dafeiyu-rsi-lab", "-c", "user.email=rsi-lab@local",
                    "commit", "-m", f"rsi(candidate): {ticket_id} ({record.candidate_id})")
                if git(sb_root, "rev-parse", "HEAD^{tree}") != tree:
                    return ""
                git(sb_root, "branch", branch_name, "HEAD")
            if (git(sb_root, "rev-parse", ref + "^") != contract.base_sha
                    or git(sb_root, "rev-parse", ref + "^{tree}") != tree):
                return ""
            return branch_name
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


async def run_rsi_patrol(
    *,
    repo_root: Path,
    out_dir: Path,
    db_path: Path,
    tickets: Sequence[ProblemTicket] = (),
    overlays_by_ticket: Mapping[str, Mapping[str, str]] | None = None,
    provider: PatchProvider | None = None,
    meta_policy: MetaPolicy | None = None,
    max_rounds: int = 2,
    save_local_branch: bool = False,
    python_executable: str | None = None,
    test_timeout_sec: float = 90.0,
) -> PatrolSummary:
    """执行一次完整的服务器 RSI 巡检（带单实例锁、静态体检、可选实装模型闭环与产物落盘）。"""
    repo_root = Path(repo_root).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = Path(db_path).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)

    started_at = time.time()
    git_branch, git_head = _git_meta(repo_root)
    version = _read_version(repo_root)

    with PatrolLock(out_dir / "patrol.lock"):
        findings: list[DiagnosticFinding] = await asyncio.to_thread(scan_codebase_diagnostics, repo_root)
        by_sev: dict[str, int] = {}
        for f in findings:
            by_sev[f.severity] = by_sev.get(f.severity, 0) + 1

        (out_dir / "findings.json").write_text(
            json.dumps(
                {
                    "scanned_at": time.time(),
                    "git_branch": git_branch,
                    "git_head": git_head,
                    "version": version,
                    "count": len(findings),
                    "by_severity": by_sev,
                    "findings": [f.to_dict() for f in findings],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        summary = PatrolSummary(
            started_at=started_at,
            finished_at=started_at,
            git_branch=git_branch,
            git_head=git_head,
            version=version,
            findings_total=len(findings),
            findings_by_severity=by_sev,
            mode="live" if (provider is not None and tickets) else "scan",
        )

        if provider is not None and tickets:
            ledger = RsiLedger(db_path)
            policy = meta_policy or BUILTIN_META_POLICIES["m1_structured_surgical"]
            evaluator = CodeEvaluator(
                python_executable=python_executable,
                test_timeout_sec=test_timeout_sec,
            )
            engine = CodeRsiEngine(
                source_root=repo_root,
                ledger=ledger,
                evaluator=evaluator,
            )
            for ticket in tickets:
                summary.tickets_attempted += 1
                try:
                    res: ExperimentRunResult = await engine.run_ticket(
                        ticket=ticket,
                        provider=provider,
                        meta_policy=policy,
                        max_rounds=max_rounds,
                        overlay_files=(overlays_by_ticket or {}).get(ticket.ticket_id),
                    )
                    if res.status == "accepted" and res.accepted_candidate is not None:
                        exported = export_verified_candidate(
                            out_dir=out_dir,
                            ticket=ticket,
                            record=res.accepted_candidate,
                            git_head=git_head,
                            save_local_branch=save_local_branch,
                            repo_root=repo_root,
                        )
                        if exported.get("simulation"):
                            summary.simulations.append(exported)
                        else:
                            summary.accepted_candidates.append(exported)
                    else:
                        last_cand = res.candidates[-1] if res.candidates else None
                        reason = (
                            res.precondition_detail
                            or (last_cand.eval_report.reason if (last_cand and last_cand.eval_report) else "")
                            or res.status
                        )
                        summary.rejected_candidates.append(
                            {
                                "experiment_id": res.experiment_id,
                                "candidate_id": last_cand.candidate_id if last_cand else "",
                                "ticket_id": ticket.ticket_id,
                                "status": res.status,
                                "state": str(last_cand.state) if last_cand else res.status,
                                "rounds": len(res.candidates),
                                "reason": str(reason)[:280],
                            }
                        )
                except Exception as err:
                    summary.errors.append(f"{ticket.ticket_id}: {err}")

        summary.finished_at = time.time()
        (out_dir / "last_patrol.json").write_text(
            json.dumps(summary.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return summary
