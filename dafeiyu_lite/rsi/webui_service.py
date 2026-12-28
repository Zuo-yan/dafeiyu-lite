"""Code-RSI 控制台服务层：管理设置持久化、静态体检、隔离沙箱实测任务与候选补丁审计。

职责边界：
- 所有设置保存在 `runtime/rsi_lab/settings.json`（零密钥，不污染主业务 `settings.json`）；
- 静态体检与实装 `agy` 沙箱闭环均通过单实例并发门控 + `PatrolLock` 互斥，
  绝不与主 QQ 对话争抢 `_io_lock`，也绝不直接改写运行源码或自动推送 `main`；
- 候选补丁 Diff 读取与清理严格校验文件名，防止路径穿越。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from .. import __version__
from ..config import PACKAGE_ROOT
from .agy_provider import AgyAcpPatchProvider, resolve_default_agy_model
from .guardrails import RSI_PROTECTED_PREFIXES
from .ledger import RsiLedger
from .models import ProblemTicket
from .patrol import PatrolLockError, _git_meta, run_rsi_patrol
from .proposer import BUILTIN_META_POLICIES, CallablePatchProvider

_SAFE_CANDIDATE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_VALID_SUITES = frozenset({"hard", "bench", "all"})


def default_rsi_settings() -> dict[str, Any]:
    return {
        "enabled": True,
        "meta_policy_id": "m1_structured_surgical",
        "model_id": "",
        "default_suite": "hard",
        "max_rounds": 2,
        "llm_timeout_sec": 120,
        "test_timeout_sec": 90,
        "save_local_branch": True,
    }


def _clamp_int(val: Any, default: int, lo: int, hi: int) -> int:
    if isinstance(val, bool):
        return default
    try:
        num = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


def normalize_rsi_settings(raw: dict[str, Any] | None, current: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(default_rsi_settings())
    if isinstance(current, dict):
        base.update({k: v for k, v in current.items() if k in base})
    if not isinstance(raw, dict):
        return base

    if "enabled" in raw:
        base["enabled"] = bool(raw["enabled"])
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
    if "save_local_branch" in raw:
        base["save_local_branch"] = bool(raw["save_local_branch"])
    return base


def load_rsi_settings_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return default_rsi_settings()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return normalize_rsi_settings(raw if isinstance(raw, dict) else {})
    except Exception:
        return default_rsi_settings()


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
    """面向 WebUI 控制台的 Code-RSI 协调服务（无额外常驻进程）。"""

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
        self.out_dir = Path(out_dir or (Path(runtime_dir) / "rsi_lab" if runtime_dir else self.repo_root / "runtime" / "rsi_lab")).resolve()
        self.db_path = self.out_dir / "ledger.sqlite3"
        self.settings_path = self.out_dir / "settings.json"
        self._active_task: asyncio.Task[None] | None = None
        self._active_meta: dict[str, Any] = {}
        self._last_error: str = ""

    def load_settings(self) -> dict[str, Any]:
        return load_rsi_settings_file(self.settings_path)

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        current = self.load_settings()
        updated = normalize_rsi_settings(payload, current=current)
        _write_json_atomic(self.settings_path, updated)
        return updated

    def is_running(self) -> bool:
        return self._active_task is not None and not self._active_task.done()

    async def close(self) -> None:
        task = self._active_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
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
                    "created_at": float(data.get("created_at") or meta_path.stat().st_mtime),
                }
            )
        items.sort(key=lambda x: x["created_at"], reverse=True)
        return items[:30]

    def _ledger_summary(self) -> dict[str, Any]:
        if not self.db_path.is_file():
            return {
                "experiments_count": 0,
                "activations_24h": 0,
                "m0_stats": {"experiments_total": 0, "experiments_accepted": 0, "accept_rate": 0.0, "avg_diff_lines": 0.0},
                "m1_stats": {"experiments_total": 0, "experiments_accepted": 0, "accept_rate": 0.0, "avg_diff_lines": 0.0},
                "recent_experiments": [],
            }
        try:
            ledger = RsiLedger(self.db_path)
            exps = ledger.list_experiments(limit=15)
            return {
                "experiments_count": len(exps),
                "activations_24h": ledger.count_activations_last_24h(),
                "m0_stats": ledger.meta_policy_stats("m0_naive"),
                "m1_stats": ledger.meta_policy_stats("m1_structured_surgical"),
                "recent_experiments": exps,
            }
        except Exception:
            return {
                "experiments_count": 0,
                "activations_24h": 0,
                "m0_stats": {},
                "m1_stats": {},
                "recent_experiments": [],
            }

    def get_status(self) -> dict[str, Any]:
        settings = self.load_settings()
        git_branch, git_head = _git_meta(self.repo_root)
        last_patrol = self._read_json_safe(self.out_dir / "last_patrol.json")
        findings_raw = self._read_json_safe(self.out_dir / "findings.json") or {}
        findings_list = findings_raw.get("findings") if isinstance(findings_raw.get("findings"), list) else []
        candidates = self._list_candidates()
        ledger = self._ledger_summary()

        tickets, _overlays = load_available_tickets(self.repo_root, suite="all")
        ticket_items = [
            {
                "ticket_id": t.ticket_id,
                "category": t.category,
                "title": t.title,
                "target_files": list(t.target_files),
                "min_speedup_ratio": t.min_speedup_ratio,
                "has_benchmark": bool(t.benchmark_code.strip()),
            }
            for t in tickets
        ]

        catalog = getattr(self.hub, "agy_model_catalog", None) or {}
        available_models = list(catalog.keys())[:30]
        resolved_model = settings["model_id"] or resolve_default_agy_model(self.repo_root)

        policies = [
            {"policy_id": p.policy_id, "name": p.name, "version": p.version}
            for p in BUILTIN_META_POLICIES.values()
        ]

        return {
            "ok": True,
            "version": __version__,
            "git_branch": git_branch,
            "git_head": git_head,
            "running": self.is_running(),
            "active_task": dict(self._active_meta) if self.is_running() else None,
            "last_error": self._last_error,
            "settings": settings,
            "resolved_model": resolved_model,
            "available_models": available_models,
            "policies": policies,
            "protected_paths": list(RSI_PROTECTED_PREFIXES),
            "tickets": ticket_items,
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

    async def trigger_scan(self) -> dict[str, Any]:
        if self.is_running():
            raise PatrolLockError("当前已有 RSI 实验或体检任务正在运行，请稍候。")
        self._last_error = ""
        settings = self.load_settings()
        policy = BUILTIN_META_POLICIES.get(settings["meta_policy_id"]) or BUILTIN_META_POLICIES["m1_structured_surgical"]
        summary = await run_rsi_patrol(
            repo_root=self.repo_root,
            out_dir=self.out_dir,
            db_path=self.db_path,
            tickets=(),
            provider=None,
            meta_policy=policy,
        )
        return {"ok": True, "summary": summary.to_dict(), "status": self.get_status()}

    def start_live_run(
        self,
        *,
        ticket_id: str,
        model_id: str = "",
        policy_id: str = "",
        max_rounds: int | None = None,
        save_local_branch: bool | None = None,
    ) -> dict[str, Any]:
        settings = self.load_settings()
        if not settings["enabled"]:
            raise ValueError("RSI 总开关当前已关闭，请先开启后再发起沙箱实测。")
        if self.is_running():
            raise PatrolLockError("已有正在执行的 RSI 沙箱实验，请等待本轮完成。")

        tickets, overlays = load_available_tickets(self.repo_root, suite="all")
        chosen = [t for t in tickets if t.ticket_id == ticket_id]
        if not chosen:
            raise ValueError(f"未找到指定实验任务单: {ticket_id}")
        chosen_overlays = {tid: ov for tid, ov in overlays.items() if tid == ticket_id}

        eff_policy_id = policy_id or settings["meta_policy_id"]
        policy = BUILTIN_META_POLICIES.get(eff_policy_id) or BUILTIN_META_POLICIES["m1_structured_surgical"]
        eff_model = (model_id or settings["model_id"] or "").strip()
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
            "model_id": eff_model or resolve_default_agy_model(self.repo_root),
            "max_rounds": eff_rounds,
            "started_at": time.time(),
        }

        async def _worker() -> None:
            try:
                backend = getattr(self.hub, "backend", None)
                complete_text = getattr(backend, "complete_text", None)
                if callable(complete_text):
                    # 复用主服务常驻 agy/codex 后端的独立作用域会话（零额外进程，省 ~230 MiB 内存）
                    async def _hub_llm(prompt: str, purpose: str) -> tuple[str, str]:
                        text, used_model, _lat, _usage = await complete_text(
                            scope_key=f"rsi_code_lab:{purpose}",
                            prompt_text=prompt,
                            model_override=eff_model,
                            timeout_sec=llm_timeout,
                            reset_scope=True,
                        )
                        return str(text), str(used_model or eff_model or resolve_default_agy_model(self.repo_root))

                    provider = CallablePatchProvider(
                        _hub_llm,
                        model_id=eff_model or resolve_default_agy_model(self.repo_root),
                        purpose="webui_rsi",
                    )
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
                else:
                    async with AgyAcpPatchProvider(
                        repo_root=self.repo_root,
                        model_id=eff_model,
                        timeout_sec=llm_timeout,
                        sandbox_dir=self.out_dir / "agy_sandbox",
                    ) as provider:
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
        cid = str(candidate_id or "").strip()
        if not _SAFE_CANDIDATE_ID_RE.fullmatch(cid):
            raise ValueError("非法候选补丁 ID")
        cand_root = (self.out_dir / "candidates").resolve()
        removed = False
        for ext in (".json", ".diff"):
            target = (cand_root / f"{cid}{ext}").resolve()
            if target.parent == cand_root and target.is_file():
                target.unlink(missing_ok=True)
                removed = True
        return removed
