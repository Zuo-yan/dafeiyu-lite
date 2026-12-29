"""dafeiyu-lite 实验性代码级自我改进引擎（Code-Level RSI Lab）。

继承 QQBridge Prompt-RSI 的核心工程纪律（契约锁定、独立评估、不可变归因、事务账本与恢复验证），
将其升级为面向 Python 源码的隔离沙箱自修、性能优化与 Level-2 元策略实验框架。
"""

from __future__ import annotations

from .models import (
    CONTRACT_VERSION,
    BenchmarkComparison,
    CandidateRecord,
    CandidateState,
    EnvironmentContract,
    EvalReport,
    GuardrailReport,
    GuardrailViolation,
    MetaPolicy,
    PatchEdit,
    PatchProposal,
    ProblemTicket,
    RollbackOperation,
)
from .guardrails import RSI_PROTECTED_PREFIXES, evaluate_guardrails, is_rsi_protected_path
from .patcher import apply_edits_to_tree, compute_patch_sha256, parse_patch_proposal, render_unified_diff
from .sandbox import SandboxWorkspace
from .evaluator import CodeEvaluator
from .ledger import RsiLedger
from .proposer import (
    BUILTIN_META_POLICIES,
    CallablePatchProvider,
    PatchProvider,
    ReplayPatchProvider,
    build_proposal_prompt,
    build_repair_prompt,
)
from .engine import CodeRsiEngine, MetaPolicyBatchReport, VerifiedRollbackController
from .diagnostics import DiagnosticFinding, scan_codebase_diagnostics
from .agy_provider import AgyAcpPatchProvider, resolve_agy_binary, resolve_best_rsi_model, resolve_default_agy_model
from .feedback import ChatFeedbackItem, RsiFeedbackStore, detect_chat_feedback, infer_hint_files
from .patrol import PatrolLock, PatrolLockError, PatrolSummary, clear_git_meta_cache, export_verified_candidate, run_rsi_patrol
from .proposals import (
    CHANGE_TYPE_LABELS,
    LimitedProposal,
    RsiProposalStore,
    evaluate_proposal_applicability,
    generate_limited_proposals,
    rollback_proposal,
    test_and_deploy_proposal,
)
from .webui_service import RsiWebService, default_rsi_settings, load_rsi_settings_file, normalize_rsi_settings

__all__ = [
    "AgyAcpPatchProvider",
    "BUILTIN_META_POLICIES",
    "BenchmarkComparison",
    "CHANGE_TYPE_LABELS",
    "CONTRACT_VERSION",
    "CallablePatchProvider",
    "CandidateRecord",
    "CandidateState",
    "ChatFeedbackItem",
    "CodeEvaluator",
    "CodeRsiEngine",
    "DiagnosticFinding",
    "EnvironmentContract",
    "EvalReport",
    "GuardrailReport",
    "GuardrailViolation",
    "LimitedProposal",
    "MetaPolicy",
    "MetaPolicyBatchReport",
    "PatchEdit",
    "PatchProposal",
    "PatchProvider",
    "PatrolLock",
    "PatrolLockError",
    "PatrolSummary",
    "ProblemTicket",
    "RSI_PROTECTED_PREFIXES",
    "ReplayPatchProvider",
    "RollbackOperation",
    "RsiFeedbackStore",
    "RsiLedger",
    "RsiProposalStore",
    "RsiWebService",
    "SandboxWorkspace",
    "VerifiedRollbackController",
    "apply_edits_to_tree",
    "build_proposal_prompt",
    "build_repair_prompt",
    "clear_git_meta_cache",
    "compute_patch_sha256",
    "default_rsi_settings",
    "detect_chat_feedback",
    "evaluate_guardrails",
    "evaluate_proposal_applicability",
    "export_verified_candidate",
    "infer_hint_files",
    "generate_limited_proposals",
    "is_rsi_protected_path",
    "load_rsi_settings_file",
    "normalize_rsi_settings",
    "parse_patch_proposal",
    "render_unified_diff",
    "resolve_agy_binary",
    "resolve_best_rsi_model",
    "resolve_default_agy_model",
    "rollback_proposal",
    "run_rsi_patrol",
    "scan_codebase_diagnostics",
    "test_and_deploy_proposal",
]
