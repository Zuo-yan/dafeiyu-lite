"""面向服务器实装的 Agy ACP 代码补丁提供者（AgyAcpPatchProvider）。

复用 dafeiyu-lite 既有 `AgyAcpBackend.complete_text`（官方 `agy acp --stdio`）：
- 将 `agy` 工作目录锁定在独立空白沙箱目录，避免提案阶段直接修改仓库源码；
- 自动从 `runtime/settings.json` 解析首选推理模型（可通过参数显式覆盖）；
- 支持 `async with` 生命周期管理，确保每次巡检结束后彻底关闭临时子进程，
  不占用 952 MiB VPS 常驻内存。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Mapping

from ..backends.agy_acp import AgyAcpBackend, filter_and_sort_models
from ..config import AppConfig
from .models import PatchProposal
from .patcher import parse_patch_proposal

DEFAULT_FALLBACK_MODEL = "gemini-4-neon-high"


def resolve_best_rsi_model(
    catalog: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> str:
    """自动选择当前目录里最强的推理模型（默认优先旗舰 `-high`，如 `gemini-4-neon-high`）。"""
    if catalog:
        sorted_cat = filter_and_sort_models(dict(catalog))
        if sorted_cat:
            ordered = list(sorted_cat.keys())
            top_id = ordered[0]
            top_fam = re.sub(r"-(?:low|medium|high|xhigh|max)$", "", top_id.lower())
            for cand in ordered:
                if cand.lower() == f"{top_fam}-high":
                    return cand
            for cand in ordered:
                if cand.lower() == f"{top_fam}-xhigh":
                    return cand
            for cand in ordered:
                if cand.lower() == f"{top_fam}-medium":
                    return cand
            return top_id

    # 目录尚未拉取时优先使用内置旗舰 Neon-High；若 settings.json 显式配置了更高代旗舰则沿用并升档至 -high
    if repo_root is not None:
        settings_path = Path(repo_root) / "runtime" / "settings.json"
        if settings_path.is_file():
            try:
                data = json.loads(settings_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    deep = str(data.get("dynamic_deep_model") or "").strip()
                    if deep and any(k in deep.lower() for k in ("neon", "opus", "ultra")):
                        fam = re.sub(r"-(?:low|medium|high|xhigh|max)$", "", deep)
                        return f"{fam}-high"
            except Exception:
                pass
    return DEFAULT_FALLBACK_MODEL


def resolve_default_agy_model(repo_root: Path, catalog: Mapping[str, str] | None = None) -> str:
    """解析 RSI 默认最强推理模型（兼容旧调用签名）。"""
    return resolve_best_rsi_model(catalog=catalog, repo_root=repo_root)


def resolve_agy_binary(explicit: str = "") -> str:
    """按显式参数 -> PATH -> ~/.local/bin/agy 顺序定位官方 `agy` 可执行文件。"""
    if explicit and Path(explicit).exists():
        return explicit
    found = shutil.which(explicit or "agy")
    if found:
        return found
    local_bin = Path.home() / ".local" / "bin" / ("agy.exe" if os.name == "nt" else "agy")
    if local_bin.is_file():
        return str(local_bin)
    return explicit or "agy"


class AgyAcpPatchProvider:
    """通过官方 `agy acp --stdio` 生成结构化代码补丁的实装 Provider。"""

    def __init__(
        self,
        *,
        repo_root: Path,
        model_id: str = "",
        agy_bin: str = "",
        timeout_sec: float = 120.0,
        sandbox_dir: Path | None = None,
        backend_factory=None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.model_id = (model_id or resolve_default_agy_model(self.repo_root)).strip() or DEFAULT_FALLBACK_MODEL
        self.agy_bin = resolve_agy_binary(agy_bin)
        self.timeout_sec = max(15.0, float(timeout_sec))
        self._explicit_sandbox = Path(sandbox_dir).resolve() if sandbox_dir is not None else None
        self._temp_dir: tempfile.TemporaryDirectory[str] | None = None
        self._backend_factory = backend_factory
        self._backend: AgyAcpBackend | None = None

    def _ensure_backend(self) -> AgyAcpBackend:
        if self._backend is not None:
            return self._backend
        if self._explicit_sandbox is not None:
            sb = self._explicit_sandbox
            sb.mkdir(parents=True, exist_ok=True)
        else:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="dafeiyu-rsi-agy-")
            sb = Path(self._temp_dir.name)

        cfg = AppConfig(
            backend="agy_acp",
            agy_bin=self.agy_bin,
            agy_model=self.model_id,
            agy_sandbox_dir=sb,
            request_timeout_sec=int(self.timeout_sec),
        )
        factory = self._backend_factory or AgyAcpBackend
        self._backend = factory(cfg)
        return self._backend

    async def __aenter__(self) -> "AgyAcpPatchProvider":
        self._ensure_backend()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def close(self) -> None:
        backend = self._backend
        self._backend = None
        if backend is not None:
            try:
                await backend.close()
            except Exception:
                pass
        if self._temp_dir is not None:
            try:
                self._temp_dir.cleanup()
            except Exception:
                pass
            self._temp_dir = None

    async def complete(self, prompt: str, purpose: str) -> tuple[str, str]:
        """返回原始文本，具体工作流分别解析提案列表或实验补丁。"""
        backend = self._ensure_backend()
        raw_text, used_model, _lat, _usage = await backend.complete_text(
            scope_key=f"rsi_code_lab:{purpose}",
            prompt_text=prompt,
            model_override=self.model_id,
            timeout_sec=self.timeout_sec,
            reset_scope=True,
        )
        return str(raw_text), str(used_model or self.model_id)

    async def propose(self, prompt: str, *, ticket_id: str, round_index: int) -> PatchProposal:
        t0 = time.perf_counter()
        raw_text, used_model = await self.complete(prompt, f"{ticket_id}:r{round_index}")
        return parse_patch_proposal(
            raw_text,
            model_id=used_model,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
