"""有限审批与撤回。评估器负责测试，Revision 负责磁盘内容，RsiLedger 负责激活与审计。"""
from __future__ import annotations

import json
from pathlib import Path
import re
import secrets
import time
from typing import TYPE_CHECKING, Sequence

from .test_report import binding, compare_runs, not_run, verify_preview_token
from .sandbox import SandboxWorkspace
from .evaluator import CodeEvaluator
from .ledger import RsiLedger
from .models import CandidateRecord, CandidateState, PatchEdit, ProblemTicket, RollbackOperation
from .patcher import PatchApplicationError, compute_patch_sha256
from .patrol import PatrolLock
from .revisions import RecoveryError, Revision, fingerprints, read_sources, revision_id

if TYPE_CHECKING:
    from .proposals import LimitedProposal, RsiProposalStore

MAX_LIMITED_CHANGED_FILES = 2
MAX_LIMITED_DIFF_LINES = 120
APPROVABLE = frozenset({"pending_review", "test_failed"})


# 按被改源码路径自动映射最相关的回归单测模块，确保沙箱测试又快又准
_FILE_REGRESSION_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("backends/codex_app_server.py", ("tests.test_quota_parsing", "tests.test_model_pipeline")),
    ("backends/agy_acp.py", ("tests.test_quota_parsing", "tests.test_model_pipeline")),
    ("runtime_hub.py", ("tests.test_model_pipeline", "tests.test_qq_private")),
    ("qq_chat_display.py", ("tests.test_qq_chat_display",)),
    ("integrations/manager.py", ("tests.test_extension_lifecycle",)),
    ("persona.py", ("tests.test_model_pipeline",)),
    ("api_resilience.py", ("tests.test_model_pipeline", "tests.test_rsi_promoted_fixes")),
    ("dynamic_router.py", ("tests.test_dynamic_router",)),
    ("reminder", ("tests.test_reminders", "tests.test_rsi_promoted_fixes")),
    ("context_budget.py", ("tests.test_context_budget", "tests.test_rsi_promoted_fixes")),
    ("context_policy.py", ("tests.test_context_policy",)),
    ("memory_graph.py", ("tests.test_memory_phase1", "tests.test_rsi_promoted_fixes")),
    ("memory_cues.py", ("tests.test_memory_phase1", "tests.test_rsi_promoted_fixes")),
    ("memory_backup.py", ("tests.test_memory_backup", "tests.test_backup_safety")),
    ("memory_", ("tests.test_memory_phase1", "tests.test_memory_phase2")),
    ("private_notebook.py", ("tests.test_private_notebook",)),
    ("notebook_learner.py", ("tests.test_private_notebook",)),
    ("life_engine.py", ("tests.test_life_engine",)),
    ("cognition.py", ("tests.test_cognition",)),
    ("companionship.py", ("tests.test_companionship",)),
    ("watch_tasks.py", ("tests.test_watch_storage",)),
    ("sticker", ("tests.test_sticker_catalog",)),
    ("self_updater.py", ("tests.test_self_updater",)),
    ("webui.py", ("tests.test_web_auth", "tests.test_rsi_promoted_fixes")),
    ("web_assets/", ("tests.test_web_auth",)),
    ("storage.py", ("tests.test_memory_phase1", "tests.test_rsi_promoted_fixes")),
    ("guardrails.py", ("tests.test_core",)),
)


def infer_regression_tests(changed_files: Sequence[str], repo_root: Path) -> list[str]:
    """每个文件至少匹配一个实际存在的回归模块，不能借其他文件的测试放行。"""
    selected = []
    for name in changed_files:
        candidates = [f"tests.test_{Path(name).stem}"]
        for pattern, modules in _FILE_REGRESSION_MAP:
            if pattern in name:
                candidates.extend(modules)
        available = [m for m in candidates if (repo_root / (m.replace(".", "/") + ".py")).is_file()]
        if not available:
            return []
        selected.extend(available)
    return list(dict.fromkeys(selected))


