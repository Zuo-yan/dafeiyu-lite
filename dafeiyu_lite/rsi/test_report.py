"""Bounded, allow-listed unittest diagnostics and preview verification binding.

Never persist or expose raw runner logs, stack traces, file paths, or arbitrary assertion values.
"""
from __future__ import annotations

import hashlib
import hmac
import math
import re
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

VERIFICATION_TTL_SEC = 24 * 3600

_ALLOWED_EXCEPTIONS = (
    "AssertionError",
    "ModuleNotFoundError",
    "ImportError",
    "AttributeError",
    "RuntimeError",
    "TimeoutError",
    "PermissionError",
    "TypeError",
    "KeyError",
    "ValueError",
    "FileNotFoundError",
)
_EXCEPTION_RE = re.compile(rf"^({'|'.join(_ALLOWED_EXCEPTIONS)})(?:$|:)", re.M)


def describe(module: str, rc: int, stderr: str, elapsed: float, passed: bool) -> dict[str, Any]:
    count = re.search(r"^Ran (\d{1,8}) tests? in ", stderr, re.M)
    total = int(count[1]) if count else None
    cases = re.findall(r"^(?:FAIL|ERROR): (test_[a-zA-Z0-9_]{1,90}) \(", stderr, re.M)
    errors = _EXCEPTION_RE.findall(stderr)
    skipped = sum(int(n) for n in re.findall(r"(?:skipped|expected failures)=(\d{1,8})", stderr))
    if passed:
        kind, reason = "passed", "通过"
    elif rc == 124:
        kind, reason = "timeout", "回归测试超时，请检查负载与慢用例"
    elif set(errors) & {"ImportError", "ModuleNotFoundError"}:
        kind, reason = "missing_dependency", "模块导入失败，请核对解释器和依赖"
    elif total is not None and total <= skipped:
        kind, reason = "empty_or_skipped", "没有有效通过的用例，请检查空模块或全部跳过"
    elif cases or errors:
        kind = "assertion_failed" if "AssertionError" in errors else "runtime_error"
        reason = "用例断言失败" if kind == "assertion_failed" else "用例运行异常"
    else:
        kind = "process_error" if rc else "missing_report"
        reason = "进程异常退出" if rc else "未识别到有效测试摘要"
    return {
        "module": module,
        "ok": bool(passed),
        "status": "passed" if passed else "failed",
        "kind": kind,
        "returncode": int(rc),
        "duration_ms": round(float(elapsed)),
        "total": total,
        "skipped": skipped,
        "reason": reason,
        "cases": list(dict.fromkeys(cases))[:4],
        "exceptions": sorted(set(errors))[:4],
    }


def not_run(module: str, reason: str = "前序检查未通过或总时限已到，未运行") -> dict[str, Any]:
    return {
        "module": module,
        "ok": False,
        "status": "not_run",
        "kind": "not_run",
        "returncode": None,
        "duration_ms": 0,
        "total": None,
        "skipped": 0,
        "reason": reason,
        "cases": [],
        "exceptions": [],
    }


def _failure_signature(runs: Sequence[Mapping[str, Any]]) -> tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...]:
    sig = []
    for r in runs:
        if r.get("ok") or r.get("status") == "not_run":
            continue
        sig.append((
            str(r.get("module") or ""),
            tuple(r.get("cases") or ()),
            tuple(r.get("exceptions") or ()),
        ))
    return tuple(sig)


