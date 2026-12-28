"""服务器低峰定时巡检与候选补丁落盘控制器（Patrol Runner）。

核心纪律：
1. 单实例互斥锁：防止 systemd timer 与人工触发并发叠加占用 952 MiB VPS 内存；
2. 零直接覆写：所有候选验证在隔离沙箱完成，通过全部 7 层门禁的补丁导出为
   `runtime/rsi_lab/candidates/<candidate_id>.diff` 与 `.json`（可选保存为本地候选分支），
   绝不修改正在运行的源码工作区，也绝不自动向远端 `main` 推送；
3. 可观测落盘：每次巡检更新 `last_patrol.json` 与 `findings.json`，支持随时审阅与复查。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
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
from .sandbox import SandboxWorkspace


class PatrolLockError(RuntimeError):
    """已有巡检实例正在运行。"""


class PatrolLock:
    """基于 PID 文件的跨平台单实例巡检锁（自动清理已退出僵尸 PID）。"""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._acquired = False

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if pid == os.getpid():
            return True
        if os.name == "nt":
            # Windows 上 os.kill(pid, 0) 等价于向控制台进程组广播 CTRL_C_EVENT，必须改用 Win32 OpenProcess 检查
            try:
                import ctypes

                PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                STILL_ACTIVE = 259
                kernel32 = ctypes.windll.kernel32
                handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
                if not handle:
                    return False
                try:
                    code = ctypes.c_ulong(0)
                    if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                        return int(code.value) == STILL_ACTIVE
                    return True
                finally:
                    kernel32.CloseHandle(handle)
            except Exception:
                return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
                finally:
                    os.close(fd)
                self._acquired = True
                return
            except FileExistsError:
                try:
                    raw = self.lock_path.read_text(encoding="utf-8").strip()
                    old_pid = int(raw.splitlines()[0]) if raw else 0
                except Exception:
                    old_pid = 0
                if old_pid and self._pid_alive(old_pid):
                    raise PatrolLockError(f"巡检锁被活跃进程 PID={old_pid} 持有: {self.lock_path}")
                try:
                    self.lock_path.unlink()
                except FileNotFoundError:
                    pass
        raise PatrolLockError(f"无法获取巡检锁: {self.lock_path}")

    def release(self) -> None:
        if self._acquired:
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass
            self._acquired = False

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
            "accepted_count": len(self.accepted_candidates),
            "rejected_count": len(self.rejected_candidates),
            "accepted_candidates": list(self.accepted_candidates),
            "rejected_candidates": list(self.rejected_candidates),
            "errors": list(self.errors),
        }


def _git_meta(repo_root: Path) -> tuple[str, str]:
    def _run(args: list[str]) -> str:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            return proc.stdout.strip() if proc.returncode == 0 else ""
        except Exception:
            return ""

    return _run(["rev-parse", "--abbrev-ref", "HEAD"]) or "unknown", _run(["rev-parse", "--short=12", "HEAD"]) or "unknown"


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
    check = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
        cwd=str(repo_root),
        capture_output=True,
        check=False,
    )
    if check.returncode == 0:
        return branch_name

    with SandboxWorkspace(repo_root, prefer_git_worktree=True) as sb_root:
        if not sb_root or not (sb_root / ".git").exists():
            return ""
        steps = [
            ["git", "checkout", "-b", branch_name],
            ["git", "apply", "--whitespace=nowarn", str(diff_path)],
            ["git", "add", "--", *record.changed_files],
            [
                "git",
                "-c", "user.name=dafeiyu-rsi-lab",
                "-c", "user.email=rsi-lab@local",
                "commit",
                "-m",
                f"rsi(candidate): {ticket_id} ({record.candidate_id})",
            ],
        ]
        for cmd in steps:
            proc = subprocess.run(cmd, cwd=str(sb_root), capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                return ""
    return branch_name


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
        findings: list[DiagnosticFinding] = scan_codebase_diagnostics(repo_root)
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