def _load(store: RsiProposalStore, pid: str, allowed: frozenset[str]) -> LimitedProposal:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pid):
        raise ValueError("非法提案标识")
    prop = store.get(pid)
    if prop is None:
        raise FileNotFoundError("提案不存在")
    if prop.status not in allowed:
        raise ValueError("提案状态已改变，请刷新后再操作")
    return prop


def _edits(prop: LimitedProposal) -> list[PatchEdit]:
    if compute_patch_sha256(prop.diff_text) != prop.patch_sha256:
        raise ValueError("保存的代码差异与提交审阅时不一致")
    return [PatchEdit(rel_path=e["path"], search=e["search"], replace=e["replace"]) for e in prop.edits]


def _enabled(store: RsiProposalStore, *, testing_id: str = "") -> None:
    settings = store.out_dir / "settings.json"
    if settings.exists():
        data = json.loads(settings.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("enabled", True) is not True or data.get("mode", "limited") != "limited":
            raise ValueError("有限自我改进已停用，不能批准上线")
    if any(p.status == "recovery_failed" or (p.status == "testing" and p.proposal_id != testing_id)
           for p in store.list_proposals()):
        raise ValueError("前次恢复尚未通过验证，已暂停上线，请先检查文件与备份")


def _check_candidate(
    root: Path, prop: LimitedProposal, evaluator: CodeEvaluator, *, compare: bool = False,
) -> tuple[Revision, CandidateRecord]:
    before = read_sources(root, prop.target_files)
    if prop.base_hashes and fingerprints(before) != prop.base_hashes:
        raise ValueError("提案生成后源码已变化，请重新生成并审阅")
    edits = _edits(prop)
    revision = Revision.prepare(before, edits, prop.patch_sha256)
    tests = infer_regression_tests(prop.target_files, root)
    if not tests:
        raise ValueError("未找到覆盖每个目标文件的回归测试，已取消上线")
    ticket = ProblemTicket(
        ticket_id=f"limited:{prop.proposal_id}", category=prop.change_type, title=prop.plain_title,
        description=prop.plain_what, target_files=tuple(prop.target_files), regression_tests=tuple(tests),
        max_changed_files=MAX_LIMITED_CHANGED_FILES, max_diff_lines=MAX_LIMITED_DIFF_LINES,
        require_baseline_fail=False,
    )
    deadline = time.perf_counter() + evaluator.test_timeout_sec
    evaluator.regression_deadline = deadline
    contract = evaluator.contract_for(root, ticket, model_id=prop.model_id, policy_id="limited")
    report, baseline, applied = evaluator.evaluate_candidate(
        source_root=root, ticket=ticket, contract=contract, edits=edits,
        model_id=prop.model_id, policy_id="limited",
    )
    labels = {"contract": "评估环境", "patch_apply": "补丁匹配", "guardrails": "安全护栏",
              "py_compile": "语法编译", "regression_suite": "回归测试"}
    for gate in report.gates:
        detail = "、".join(tests) if gate.name == "regression_suite" else ""
        prop.test_checks.append({"name": labels.get(gate.name, gate.name), "ok": gate.passed,
                                 "detail": detail or ("通过" if gate.passed else "未通过")})
    if evaluator.regression_checks:
        check = prop.test_checks[-1]
        check["candidate"] = evaluator.regression_checks
        check["baseline"] = []
        baseline_ok = True
        if compare:
            # 提案版与原版对照严格共享同一界面时限，避免总耗时翻倍
            remaining = deadline - time.perf_counter()
            if remaining <= 0.5:
                baseline_ok = False
                check["baseline"] = [not_run(m, "对照测试总时限已到，未运行原版对照") for m in tests]
            else:
                with SandboxWorkspace(root) as clean:
                    baseline_runner = CodeEvaluator(
                        python_executable=evaluator.python_executable,
                        test_timeout_sec=remaining,
                    )
                    baseline_runner.regression_deadline = deadline
                    baseline_ok, _, _ = baseline_runner.run_regression_suite(clean, regression_tests=tests)
                    check["baseline"] = baseline_runner.regression_checks
        comparison = compare_runs(check["baseline"], check["candidate"])
        check["comparison"] = comparison
        if compare and not baseline_ok:
            check["ok"] = False
            raise ValueError(f"{comparison['headline']}：{comparison['guidance']}")
    if not report.accepted:
        stage = prop.test_checks[-1]["name"] if prop.test_checks else "评估"
        comp = prop.test_checks[-1].get("comparison") if prop.test_checks else None
        if isinstance(comp, dict) and comp.get("headline"):
            raise ValueError(f"{comp['headline']}：{comp.get('guidance') or '未改写源码'}")
        cause = evaluator.regression_checks[-1]["reason"] if evaluator.regression_checks else "请查看验证详情"
        raise ValueError(f"{stage}未通过：{cause}，未改写源码")
    approved = {name: content.encode("utf-8") for name, content in applied.items()}
    if approved != revision.after or set(baseline) != set(before):
        raise ValueError("沙箱中的改动与审阅内容不一致，已取消上线")
    record = CandidateRecord(
        candidate_id=prop.proposal_id, experiment_id=f"limited_{prop.proposal_id}", ticket_id=ticket.ticket_id,
        author_meta_policy_id=contract.meta_policy_id, model_id=prop.model_id, round_index=1,
        patch_sha256=prop.patch_sha256, state=CandidateState.ACCEPTED, hypothesis=prop.plain_title,
        rationale=prop.plain_why, diff_text=prop.diff_text, changed_files=report.guardrails.changed_files,
        diff_lines=report.guardrails.diff_lines, eval_report=report, created_at=time.time(),
    )
    return revision, record


def _failure_message(error: Exception) -> str:
    if isinstance(error, PatchApplicationError):
        return "补丁已不适用，请基于当前源码重新生成"
    if isinstance(error, (ValueError, RecoveryError)) and not isinstance(error, (UnicodeError, json.JSONDecodeError)):
        return str(error)[:220]
    return f"验证或写入异常（{type(error).__name__}），请检查运行环境与可用备份"


def _save_status(store: RsiProposalStore, prop: LimitedProposal, status: str, message: str) -> None:
    if prop.status == "testing" and status in {"test_failed", "pending_review", "recovery_failed"}:
        # Keep bounded milestones without copying diagnostics, file contents or runner output.
        last = next((c for c in prop.test_checks if not c.get("ok")), {})
        summary = (last.get("comparison") or {}).get("headline") or last.get("name")
        event = {"at": time.time(), "status": status, "stage": summary or ""}
        prop.review_history = [*prop.review_history[-11:], event]
    prop.status = status
    prop.test_summary = message
    prop.updated_at = time.time()
    store.upsert(prop)


def test_and_deploy_proposal(
    *, repo_root: Path, store: RsiProposalStore, ledger: RsiLedger, proposal_id: str,
    python_executable: str | None = None, test_timeout_sec: float = 90.0,
    allow_restart: bool = False, preview: bool = False, verification_id: str | None = None,
) -> tuple[LimitedProposal, bool]:
    """仅批准待审或测试失败的提案，异常必须离开 testing 状态。"""
    root = Path(repo_root).resolve()
    with PatrolLock(store.out_dir / "patrol.lock"):
        _enabled(store)
        if ledger.unfinished_limited_rollbacks():
            raise ValueError("仍有未核实的撤回记录，已暂停审批")
        prop = _load(store, proposal_id, APPROVABLE)
        key = ""
        if preview or verification_id is not None:
            key = binding(root, prop.patch_sha256, infer_regression_tests(prop.target_files, root))
            if not preview:
                ok_token, token_reason = verify_preview_token(
                    prop.verification,
                    verification_id=str(verification_id or ""),
                    expected_binding=key,
                )
                if not ok_token:
                    # 源码漂移或报告过期时立即作废旧验证，避免界面继续展示失效的上线入口
                    if prop.verification and ("变化" in token_reason or "过期" in token_reason):
                        prop.verification = {}
                        prop.test_summary = token_reason
                        prop.updated_at = time.time()
                        store.upsert(prop)
                    raise ValueError(token_reason)
        prop.verification = {}
        prop.test_checks = []
        prop.backup_rel_dir = ""
        _save_status(store, prop, "testing", "正在隔离副本中验证补丁")
        try:
            evaluator = CodeEvaluator(python_executable=python_executable, test_timeout_sec=test_timeout_sec)
            revision, record = _check_candidate(root, prop, evaluator, compare=preview)
            _enabled(store, testing_id=proposal_id)
            current = _load(store, proposal_id, frozenset({"testing"}))
            if current.patch_sha256 != prop.patch_sha256 or current.edits != prop.edits:
                raise ValueError("验证期间提案已变化")
            revision.check_base(root)
            if key and binding(root, prop.patch_sha256, infer_regression_tests(prop.target_files, root)) != key:
                raise ValueError("验证期间源码或测试已变化，请重新测试")
            if preview:
                prop.verification = {"id": secrets.token_hex(16), "binding": key, "at": time.time()}
                _save_status(store, prop, "pending_review", "测试通过，等待确认上线。未改写源码")
                return prop, False
            prop.backup_rel_dir = f"deploy_backups/{proposal_id}-{secrets.token_hex(6)}"
            revision.save(store.out_dir / prop.backup_rel_dir, proposal_id)
            store.upsert(prop)
            with revision.transaction(root) as switch:
                with ledger.activation(
                    candidate_id=proposal_id, ticket_id=record.ticket_id, source="limited",
                    from_sha=revision_id(revision.before), to_sha=revision_id(revision.after),
                    patch_sha256=prop.patch_sha256, evaluated=record,
                ):
                    switch()
                    prop.deployed_at = time.time()
                    prop.test_checks.append({"name": "备份与文件复核", "ok": True, "detail": "逐文件一致"})
        except Exception as error:
            prop.deployed_at = 0.0
            failed = "recovery_failed" if isinstance(error, RecoveryError) else "test_failed"
            _save_status(store, prop, failed, _failure_message(error))
            return prop, False
        # 账本提交前始终保留 testing。此处落盘中断时由启动复核接管，不把已提交的激活误报为可重试。
        try:
            _save_status(store, prop, "deployed", "回归与写入复核通过，已保存回滚备份")
        except (OSError, ValueError) as error:
            raise ValueError("文件与激活记录已提交，提案状态未保存。请检查存储并重启服务复核，勿重复审批") from error
        return prop, False


def _backup(store: RsiProposalStore, prop: LimitedProposal) -> Revision:
    return Revision.load(
        out_dir=store.out_dir, backup_rel=prop.backup_rel_dir, proposal_id=prop.proposal_id,
        names=prop.target_files, edits=_edits(prop), patch_sha=prop.patch_sha256,
    )


def rollback_proposal(
    *, repo_root: Path, store: RsiProposalStore, proposal_id: str, allow_restart: bool = False,
    ledger: RsiLedger | None = None,
) -> tuple[LimitedProposal, bool]:
    """即使暂停生成也允许安全撤回。拒绝覆盖上线后的修改和不完整快照。"""
    root = Path(repo_root).resolve()
    with PatrolLock(store.out_dir / "patrol.lock"):
        prop = _load(store, proposal_id, frozenset({"deployed"}))
        revision = _backup(store, prop)
        revision.check_applied(root)
        ledger = ledger or RsiLedger(store.out_dir / "ledger.sqlite3")
        if ledger.unfinished_limited_rollbacks():
            raise ValueError("仍有未核实的撤回记录，请先确认恢复结果")
        op, created = ledger.begin_rollback(
            idempotency_key=f"limited_{proposal_id}_{secrets.token_hex(6)}", from_ref=proposal_id,
            to_ref=prop.backup_rel_dir, reason="人工撤回有限提案",
        )
        if not created:
            raise ValueError("重复回滚请求")
        try:
            with revision.transaction(root, reverse=True) as restore:
                restore()
                ledger.update_rollback_state(op.rollback_id, state="verifying")
                revision.check_base(root)
                prop.rolled_back_at = time.time()
                _save_status(store, prop, "rolled_back", "已撤回并逐文件核对上线前备份")
                ledger.update_rollback_state(op.rollback_id, state="verified", verification_detail="文件与原始备份一致")
        except Exception as error:
            prop.rolled_back_at = 0.0
            message = _failure_message(error)
            status = "recovery_failed" if isinstance(error, RecoveryError) else "deployed"
            _save_status(store, prop, status, "撤回失败：" + message)
            ledger.update_rollback_state(op.rollback_id, state="recovery_failed", verification_detail=message)
            raise ValueError(message) from error
        return prop, False


def _recover_rollback(store: RsiProposalStore, root: Path, ledger: RsiLedger, op: RollbackOperation) -> None:
    """只核对中断时留下的文件，不自动续写，也不把混合版本当成正常状态。"""
    prop = store.get(op.from_ref)
    if prop is None or prop.backup_rel_dir != op.to_ref:
        raise ValueError("未完成的撤回缺少对应提案或备份")
    try:
        revision = _backup(store, prop)
        files = read_sources(root, prop.target_files)
        if files == revision.before:
            status, state, message = "rolled_back", "verified", "已核实中断前撤回完成，文件与备份一致"
            prop.rolled_back_at = prop.rolled_back_at or op.updated_at
        elif files == revision.after:
            status, state, message = "deployed", "cancelled", "撤回中断，已核实文件仍为上线版本，可重新撤回"
            prop.rolled_back_at = 0.0
        else:
            raise ValueError("文件不一致")
    except (OSError, ValueError, KeyError, TypeError):
        status, state, message = "recovery_failed", "recovery_failed", "撤回中断，无法确认完整性，请核对源码与备份"
    _save_status(store, prop, status, message)
    ledger.update_rollback_state(op.rollback_id, state=state, verification_detail=message)


def recover_interrupted(store: RsiProposalStore, repo_root: Path, ledger: RsiLedger) -> None:
    """服务启动时辨别旧版卡住的测试与上次未完成的磁盘切换，绝不重放审批。"""
    with PatrolLock(store.out_dir / "patrol.lock"):
        for op in ledger.unfinished_limited_rollbacks():
            _recover_rollback(store, repo_root, ledger, op)
        activated = ledger.limited_activation_times()
        for prop in store.list_proposals():
            committed_at = activated.get((prop.proposal_id, prop.patch_sha256))
            # v0.53.1 在提交事务前写入 deployed。更早版本的备份目录没有随机后缀，也没有激活账本。
            if (prop.status == "deployed" and prop.backup_rel_dir.startswith(f"deploy_backups/{prop.proposal_id}-")
                    and committed_at is None):
                _save_status(store, prop, "recovery_failed", "缺少已提交的激活记录，请核对源码、备份与账本")
                continue
            if prop.status != "testing":
                continue
            if prop.backup_rel_dir:
                try:
                    revision = _backup(store, prop)
                    if committed_at is not None:
                        revision.check_applied(repo_root)
                        prop.deployed_at = committed_at
                        _save_status(store, prop, "deployed", "已核实上次激活记录与文件")
                        continue
                    revision.check_base(repo_root)
                except (OSError, ValueError, KeyError, TypeError):
                    _save_status(store, prop, "recovery_failed", "上次操作中断，无法确认完整性，请核对源码与备份")
                    continue
            _save_status(store, prop, "test_failed", "上次测试被中断，未自动重试，请重新确认")