def compare_runs(
    baseline: Sequence[Mapping[str, Any]],
    candidate: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """基于受限结构化摘要对原版与提案版对照结果分类，绝不泄露原始日志。"""
    if not candidate:
        return {
            "kind": "missing_report",
            "headline": "缺少提案版测试报告",
            "guidance": "请重新运行对照测试以获取完整验证证据。",
        }

    cand_failed = [r for r in candidate if not r.get("ok")]
    base_failed = [r for r in baseline if not r.get("ok")]
    all_runs = [*candidate, *baseline]

    if any(r.get("kind") == "timeout" or r.get("returncode") == 124 for r in all_runs):
        return {
            "kind": "timeout",
            "headline": "对照测试超出共享时限",
            "guidance": "原版与提案版共用单次测试时限，已停止后续模块，请检查慢用例或在空闲时重试。",
        }
    if any(r.get("kind") == "missing_dependency" for r in all_runs):
        return {
            "kind": "missing_dependency",
            "headline": "测试环境缺少依赖",
            "guidance": "沙箱未能导入测试模块，请核对 Python 解释器与虚拟环境依赖。",
        }
    if any(r.get("kind") == "empty_or_skipped" for r in all_runs):
        return {
            "kind": "empty_or_skipped",
            "headline": "未执行有效测试用例",
            "guidance": "目标回归模块为空或用例全部跳过，不能放行上线。",
        }
    if baseline and all(r.get("status") == "not_run" for r in baseline):
        return {
            "kind": "not_run",
            "headline": "原版对照未完整运行",
            "guidance": "共享测试时限不足以完成原版对照，请调大测试时限后重试。",
        }

    # A skipped tail after another module failed is not a second failure.
    if any(r.get("kind") in {"missing_report", "process_error"} for r in all_runs):
        return {
            "kind": "missing_report",
            "headline": "测试进程未返回可核实的报告",
            "guidance": "请检查退出码与运行环境，不能据此判断补丁是否引入错误。",
        }
    if not cand_failed and baseline and not base_failed:
        return {
            "kind": "passed",
            "headline": "原版与提案版全部通过",
            "guidance": "隔离对照未发现新增失败，未改写源码，可由你决定是否确认上线。",
        }
    if not cand_failed and not baseline:
        return {
            "kind": "passed",
            "headline": "回归测试全部通过",
            "guidance": "提案版回归测试通过。",
        }
    if not cand_failed and base_failed:
        return {
            "kind": "baseline_only_failure",
            "headline": "原版基线未通过",
            "guidance": "提案版通过但当前原版基线存在失败，请先核实基线和运行环境，暂不上线。",
        }
    if cand_failed and baseline and not base_failed:
        return {
            "kind": "new_failure",
            "headline": "仅提案版新增失败",
            "guidance": "原版通过而提案版失败，说明问题很可能由本补丁引入，请修改或重新生成提案。",
        }

    # 两侧均有失败：区分共同失败与不同失败
    if baseline:
        cand_sig = _failure_signature(candidate)
        base_sig = _failure_signature(baseline)
        if cand_sig and cand_sig == base_sig and all(c[1] for c in cand_sig):
            return {
                "kind": "shared_failure",
                "headline": "原版与提案版出现相同失败",
                "guidance": "两边在同一用例上失败，无法将问题归因于本次补丁，请先排查基线环境。",
            }
        return {
            "kind": "different_failure",
            "headline": "原版与提案版均失败，但失败点不同",
            "guidance": "基线与提案版分别暴露不同失败，请核对两端用例列表后再处理。",
        }

    first_reason = str(cand_failed[0].get("reason") or "回归测试未通过")
    return {
        "kind": str(cand_failed[0].get("kind") or "failed"),
        "headline": f"回归测试未通过：{first_reason}",
        "guidance": "请查看验证详情中的模块与失败用例。",
    }


def binding(root: Path, patch: str, tests: list[str]) -> str:
    # Changing a dependency, a test or the interpreter invalidates the preview.
    h = hashlib.sha256((sys.version + patch + repr(tests)).encode())
    for folder in ("dafeiyu_lite", "tests"):
        base = root / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if path.is_symlink() or not path.resolve().is_relative_to(root):
                raise ValueError("无法核验链接文件")
            h.update(path.relative_to(root).as_posix().encode())
            h.update(hashlib.sha256(path.read_bytes()).digest())
    return h.hexdigest()


def verification_is_expired(verification: Mapping[str, Any] | None, *, now: float | None = None,
                            ttl_sec: float = VERIFICATION_TTL_SEC) -> bool:
    if not isinstance(verification, Mapping) or not verification.get("id"):
        return True
    at = verification.get("at")
    try:
        ts = float(at)
    except (TypeError, ValueError):
        return True
    current = time.time() if now is None else float(now)
    return not math.isfinite(ts) or ts <= 0 or (current - ts) > float(ttl_sec) or (ts - current) > 300.0


def verify_preview_token(
    verification: Mapping[str, Any] | None,
    *,
    verification_id: str,
    expected_binding: str,
    now: float | None = None,
    ttl_sec: float = VERIFICATION_TTL_SEC,
) -> tuple[bool, str]:
    """核验预览验证令牌是否匹配、未篡改、未过期且与当前源码/测试绑定一致。"""
    if not isinstance(verification, Mapping) or not verification.get("id"):
        return False, "缺少有效验证报告，请先运行仅测试"
    saved_id = str(verification.get("id") or "")
    saved_binding = str(verification.get("binding") or "")
    if not (saved_id.isascii() and str(verification_id).isascii() and verification_id
            and hmac.compare_digest(saved_id, str(verification_id))):
        return False, "验证标识不匹配，请刷新后重新测试"
    if verification_is_expired(verification, now=now, ttl_sec=ttl_sec):
        return False, "验证报告已过期，请重新运行仅测试"
    if not saved_binding.isascii() or not saved_binding or not hmac.compare_digest(saved_binding, str(expected_binding)):
        return False, "验证后源码或测试已变化，请重新运行仅测试"
    return True, ""
