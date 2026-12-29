"""Code-RSI 控制台服务层：管理有限自我改进（24h 提案/逐条同意测试上线/回滚）、设置与沙箱实验。

职责边界：
- 所有设置保存在 `runtime/rsi_lab/settings.json`（零密钥，不污染主业务 `settings.json`）；
- 区分「有限自我改进 (`limited`，每 24 小时执行一次，需用户逐条同意后沙箱测试上线)」与
  「完全递归自我改进 (`full`，暂未开放)」两种模式；
- 默认自动选用当前最强模型（如 `gemini-4-neon-high`），并复用主服务常驻 `agy` 后端（零额外进程）；
- 候选补丁与提案 Diff 读取严格校验文件名，防止路径穿越。
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import sqlite3
import sys
import threading
import time
from time import monotonic as _monotonic
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from .. import __version__
from ..config import PACKAGE_ROOT
from ..update_recovery import rsi_restart_status
from .agy_provider import AgyAcpPatchProvider, resolve_best_rsi_model
from .deployment import APPROVABLE, recover_interrupted
from .feedback import RsiFeedbackStore, infer_hint_files, safe_feedback_text
from .guardrails import RSI_PROTECTED_PREFIXES, is_rsi_protected_path, normalize_rel_path
from .ledger import DEFAULT_ACTIVATION_LIMIT, RsiLedger
from .models import ProblemTicket
from .patrol import PatrolLock, PatrolLockError, _git_meta, run_rsi_patrol
from .proposals import (
    RsiProposalStore,
    evaluate_proposal_applicability,
    generate_limited_proposals,
    rollback_proposal,
    test_and_deploy_proposal,
)
from .test_report import verification_is_expired
from .proposer import BUILTIN_META_POLICIES, CallablePatchProvider

logger = logging.getLogger(__name__)

_SAFE_CANDIDATE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_VALID_SUITES = frozenset({"hard", "bench", "all"})
_VALID_MODES = frozenset({"limited"})  # "full" 暂未开放


def default_rsi_settings() -> dict[str, Any]:
    return {
        "enabled": True,
        "mode": "limited",  # limited（有限自我改进，当前开放） | full（完全递归自我改进，即将开放）
        "interval_hours": 24,  # 有限自我改进固定默认每 24 小时一次
        "collect_from_chat": True,  # 自动从日常聊天中收集改进建议与 Bug 反馈
        "owner_only_feedback": True,  # 仅收集主人发言，防群聊陌生人注入
        "meta_policy_id": "m1_structured_surgical",
        "model_id": "",  # 留空自动选用最强模型（如 gemini-4-neon-high）
        "default_suite": "hard",
        "max_rounds": 2,
        "llm_timeout_sec": 180,
        "test_timeout_sec": 90,
        "save_local_branch": True,
    }


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(val, bool):
        return default
    try:
        num = int(val)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(lo, min(hi, num))


def normalize_rsi_settings(raw: dict[str, Any] | None, current: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(default_rsi_settings())
    if isinstance(current, dict):
        base.update({k: v for k, v in current.items() if k in base})
    if not isinstance(raw, dict):
        return base

    for key in ("enabled", "collect_from_chat", "owner_only_feedback", "save_local_branch"):
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ValueError(f"{key} 必须是布尔值")
            base[key] = raw[key]
    if "mode" in raw:
        m = str(raw["mode"] or "limited").strip().lower()
        if m in _VALID_MODES:
            base["mode"] = m
    if "interval_hours" in raw:
        base["interval_hours"] = _clamp_int(raw["interval_hours"], int(base["interval_hours"]), 24, 168)
    if "meta_policy_id" in raw:
        pid = str(raw["meta_policy_id"] or "").strip()
        if pid in BUILTIN_META_POLICIES:
            base["meta_policy_id"] = pid
    if "model_id" in raw:
        mid = str(raw["model_id"] or "").strip()[:120]
        base["model_id"] = mid
    if "default_suite" in raw:
        suite = str(raw["default_suite"] or "").strip().lower()
        if suite in _VALID_SUITES:
            base["default_suite"] = suite
    if "max_rounds" in raw:
        base["max_rounds"] = _clamp_int(raw["max_rounds"], int(base["max_rounds"]), 1, 4)
    if "llm_timeout_sec" in raw:
        base["llm_timeout_sec"] = _clamp_int(raw["llm_timeout_sec"], int(base["llm_timeout_sec"]), 30, 300)
    if "test_timeout_sec" in raw:
        base["test_timeout_sec"] = _clamp_int(raw["test_timeout_sec"], int(base["test_timeout_sec"]), 30, 240)
    return base


def load_rsi_settings_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return default_rsi_settings()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("配置文件格式错误")
        return normalize_rsi_settings(raw)
    except (OSError, ValueError):
        return dict(default_rsi_settings(), enabled=False, collect_from_chat=False)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def load_available_tickets(
    repo_root: Path,
    *,
    suite: str = "all",
) -> tuple[list[ProblemTicket], dict[str, dict[str, str]]]:
    """从仓库 `scripts/rsi_*_suite.py` 加载受控实验任务单与沙箱 overlay（容错跳过缺失脚本）。"""
    repo_root = Path(repo_root).resolve()
    scripts_dir = repo_root / "scripts"
    if not scripts_dir.is_dir():
        return [], {}
    scripts_str = str(scripts_dir)
    if scripts_str not in sys.path:
        sys.path.insert(0, scripts_str)
    tickets: list[ProblemTicket] = []
    overlays: dict[str, dict[str, str]] = {}
    if suite in ("hard", "all"):
        try:
            mod = __import__("rsi_hard_suite")
            fn = getattr(mod, "build_hard_experiment_tickets", None)
            if callable(fn):
                hard_tickets, hard_overlays = fn(repo_root)
                tickets.extend(hard_tickets)
                overlays.update(hard_overlays)
        except Exception:
            pass
    if suite in ("bench", "all"):
        try:
            mod = __import__("rsi_benchmark_suite")
            fn = getattr(mod, "build_frozen_experiment_tickets", None)
            if callable(fn):
                tickets.extend(fn())
        except Exception:
            pass
    return tickets, overlays


class RsiWebService:
    """面向 WebUI 控制台的递归自我改进协调服务（复用常驻后端，无额外常驻进程）。"""

    def __init__(
        self,
        hub: Any,
        *,
        repo_root: Path | None = None,
        out_dir: Path | None = None,
    ) -> None:
        self.hub = hub
        self.repo_root = Path(repo_root or PACKAGE_ROOT).resolve()
        runtime_dir = getattr(getattr(hub, "config", None), "runtime_dir", None)
        self.out_dir = Path(
            out_dir or (Path(runtime_dir) / "rsi_lab" if runtime_dir else self.repo_root / "runtime" / "rsi_lab")
        ).resolve()
        self.db_path = self.out_dir / "ledger.sqlite3"
        self.settings_path = self.out_dir / "settings.json"
        self.proposal_store = RsiProposalStore(self.out_dir)
        self.feedback_store = RsiFeedbackStore(self.out_dir)
        self._active_task: asyncio.Task | None = None
        self._scheduler_task: asyncio.Task[None] | None = None
        self._active_meta: dict[str, Any] = {}
        self._last_error: str = ""
        self._change_task: asyncio.Task | None = None
        self._restart_checked = ""
        self._cache_lock = threading.RLock()
        self._status_cache_ttl = 2.0
        self._status_cache_gen = 0
        self._status_cache_at = 0.0
        self._status_cache_sig: tuple[Any, ...] | None = None
        self._status_cache_payload: dict[str, Any] | None = None
        self._tickets_cache: tuple[tuple[tuple[int, int], tuple[int, int]], list[ProblemTicket], dict[str, dict[str, str]]] | None = None
        if self.proposal_store.proposals_path.is_file():
            try:
                recover_interrupted(self.proposal_store, self.repo_root, RsiLedger(self.db_path))
            except PatrolLockError:
                self._last_error = "其他自我改进任务正在运行"
            except (OSError, ValueError, sqlite3.Error):
                self._last_error = "上次提案状态无法读取，请核对本地数据"

    def invalidate_status_cache(self) -> None:
        """任何状态变更后立即失效 RSI 状态短时缓存。"""
        with self._cache_lock:
            self._status_cache_gen += 1
            self._status_cache_at = 0.0
            self._status_cache_sig = None
            self._status_cache_payload = None

    @staticmethod
    def _path_sig(path: Path) -> tuple[int, int]:
        try:
            st = path.stat()
            return (st.st_size, st.st_mtime_ns)
        except OSError:
            return (-1, -1)

    def _load_tickets_cached(self) -> tuple[list[ProblemTicket], dict[str, dict[str, str]]]:
        scripts_dir = self.repo_root / "scripts"
        sig = (
            self._path_sig(scripts_dir / "rsi_hard_suite.py"),
            self._path_sig(scripts_dir / "rsi_benchmark_suite.py"),
        )
        with self._cache_lock:
            if self._tickets_cache is not None and self._tickets_cache[0] == sig:
                return self._tickets_cache[1], self._tickets_cache[2]
        tickets, overlays = load_available_tickets(self.repo_root, suite="all")
        with self._cache_lock:
            self._tickets_cache = (sig, tickets, overlays)
        return tickets, overlays

    def _status_fingerprint(self, *, include_diffs: bool, running: bool, resolved_model: str, restart_state: str, restart_op: str, restart_updated: Any) -> tuple[Any, ...]:
        cand_dir = self.out_dir / "candidates"
        cand_sig: tuple[tuple[str, int, int], ...] = ()
        if cand_dir.is_dir():
            try:
                cand_sig = tuple(sorted((p.name, *self._path_sig(p)) for p in cand_dir.glob("*.json")))
            except OSError:
                cand_sig = ()
        # 追踪待审提案涉及的目标源码文件，源码改动立即体现过时状态
        source_sigs: list[tuple[str, int, int]] = []
        with self._cache_lock:
            cached_payload = self._status_cache_payload
        if cached_payload is not None:
            seen_files: set[str] = set()
            for item in cached_payload.get("proposals") or ():
                if item.get("status") in APPROVABLE:
                    for rel in item.get("target_files") or ():
                        norm = normalize_rel_path(str(rel))
                        if norm and norm not in seen_files:
                            seen_files.add(norm)
                            source_sigs.append((norm, *self._path_sig(self.repo_root / norm)))
            source_sigs.sort()
        return (
            include_diffs,
            running,
            resolved_model,
            self._last_error,
            restart_state,
            restart_op,
            restart_updated,
            self._path_sig(self.settings_path),
            self._path_sig(self.proposal_store.proposals_path),
            self._path_sig(self.proposal_store.cycle_state_path),
            self._path_sig(self.out_dir / "feedback.json"),
            self._path_sig(self.out_dir / "last_patrol.json"),
            self._path_sig(self.out_dir / "findings.json"),
            self._path_sig(self.db_path),
            self._path_sig(Path(f"{self.db_path}-wal")),
            cand_sig,
            tuple(source_sigs),
        )

    def load_settings(self) -> dict[str, Any]:
        return load_rsi_settings_file(self.settings_path)

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.is_running():
            raise PatrolLockError("正在执行自我改进任务，请结束后再保存设置")
        if isinstance(payload, dict) and str(payload.get("mode") or "").strip().lower() == "full":
            raise ValueError("「完全递归自我改进」暂未开放，当前仅支持「有限自我改进（每 24 小时一次）」。")
        current = self.load_settings()
        updated = normalize_rsi_settings(payload, current=current)
        with PatrolLock(self.out_dir / "patrol.lock"):
            if updated["enabled"]:
                self.proposal_store.ensure_schedule(time.time(), reset=not current["enabled"])
            _write_json_atomic(self.settings_path, updated)
        self.invalidate_status_cache()
        return updated

    def resolve_effective_model(self, explicit: str = "") -> str:
        backend = getattr(self.hub, "backend", None)
        if getattr(backend, "backend_name", "") == "codex_app_server":
            return f"codex({backend.effort})"
        chosen = (explicit or self.load_settings().get("model_id") or "").strip()
        if chosen:
            return chosen
        catalog = getattr(self.hub, "agy_model_catalog", None) or {}
        return resolve_best_rsi_model(catalog=catalog, repo_root=self.repo_root)

    def is_running(self) -> bool:
        return (any(task is not None and not task.done() for task in (self._active_task, self._change_task))
                or self._restart_status().get("state") in {"restarting", "recovering"})

    def _restart_status(self) -> dict[str, Any]:
        if self.out_dir != self.repo_root / "runtime" / "rsi_lab":
            return {}
        return rsi_restart_status(self.repo_root)

    def _reconcile_restart(self) -> dict[str, Any]:
        status = self._restart_status()
        operation = status.get("operation")
        if (not operation or operation == self._restart_checked
                or status.get("state") not in {"restored", "verified", "recovery_failed"}):
            return status
        try:
            with PatrolLock(self.out_dir / "patrol.lock"):
                prop = self.proposal_store.get(status["proposal_id"])
                if prop and prop.updated_at <= status["updated_at"]:
                    if status["state"] == "restored" and prop.status == "deployed":
                        ledger = RsiLedger(self.db_path)
                        op, _ = ledger.begin_rollback(
                            idempotency_key="watchdog_" + operation, from_ref=prop.proposal_id,
                            to_ref=prop.backup_rel_dir, reason="新服务未通过重启健康检查",
                        )
                        ledger.quarantine_candidate(prop.proposal_id)
                        ledger.update_rollback_state(op.rollback_id, state="verified", verification_detail=status["message"])
                        prop.status = "rolled_back"
                        prop.rolled_back_at = status["updated_at"]
                    prop.test_summary = status["message"]
                    prop.updated_at = time.time()
                    self.proposal_store.upsert(prop)
                self._restart_checked = operation
                self.invalidate_status_cache()
        except PatrolLockError:
            pass  # 由下次读取或定时检查重试
        return status

    def _run_due_cycle(self) -> None:
        settings = self.load_settings()
        if self._reconcile_restart().get("state") == "recovery_failed":
            return
        if not settings["enabled"] or settings["mode"] != "limited" or self.is_running():
            return
        now = time.time()
        self.proposal_store.ensure_schedule(now)
        due = self.proposal_store.due_at(self.proposal_store.load_cycle_state(), settings["interval_hours"])
        if due and now >= due:
            self.start_limited_proposal_cycle(source="daily_24h")

    def _require_enabled(self) -> dict[str, Any]:
        settings = self.load_settings()
        if not settings["enabled"]:
            raise ValueError("有限自我改进已暂停，请先开启")
        if self._reconcile_restart().get("state") == "recovery_failed":
            raise ValueError("上次重启健康检查未通过，请先确认服务已恢复")
        return settings

    def start_scheduler(self) -> None:
        """启动轻量 24 小时周期调度器（每 15 分钟检查一次是否满 24h，绝不阻塞主对话）。"""
        if self._scheduler_task is not None and not self._scheduler_task.done():
            return
        if self.load_settings()["enabled"]:
            self.proposal_store.ensure_schedule(time.time())

        async def _loop() -> None:
            # 启动后先等 3 分钟让主服务与模型目录完成预热，再进入周期检查
            await asyncio.sleep(180)
            while True:
                try:
                    self._run_due_cycle()
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    logger.warning("24h 有限自我改进调度检查异常（已忽略）: %s", err)
                await asyncio.sleep(900)

        try:
            self._scheduler_task = asyncio.create_task(_loop(), name="rsi_limited_24h_scheduler")
        except RuntimeError:
            pass

    async def close(self) -> None:
        for task in (self._scheduler_task, self._active_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        if self._change_task is not None:
            await asyncio.gather(self._change_task, return_exceptions=True)
        self._change_task = None
        self._scheduler_task = None
        self._active_task = None

    def _read_json_safe(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _list_candidates(self) -> list[dict[str, Any]]:
        cand_dir = self.out_dir / "candidates"
        if not cand_dir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for meta_path in cand_dir.glob("*.json"):
            data = self._read_json_safe(meta_path)
            if not data:
                continue
            cid = str(data.get("candidate_id") or meta_path.stem)
            items.append(
                {
                    "candidate_id": cid,
                    "ticket_id": str(data.get("ticket_id") or ""),
                    "ticket_title": str(data.get("ticket_title") or ""),
                    "category": str(data.get("category") or ""),
                    "state": str(data.get("state") or "accepted"),
                    "meta_policy_id": str(data.get("meta_policy_id") or ""),
                    "model_id": str(data.get("model_id") or ""),
                    "round_index": int(data.get("round_index") or 1),
                    "patch_sha256": str(data.get("patch_sha256") or "")[:16],
                    "base_git_head": str(data.get("base_git_head") or ""),
                    "diff_lines": int(data.get("diff_lines") or 0),
                    "changed_files": list(data.get("changed_files") or []),
                    "hypothesis": str(data.get("hypothesis") or ""),
                    "rationale": str(data.get("rationale") or ""),
                    "benchmark": data.get("benchmark"),
                    "local_branch": str(data.get("local_branch") or ""),
                    "branch_note": str(data.get("branch_note") or ""),
                    "created_at": float(data.get("created_at") or meta_path.stat().st_mtime),
                }
            )
        items.sort(key=lambda x: x["created_at"], reverse=True)
        return items[:30]

    def _ledger_summary(self, *, use_cache: bool = True) -> dict[str, Any]:
        if not self.db_path.is_file():
            return {
                "experiments_count": 0,
                "activations_24h": 0,
                "m0_stats": {"experiments_total": 0, "experiments_accepted": 0, "pass_rate": 0.0, "avg_accepted_diff_lines": 0.0},
                "m1_stats": {"experiments_total": 0, "experiments_accepted": 0, "pass_rate": 0.0, "avg_accepted_diff_lines": 0.0},
                "recent_experiments": [],
            }
        try:
            ledger = RsiLedger(self.db_path)
            return ledger.read_summary(experiments_limit=15)
        except Exception:
            return {
                "experiments_count": 0,
                "activations_24h": None,
                "error": "无法读取激活账本，已暂停审批",
                "m0_stats": {},
                "m1_stats": {},
                "recent_experiments": [],
            }

    def get_status(self, *, include_diffs: bool = False, use_cache: bool = True) -> dict[str, Any]:
        health = self._reconcile_restart()
        running = self.is_running()
        resolved_model = self.resolve_effective_model()
        now_mono = _monotonic()
        fp = self._status_fingerprint(
            include_diffs=include_diffs,
            running=running,
            resolved_model=resolved_model,
            restart_state=str(health.get("state") or ""),
            restart_op=str(health.get("operation") or ""),
            restart_updated=health.get("updated_at"),
        )
        with self._cache_lock:
            gen = self._status_cache_gen
            if (
                use_cache
                and not running
                and self._status_cache_payload is not None
                and self._status_cache_sig == fp
                and (now_mono - self._status_cache_at) < self._status_cache_ttl
            ):
                return copy.deepcopy(self._status_cache_payload)

        settings = self.load_settings()
        git_branch, git_head = _git_meta(self.repo_root, use_cache=use_cache)
        last_patrol = self._read_json_safe(self.out_dir / "last_patrol.json")
        findings_raw = self._read_json_safe(self.out_dir / "findings.json") or {}
        findings_list = findings_raw.get("findings") if isinstance(findings_raw.get("findings"), list) else []
        candidates = self._list_candidates()
        ledger = self._ledger_summary(use_cache=use_cache)
        ledger["activation_limit"] = DEFAULT_ACTIVATION_LIMIT
        raw_proposals = self.proposal_store.list_proposals()
        proposals: list[dict[str, Any]] = []
        for p in raw_proposals:
            item = p.to_dict(include_diff=include_diffs)
            item.update(evaluate_proposal_applicability(self.repo_root, p))
            ver = item.get("verification") if isinstance(item.get("verification"), dict) else {}
            item["verification_expired"] = bool(ver.get("id")) and verification_is_expired(ver)
            proposals.append(item)
        feedback_items = [x.to_dict() for x in self.feedback_store.list_items()]
        cycle = self.proposal_store.load_cycle_state()
        next_cycle_at = self.proposal_store.due_at(cycle, settings["interval_hours"]) if settings["enabled"] else 0.0

        tickets, overlays = self._load_tickets_cached()
        for candidate in candidates:
            candidate["simulation"] = candidate["ticket_id"] in overlays
        for experiment in ledger["recent_experiments"]:
            experiment["simulation"] = bool(experiment["summary"].get("simulation", experiment["ticket_id"] in overlays))
        production_candidates = sum(1 for c in candidates if not c.get("simulation"))
        simulation_candidates = sum(1 for c in candidates if c.get("simulation"))
        ledger["production_candidates_count"] = production_candidates
        ledger["simulation_candidates_count"] = simulation_candidates

        ticket_items = [
            {
                "ticket_id": t.ticket_id,
                "category": t.category,
                "title": t.title,
                "target_files": list(t.target_files),
                "min_speedup_ratio": t.min_speedup_ratio,
                "has_benchmark": bool(t.benchmark_code.strip()),
                "simulation": t.ticket_id in overlays,
            }
            for t in tickets
        ]

        catalog = getattr(self.hub, "agy_model_catalog", None) or {}
        available_models = list(catalog.keys())[:30]
        if resolved_model and resolved_model not in available_models:
            available_models = [resolved_model, *available_models]

        policies = [
            {"policy_id": p.policy_id, "name": p.name, "version": p.version}
            for p in BUILTIN_META_POLICIES.values()
        ]

        stale_count = sum(1 for p in proposals if p["status"] in APPROVABLE and p.get("stale"))
        unverified_legacy_count = sum(
            1 for p in proposals if p["status"] in APPROVABLE and p.get("applicability_state") == "unverified_legacy"
        )

        payload = {
            "ok": True,
            "version": __version__,
            "git_branch": git_branch,
            "git_head": git_head,
            "running": running,
            "restart": health,
            "active_task": dict(self._active_meta) if running else None,
            "last_error": self._last_error,
            "settings": settings,
            "resolved_model": resolved_model,
            "available_models": available_models,
            "policies": policies,
            "modes": [
                {
                    "id": "limited",
                    "name": "有限自我改进",
                    "available": True,
                    "badge": f"每 {settings['interval_hours']} 小时" if settings["enabled"] else "已暂停",
                    "desc": "定期生成改进方案。逐条同意后先验证回归测试，再备份并应用。回滚前会检查后续改动。",
                },
                {
                    "id": "full",
                    "name": "完全递归自我改进",
                    "available": False,
                    "badge": "即将开放",
                    "desc": "跨模块自主规划、元策略自演化与全自动验证晋级，待有限自我改进长期稳定后再开放。",
                },
            ],
            "protected_paths": list(RSI_PROTECTED_PREFIXES),
            "tickets": ticket_items,
            "limited_cycle": {
                **cycle,
                "interval_hours": int(settings.get("interval_hours") or 24),
                "next_cycle_at": next_cycle_at,
                "pending_count": sum(1 for p in proposals if p["status"] in APPROVABLE),
                "stale_count": stale_count,
                "unverified_legacy_count": unverified_legacy_count,
                "deployed_count": sum(1 for p in proposals if p["status"] == "deployed"),
                "pending_feedback_count": sum(1 for x in feedback_items if x["status"] == "pending"),
                "production_candidates_count": production_candidates,
                "simulation_candidates_count": simulation_candidates,
            },
            "feedback": feedback_items[:30],
            "proposals": proposals,
            "last_patrol": last_patrol,
            "findings": {
                "scanned_at": findings_raw.get("scanned_at"),
                "count": int(findings_raw.get("count") or len(findings_list)),
                "by_severity": findings_raw.get("by_severity") or {},
                "items": findings_list[:30],
            },
            "candidates": candidates,
            "ledger": ledger,
        }
        if use_cache and not running:
            with self._cache_lock:
                if self._status_cache_gen == gen:
                    self._status_cache_payload = copy.deepcopy(payload)
                    self._status_cache_sig = self._status_fingerprint(
                        include_diffs=include_diffs,
                        running=running,
                        resolved_model=resolved_model,
                        restart_state=str(health.get("state") or ""),
                        restart_op=str(health.get("operation") or ""),
                        restart_updated=health.get("updated_at"),
                    )
                    self._status_cache_at = _monotonic()
        return payload

    def get_proposal_diff(self, proposal_id: str) -> dict[str, Any]:
        """按需读取单条提案的 Diff，避免常规状态轮询传输大段补丁文本。"""
        pid = str(proposal_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pid):
            raise ValueError("非法提案标识")
        prop = self.proposal_store.get(pid)
        if prop is None:
            raise FileNotFoundError("提案不存在")
        return {
            "ok": True,
            "proposal_id": prop.proposal_id,
            "diff_text": prop.diff_text,
            "diff_lines": int(prop.diff_lines),
            "patch_sha256": prop.patch_sha256,
        }

    def _build_llm_caller(self, *, eff_model: str, llm_timeout: float):
        """优先复用主服务常驻 agy/codex 后端，零额外 230 MiB 进程。"""
        backend = getattr(self.hub, "backend", None)
        complete_text = getattr(backend, "complete_text", None)
        if callable(complete_text):
            async def _hub_llm(prompt: str, purpose: str) -> tuple[str, str]:
                text, used_model, _lat, _usage = await complete_text(
                    scope_key=f"rsi_code_lab:{purpose}",
                    prompt_text=prompt,
                    model_override=eff_model,
                    timeout_sec=llm_timeout,
                    reset_scope=True,
                )
                return str(text), str(used_model or eff_model)

            return _hub_llm, None

        provider = AgyAcpPatchProvider(
            repo_root=self.repo_root,
            model_id=eff_model,
            timeout_sec=llm_timeout,
            sandbox_dir=self.out_dir / "agy_sandbox",
        )

        return provider.complete, provider

    async def trigger_scan(self) -> dict[str, Any]:
        if self.is_running():
            raise PatrolLockError("当前已有自我改进任务正在运行，请稍候。")
        self._last_error = ""
        settings = self.load_settings()
        policy = BUILTIN_META_POLICIES.get(settings["meta_policy_id"]) or BUILTIN_META_POLICIES["m1_structured_surgical"]
        self._active_meta = {"mode": "scan", "started_at": time.time(), "label": "正在运行静态体检…"}
        self._active_task = asyncio.create_task(
            run_rsi_patrol(repo_root=self.repo_root, out_dir=self.out_dir, db_path=self.db_path,
                           tickets=(), provider=None, meta_policy=policy),
            name="rsi_scan",
        )
        self.invalidate_status_cache()
        summary = await asyncio.shield(self._active_task)
        self.invalidate_status_cache()
        return {"ok": True, "summary": summary.to_dict(), "status": self.get_status(use_cache=False)}

    def start_limited_proposal_cycle(self, *, source: str = "manual", max_proposals: int = 3) -> dict[str, Any]:
        """启动一轮「有限自我改进」分析任务（默认用最强模型 Neon-High 生成 1~3 条人话待审提案）。"""
        settings = self._require_enabled()
        if self.is_running():
            raise PatrolLockError("已有正在运行的自我改进任务，请等待本轮完成。")

        eff_model = self.resolve_effective_model()
        llm_timeout = float(settings.get("llm_timeout_sec") or 180)
        self._last_error = ""
        self._active_meta = {
            "mode": "limited_propose",
            "source": source,
            "model_id": eff_model,
            "started_at": time.time(),
            "label": f"正在使用 {eff_model} 分析代码并生成人话改进提案…",
        }
        self.invalidate_status_cache()

        async def _worker() -> None:
            llm_fn, temp_provider = self._build_llm_caller(eff_model=eff_model, llm_timeout=llm_timeout)
            try:
                with PatrolLock(self.out_dir / "patrol.lock"):
                    await generate_limited_proposals(
                        repo_root=self.repo_root,
                        store=self.proposal_store,
                        llm_call=llm_fn,
                        feedback_store=self.feedback_store,
                        include_chat=settings["collect_from_chat"],
                        source=source,
                        max_proposals=max_proposals,
                    )
            except PatrolLockError as err:
                self._last_error = str(err)
            except asyncio.CancelledError:
                self._last_error = "本轮有限自我改进分析已取消"
                raise
            except Exception as err:
                self._last_error = str(err)[:300]
                self.proposal_store.save_cycle_state(source=source, generated=0, error=self._last_error)
            finally:
                self.invalidate_status_cache()
                if temp_provider is not None:
                    await temp_provider.close()

        self._active_task = asyncio.create_task(_worker(), name=f"rsi_limited_propose_{source}")
        return {"ok": True, "started": True, "active_task": dict(self._active_meta)}

    def start_regenerate_proposal(self, proposal_id: str) -> dict[str, Any]:
        """基于当前最新源码重新生成一条失效或历史提案，保留旧记录且绝不自动审批。"""
        settings = self._require_enabled()
        if self.is_running():
            raise PatrolLockError("已有正在运行的自我改进任务，请等待本轮完成。")
        pid = str(proposal_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pid):
            raise ValueError("非法提案标识")
        prop = self.proposal_store.get(pid)
        if prop is None:
            raise FileNotFoundError("提案不存在")
        if prop.status not in APPROVABLE:
            raise ValueError("仅支持为待确认或测试失败的提案重新生成新方案")
        valid_targets = [
            normalize_rel_path(rel)
            for rel in prop.target_files
            if rel and not is_rsi_protected_path(normalize_rel_path(rel))
            and (self.repo_root / normalize_rel_path(rel)).is_file()
        ]
        if not valid_targets:
            raise ValueError("原提案涉及的目标文件已不存在或受保护，无法基于原文件重新生成")

        eff_model = self.resolve_effective_model()
        llm_timeout = float(settings.get("llm_timeout_sec") or 180)
        self._last_error = ""
        self._active_meta = {
            "mode": "limited_regenerate",
            "proposal_id": pid,
            "model_id": eff_model,
            "started_at": time.time(),
            "label": f"正在基于当前源码重新生成「{prop.plain_title}」（保留旧记录）…",
        }
        self.invalidate_status_cache()

        async def _worker() -> None:
            llm_fn, temp_provider = self._build_llm_caller(eff_model=eff_model, llm_timeout=llm_timeout)
            try:
                with PatrolLock(self.out_dir / "patrol.lock"):
                    await generate_limited_proposals(
                        repo_root=self.repo_root,
                        store=self.proposal_store,
                        llm_call=llm_fn,
                        feedback_store=self.feedback_store,
                        include_chat=settings["collect_from_chat"],
                        source="regenerate",
                        max_proposals=1,
                        forced_target_files=valid_targets,
                        regenerate_from=prop,
                    )
            except PatrolLockError as err:
                self._last_error = str(err)
            except asyncio.CancelledError:
                self._last_error = "重新生成提案已取消"
                raise
            except Exception as err:
                self._last_error = str(err)[:300]
                self.proposal_store.save_cycle_state(source="regenerate", generated=0, error=self._last_error)
            finally:
                self.invalidate_status_cache()
                if temp_provider is not None:
                    await temp_provider.close()

        self._active_task = asyncio.create_task(_worker(), name=f"rsi_regen_{pid}")
        return {"ok": True, "started": True, "regenerated_from": pid, "active_task": dict(self._active_meta)}

    def add_manual_feedback(self, *, text: str, category: str = "improvement") -> dict[str, Any]:
        clean = str(text or "").strip()
        if len(clean) < 2:
            raise ValueError("请先写一句你想改进的内容或遇到的问题。")
        if not safe_feedback_text(clean):
            raise ValueError("请去掉隐私信息、链接或不允许保存的内容后再提交。")
        hints = infer_hint_files(clean, repo_root=self.repo_root)
        item = self.feedback_store.add_item(
            category=category,
            user_text=clean,
            channel="manual_note",
            sender_label="主人",
            hint_files=hints,
        )
        if item is None:
            raise ValueError("队列中已存在一条相同的待处理建议。")
        self.invalidate_status_cache()
        return {"ok": True, "item": item.to_dict(), "status": self.get_status(use_cache=False)}

    def ignore_feedback(self, feedback_id: str) -> dict[str, Any]:
        fid = str(feedback_id or "").strip()
        if not _SAFE_CANDIDATE_ID_RE.fullmatch(fid):
            raise ValueError("非法建议 ID")
        item = self.feedback_store.set_status(fid, "ignored")
        if item is None:
            raise FileNotFoundError("建议不存在")
        self.invalidate_status_cache()
        return {"ok": True, "item": item.to_dict(), "status": self.get_status(use_cache=False)}

    async def _change(self, pid: str, *, rollback: bool, allow_restart: bool, preview: bool = False,
                      verification_id: str | None = None) -> dict[str, Any]:
        # 审批、激活与回滚必须始终绕过缓存，重新核实真实磁盘与账本状态
        self.invalidate_status_cache()
        health = self._reconcile_restart()
        if self.is_running():
            raise PatrolLockError("当前正在处理其他任务，请稍后重试")
        if not rollback and health.get("state") == "recovery_failed":
            raise ValueError("上次重启健康检查未通过，请先确认服务已恢复")
        if not rollback and self._ledger_summary(use_cache=False).get("error"):
            raise ValueError("激活账本暂时无法读取，已停止本次审批")
        settings = self.load_settings()
        if not rollback and not settings["enabled"]:
            raise ValueError("有限自我改进已暂停，不能批准上线")
        self._active_meta = {
            "mode": "rollback" if rollback else "test" if preview else "approve", "proposal_id": pid, "started_at": time.time(),
            "label": "正在校验备份并安全撤回…" if rollback else "正在对照测试，不会上线…" if preview else "正在验证并应用已确认的提案…",
        }
        self._last_error = ""

        async def worker():
            updater = getattr(self.hub, "self_updater", None)
            guard = updater.exclusive_code_change() if updater is not None else nullcontext()
            try:
                async with guard:
                    operation = rollback_proposal if rollback else test_and_deploy_proposal
                    options = {} if rollback else {"test_timeout_sec": settings["test_timeout_sec"]}
                    if preview or verification_id is not None:
                        options.update(preview=preview, verification_id=verification_id)
                    prop, _ = await asyncio.to_thread(
                        operation, repo_root=self.repo_root, store=self.proposal_store,
                        ledger=RsiLedger(self.db_path), proposal_id=pid, allow_restart=False, **options,
                    )
                    restarting = False
                    if (allow_restart and updater is not None and updater.app_root == self.repo_root
                            and prop.status in {"deployed", "rolled_back"}):
                        try:
                            restarting = await updater.request_rsi_restart(
                                proposal_id=pid, backup_dir=self.out_dir / prop.backup_rel_dir, rollback=rollback,
                            )
                        except (OSError, ValueError, RuntimeError, KeyError):
                            self._last_error = "自动重启未就绪，请手动确认服务状态"
                    return prop, restarting
            finally:
                self.invalidate_status_cache()

        # 浏览器取消请求时后台线程仍可能写入，必须持锁直到真正完成。
        self._change_task = asyncio.create_task(worker(), name="rsi_code_change")
        prop, restarting = await asyncio.shield(self._change_task)
        self.invalidate_status_cache()
        ok = bool(prop.verification) if preview else prop.status == ("rolled_back" if rollback else "deployed")
        return {
            "ok": ok, "error": "" if ok else prop.test_summary, "restarting": restarting,
            "proposal": prop.to_dict(include_diff=True), "status": self.get_status(use_cache=False),
        }

    async def review_proposal(self, pid: str, *, preview: bool, verification_id: str = "") -> dict:
        return await self._change(pid, rollback=False, allow_restart=not preview,
                                  preview=preview, verification_id=verification_id)

    async def approve_and_deploy_proposal(self, proposal_id: str, *, allow_restart: bool = True) -> dict[str, Any]:
        return await self._change(proposal_id, rollback=False, allow_restart=allow_restart)

    def dismiss_proposal(self, proposal_id: str) -> dict[str, Any]:
        if self.is_running():
            raise PatrolLockError("当前正在处理其他任务，请稍后重试")
        with PatrolLock(self.out_dir / "patrol.lock"):
            prop = self.proposal_store.get(proposal_id)
            if prop is None:
                raise FileNotFoundError("提案不存在")
            if prop.status not in APPROVABLE:
                raise ValueError("只能忽略待确认或测试失败的提案")
            prop.status = "dismissed"
            prop.updated_at = time.time()
            self.proposal_store.upsert(prop)
        self.invalidate_status_cache()
        return {"ok": True, "proposal": prop.to_dict(), "status": self.get_status(use_cache=False)}

    async def rollback_deployed_proposal(self, proposal_id: str, *, allow_restart: bool = True) -> dict[str, Any]:
        return await self._change(proposal_id, rollback=True, allow_restart=allow_restart)

    def start_live_run(
        self,
        *,
        ticket_id: str,
        model_id: str = "",
        policy_id: str = "",
        max_rounds: int | None = None,
        save_local_branch: bool | None = None,
    ) -> dict[str, Any]:
        settings = self._require_enabled()
        if self.is_running():
            raise PatrolLockError("已有正在执行的沙箱任务，请等待本轮完成。")

        tickets, overlays = self._load_tickets_cached()
        chosen = [t for t in tickets if t.ticket_id == ticket_id]
        if not chosen:
            raise ValueError(f"未找到指定实验任务单: {ticket_id}")
        chosen_overlays = {tid: ov for tid, ov in overlays.items() if tid == ticket_id}

        eff_policy_id = policy_id or settings["meta_policy_id"]
        policy = BUILTIN_META_POLICIES.get(eff_policy_id) or BUILTIN_META_POLICIES["m1_structured_surgical"]
        eff_model = self.resolve_effective_model(model_id)
        eff_rounds = _clamp_int(max_rounds, int(settings["max_rounds"]), 1, 4) if max_rounds is not None else int(settings["max_rounds"])
        eff_branch = bool(settings["save_local_branch"] if save_local_branch is None else save_local_branch)
        llm_timeout = float(settings["llm_timeout_sec"])
        test_timeout = float(settings["test_timeout_sec"])

        self._last_error = ""
        self._active_meta = {
            "mode": "live",
            "ticket_id": ticket_id,
            "ticket_title": chosen[0].title,
            "policy_id": policy.policy_id,
            "model_id": eff_model,
            "max_rounds": eff_rounds,
            "started_at": time.time(),
            "label": f"正在隔离沙箱执行 {ticket_id}（模型 {eff_model}）…",
        }
        self.invalidate_status_cache()

        async def _worker() -> None:
            llm_fn, temp_provider = self._build_llm_caller(eff_model=eff_model, llm_timeout=llm_timeout)
            try:
                provider = CallablePatchProvider(llm_fn, model_id=eff_model, purpose="webui_rsi")
                await run_rsi_patrol(
                    repo_root=self.repo_root,
                    out_dir=self.out_dir,
                    db_path=self.db_path,
                    tickets=chosen,
                    overlays_by_ticket=chosen_overlays,
                    provider=provider,
                    meta_policy=policy,
                    max_rounds=eff_rounds,
                    save_local_branch=eff_branch,
                    test_timeout_sec=test_timeout,
                )
            except asyncio.CancelledError:
                self._last_error = "实验任务已取消"
                raise
            except Exception as err:
                self._last_error = str(err)[:300]
            finally:
                self.invalidate_status_cache()
                if temp_provider is not None:
                    await temp_provider.close()

        self._active_task = asyncio.create_task(_worker(), name=f"rsi_live_{ticket_id}")
        return {"ok": True, "started": True, "active_task": dict(self._active_meta)}

    def get_candidate_diff(self, candidate_id: str) -> str:
        cid = str(candidate_id or "").strip()
        if not _SAFE_CANDIDATE_ID_RE.fullmatch(cid):
            raise ValueError("非法候选补丁 ID")
        diff_path = (self.out_dir / "candidates" / f"{cid}.diff").resolve()
        cand_root = (self.out_dir / "candidates").resolve()
        if diff_path.parent != cand_root or not diff_path.is_file():
            raise FileNotFoundError("候选补丁 Diff 不存在")
        return diff_path.read_text(encoding="utf-8", errors="replace")

    def delete_candidate(self, candidate_id: str) -> bool:
        if self.is_running():
            raise PatrolLockError("当前有任务运行中，请稍后再清理")
        cid = str(candidate_id or "").strip()
        if not _SAFE_CANDIDATE_ID_RE.fullmatch(cid):
            raise ValueError("非法候选补丁 ID")
        cand_root = (self.out_dir / "candidates").resolve()
        removed = False
        with PatrolLock(self.out_dir / "patrol.lock"):
            for ext in (".json", ".diff"):
                target = cand_root / f"{cid}{ext}"
                if not target.is_symlink() and target.is_file():
                    target.unlink(missing_ok=True)
                    removed = True
        if removed:
            self.invalidate_status_cache()
        return removed
