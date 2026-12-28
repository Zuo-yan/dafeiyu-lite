#!/usr/bin/env python3
"""dafeiyu-lite Code-RSI 服务器实装与实验命令行工具。

用法示例：
    python scripts/rsi_lab.py scan
    python scripts/rsi_lab.py status --out-dir runtime/rsi_lab
    python scripts/rsi_lab.py patrol --db runtime/rsi_lab/ledger.sqlite3 --out-dir runtime/rsi_lab
    python scripts/rsi_lab.py run-live --suite hard --ticket T8_hard_multi_fault_router --save-local-branch
    python scripts/rsi_lab.py report --db runtime/rsi_lab/ledger.sqlite3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from dafeiyu_lite.rsi import (  # noqa: E402
    AgyAcpPatchProvider,
    BUILTIN_META_POLICIES,
    PatrolLockError,
    ProblemTicket,
    RsiLedger,
    load_rsi_settings_file,
    run_rsi_patrol,
    scan_codebase_diagnostics,
)
from dafeiyu_lite.rsi.webui_service import load_available_tickets  # noqa: E402


def _select_tickets(suite: str, ticket_ids: list[str] | None) -> tuple[list[ProblemTicket], dict[str, dict[str, str]]]:
    if not suite and not ticket_ids:
        return [], {}
    pool, overlays = load_available_tickets(REPO_ROOT, suite=suite or "all")
    if not ticket_ids:
        return pool, overlays
    wanted = set(ticket_ids)
    selected = [t for t in pool if t.ticket_id in wanted]
    missing = wanted - {t.ticket_id for t in selected}
    if missing:
        raise SystemExit(f"未找到指定任务单: {', '.join(sorted(missing))}")
    return selected, {tid: ov for tid, ov in overlays.items() if tid in wanted}


def cmd_scan(args: argparse.Namespace) -> int:
    findings = scan_codebase_diagnostics(REPO_ROOT)
    if args.json:
        print(json.dumps([f.to_dict() for f in findings], ensure_ascii=False, indent=2))
        return 0
    print(f"Code-RSI 静态体检共发现 {len(findings)} 条候选工程信号：")
    for f in findings:
        print(f"  [{f.severity.upper():6s}] {f.finding_id} ({f.category}) {f.rel_path}:{f.lineno} {f.symbol} -> {f.summary}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    last_patrol = out_dir / "last_patrol.json"
    cand_dir = out_dir / "candidates"
    candidates = sorted(p.name for p in cand_dir.glob("*.json")) if cand_dir.is_dir() else []
    payload = {
        "repo_root": str(REPO_ROOT),
        "out_dir": str(out_dir.resolve()),
        "last_patrol": json.loads(last_patrol.read_text(encoding="utf-8")) if last_patrol.is_file() else None,
        "verified_candidate_artifacts": candidates,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"账本文件不存在：{db_path}", file=sys.stderr)
        return 1
    ledger = RsiLedger(db_path)
    exps = ledger.list_experiments(limit=args.limit)
    payload = {
        "experiments_count": len(exps),
        "activations_24h": ledger.count_activations_last_24h(),
        "m0_stats": ledger.meta_policy_stats("m0_naive"),
        "m1_stats": ledger.meta_policy_stats("m1_structured_surgical"),
        "recent_experiments": exps,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_patrol(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    saved = load_rsi_settings_file(out_dir / "settings.json")
    if not saved.get("enabled", True) and not getattr(args, "ignore_disabled", False):
        print(json.dumps({"skipped": True, "reason": "rsi_disabled_in_settings"}, ensure_ascii=False))
        return 0

    eff_policy_id = args.policy or str(saved.get("meta_policy_id") or "m1_structured_surgical")
    eff_model = args.model or str(saved.get("model_id") or "")
    eff_rounds = args.max_rounds if args.max_rounds is not None else int(saved.get("max_rounds") or 2)
    eff_llm_timeout = args.llm_timeout if args.llm_timeout is not None else float(saved.get("llm_timeout_sec") or 120)
    eff_test_timeout = args.test_timeout if args.test_timeout is not None else float(saved.get("test_timeout_sec") or 90)
    eff_save_branch = bool(args.save_local_branch or saved.get("save_local_branch", False))

    if args.live:
        tickets, overlays = _select_tickets(args.suite or str(saved.get("default_suite") or "hard"), args.ticket)
    else:
        tickets, overlays = [], {}
    policy = BUILTIN_META_POLICIES.get(eff_policy_id)
    if policy is None:
        print(f"未知元策略: {eff_policy_id}", file=sys.stderr)
        return 2

    async def _run():
        if args.live and tickets:
            async with AgyAcpPatchProvider(
                repo_root=REPO_ROOT,
                model_id=eff_model,
                agy_bin=args.agy_bin,
                timeout_sec=eff_llm_timeout,
                sandbox_dir=out_dir / "agy_sandbox",
            ) as provider:
                return await run_rsi_patrol(
                    repo_root=REPO_ROOT,
                    out_dir=out_dir,
                    db_path=Path(args.db),
                    tickets=tickets,
                    overlays_by_ticket=overlays,
                    provider=provider,
                    meta_policy=policy,
                    max_rounds=eff_rounds,
                    save_local_branch=eff_save_branch,
                    test_timeout_sec=eff_test_timeout,
                )
        return await run_rsi_patrol(
            repo_root=REPO_ROOT,
            out_dir=out_dir,
            db_path=Path(args.db),
            tickets=(),
            provider=None,
            meta_policy=policy,
        )

    try:
        summary = asyncio.run(_run())
    except PatrolLockError as err:
        print(f"[SKIP] {err}", file=sys.stderr)
        return 0
    print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    return 0


def cmd_run_live(args: argparse.Namespace) -> int:
    args.live = True
    return cmd_patrol(args)


def main() -> int:
    parser = argparse.ArgumentParser(description="dafeiyu-lite Code-RSI Lab CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_scan = sub.add_parser("scan", help="运行确定性静态代码体检，发现真实潜在 Bug 与性能热点")
    p_scan.add_argument("--json", action="store_true", help="输出 JSON 格式")
    p_scan.set_defaults(func=cmd_scan)

    p_status = sub.add_parser("status", help="查看最近一次服务器巡检汇总与已落盘候选补丁")
    p_status.add_argument("--out-dir", default=str(REPO_ROOT / "runtime" / "rsi_lab"), help="巡检输出目录")
    p_status.set_defaults(func=cmd_status)

    p_rep = sub.add_parser("report", help="导出 SQLite RSI 账本实验统计")
    p_rep.add_argument("--db", default=str(REPO_ROOT / "runtime" / "rsi_lab" / "ledger.sqlite3"), help="SQLite 账本路径")
    p_rep.add_argument("--limit", type=int, default=30, help="最多展示近期实验条数")
    p_rep.set_defaults(func=cmd_report)

    for name, help_text, fn in (
        ("patrol", "执行服务器巡检（默认静态体检落盘；加 --live 可联调本机 agy 跑沙箱闭环）", cmd_patrol),
        ("run-live", "使用服务器本机 agy 运行实装 Code-RSI 隔离沙箱实验并落盘通过补丁", cmd_run_live),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--db", default=str(REPO_ROOT / "runtime" / "rsi_lab" / "ledger.sqlite3"), help="SQLite 账本路径")
        p.add_argument("--out-dir", default=str(REPO_ROOT / "runtime" / "rsi_lab"), help="巡检报告与候选补丁目录")
        p.add_argument("--live", action="store_true", help="启用真实 agy 模型闭环（patrol 默认仅静态体检）")
        p.add_argument("--suite", choices=("bench", "hard", "all"), default="", help="任务单集合（留空读取设置）")
        p.add_argument("--ticket", action="append", help="指定单个或多个 ticket_id（可重复传入）")
        p.add_argument("--policy", default="", choices=("", *BUILTIN_META_POLICIES.keys()))
        p.add_argument("--model", default="", help="显式指定 agy 模型（留空则读取设置）")
        p.add_argument("--agy-bin", default="", help="显式指定 agy 可执行文件路径")
        p.add_argument("--max-rounds", type=int, default=None, help="单任务最大自修轮次")
        p.add_argument("--llm-timeout", type=float, default=None, help="单轮 agy 推理超时秒数")
        p.add_argument("--test-timeout", type=float, default=None, help="单门禁测试超时秒数")
        p.add_argument("--save-local-branch", action="store_true", help="将通过 7 门禁的补丁同步保存为本地 rsi-candidate/* 分支（不 push）")
        p.add_argument("--ignore-disabled", action="store_true", help="忽略 settings.json 中的总开关（手动调试用）")
        p.set_defaults(func=fn)

    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
