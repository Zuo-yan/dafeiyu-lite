"""应用配置、持久化非敏感设置与官方二进制发现。"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from .api_secrets import ApiSecretStore, GeminiApiCredentials, VALID_GEMINI_PROVIDERS, mask_secret


PACKAGE_ROOT = Path(__file__).resolve().parent.parent

# 仅持久化非敏感运行选项，严禁保存任何密钥或 OpenID
PERSISTED_FIELDS = (
    "backend",
    "agy_model",
    "codex_effort",
    "model_routing_enabled",
    "fallback_model_1",
    "fallback_model_2",
    "model_cooldown_sec",
    "strict_tos_mode",
    "max_turns",
    "top_k_memories",
    "media_link_window_sec",
    "max_requests_per_hour",
    "min_five_hour_remaining_pct",
    "min_weekly_remaining_pct",
    "max_sticker_candidates",
    "sticker_cooldown_turns",
    "sticker_min_gap_turns",
    "bot_location_label",
    "bot_timezone",
    "user_location_label",
    "user_timezone",
    "post_review_mode",
    "post_review_model",
    "post_review_fallback_model",
    "post_review_timeout_sec",
    "decision_enabled",
    "decision_model",
    "decision_memory_rerank",
    "decision_patch_threshold",
    "decision_rewrite_threshold",
    "web_search_enabled",
    "web_search_threshold",
    "web_search_model",
    "web_search_timeout_sec",
    "gemini_api_provider",
)


def resolve_codex_bin() -> str | None:
    """按环境变量、PATH 和官方桌面安装目录解析 codex 可执行文件路径。"""
    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    in_path = shutil.which("codex")
    if in_path:
        return in_path

    for unix_cand in (
        Path.home() / ".local" / "bin" / "codex",
        Path.home() / ".npm-global" / "bin" / "codex",
        Path("/usr/local/bin/codex"),
    ):
        if unix_cand.is_file():
            return str(unix_cand)

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates = sorted(
            Path(local_app).glob("OpenAI/Codex/bin/*/codex.exe"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if candidates:
            return str(candidates[0])
    return None


def resolve_agy_bin() -> str | None:
    """按环境变量、PATH 和默认安装路径解析 agy 可执行文件路径。"""
    env_bin = os.environ.get("AGY_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin

    in_path = shutil.which("agy")
    if in_path:
        return in_path

    for unix_cand in (
        Path.home() / ".local" / "bin" / "agy",
        Path("/usr/local/bin/agy"),
    ):
        if unix_cand.is_file():
            return str(unix_cand)

    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidate = Path(local_app) / "agy" / "bin" / "agy.exe"
        if candidate.is_file():
            return str(candidate)
    return None


@dataclass(slots=True)
class AppConfig:
    """轻量单服务运行配置。"""

    backend: str = field(default_factory=lambda: os.environ.get("DAFEIYU_BACKEND", "agy_acp"))
    agy_model: str = field(default_factory=lambda: os.environ.get("DAFEIYU_AGY_MODEL", "gemini-4-neon-low"))
    agy_bin: str | None = field(default_factory=resolve_agy_bin)
    codex_bin: str | None = field(default_factory=resolve_codex_bin)
    codex_effort: str = "low"

    data_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "data")
    runtime_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime")
    db_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "dafeiyu_lite.sqlite3")
    persona_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "data" / "persona_v2.md")
    persona_backup_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "persona_backups")
    settings_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "settings.json")
    api_secrets_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "api_secrets.json")
    schema_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "data" / "group_reply_schema.json")
    stickers_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "data" / "stickers")
    stickers_manifest_path: Path = field(default_factory=lambda: PACKAGE_ROOT / "data" / "stickers_manifest.json")

    agy_sandbox_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "agy-sandbox")
    codex_sandbox_dir: Path = field(default_factory=lambda: PACKAGE_ROOT / "runtime" / "codex-sandbox")

    webui_host: str = field(default_factory=lambda: os.environ.get("DAFEIYU_WEBUI_HOST", "127.0.0.1"))
    webui_port: int = field(default_factory=lambda: int(os.environ.get("DAFEIYU_WEBUI_PORT", "18080")))

    # 合规与稳定性护栏参数（默认开启，可在 WebUI 护栏页自主切换）
    strict_tos_mode: bool = True
    max_turns: int = 12
    turn_topic_gap_sec: int = 900
    top_k_memories: int = 8
    media_link_window_sec: int = 30
    request_timeout_sec: float = 55.0

    quota_cache_ttl_sec: int = 900
    min_five_hour_remaining_pct: float = 10.0
    min_weekly_remaining_pct: float = 10.0
    max_requests_per_hour: int = 60
    max_session_tokens: int = 60000

    # 三级模型容灾路由保护（仅在 agy_acp 下按同一账号内官方模型自动回退）
    model_routing_enabled: bool = True
    fallback_model_1: str = field(default_factory=lambda: os.environ.get("DAFEIYU_FALLBACK_MODEL_1", "claude-sonnet-5-5-low"))
    fallback_model_2: str = field(default_factory=lambda: os.environ.get("DAFEIYU_FALLBACK_MODEL_2", "gemini-4-hydrogen-low"))
    model_cooldown_sec: int = 120

    # 后置记忆复核微调网关配置（off | smart | always）
    post_review_mode: str = field(default_factory=lambda: os.environ.get("DAFEIYU_POST_REVIEW_MODE", "smart"))
    post_review_model: str = field(default_factory=lambda: os.environ.get("DAFEIYU_POST_REVIEW_MODEL", "claude-sonnet-5-5-low"))
    post_review_fallback_model: str = field(
        default_factory=lambda: os.environ.get("DAFEIYU_POST_REVIEW_FALLBACK_MODEL", "gemini-4-hydrogen-low")
    )
    post_review_timeout_sec: float = 18.0

    # Gemini Decision 2 专用决策模型与轻量只读联网查证配置（API Key 仅从环境变量读取，绝不落盘）
    decision_enabled: bool = True
    decision_model: str = field(default_factory=lambda: os.environ.get("DAFEIYU_DECISION_MODEL", "gemini-decision-2"))
    decision_memory_rerank: bool = True
    decision_patch_threshold: float = 0.65
    decision_rewrite_threshold: float = 0.78
    web_search_enabled: bool = True
    web_search_threshold: float = 0.68
    web_search_model: str = field(default_factory=lambda: os.environ.get("DAFEIYU_WEB_SEARCH_MODEL", "gemini-3.5-flash-lite"))
    web_search_timeout_sec: float = 8.0
    gemini_api_provider: str = field(
        default_factory=lambda: os.environ.get("DAFEIYU_GEMINI_PROVIDER", "ai_studio")
    )

    # 表情包库筛选与防刷屏频率控制参数
    max_sticker_candidates: int = 12
    sticker_cooldown_turns: int = 3
    sticker_min_gap_turns: int = 2

    # 机器人所在机房位置、时区与群友位置、时区（默认美国俄勒冈州 <-> 中国北京时间）
    bot_location_label: str = field(
        default_factory=lambda: os.environ.get(
            "DAFEIYU_BOT_LOCATION",
            "美国俄勒冈州 The Dalles（Google Cloud us-west1 机房）",
        )
    )
    bot_timezone: str = field(default_factory=lambda: os.environ.get("DAFEIYU_BOT_TZ", "America/Los_Angeles"))
    user_location_label: str = field(default_factory=lambda: os.environ.get("DAFEIYU_USER_LOCATION", "中国"))
    user_timezone: str = field(default_factory=lambda: os.environ.get("DAFEIYU_USER_TZ", "Asia/Shanghai"))

    def __post_init__(self) -> None:
        """当调用方自定义 runtime_dir 且未显式覆盖 api_secrets_path 时，自动隔离到该 runtime_dir 内。"""
        default_runtime = PACKAGE_ROOT / "runtime"
        default_secrets = default_runtime / "api_secrets.json"
        if self.runtime_dir != default_runtime and self.api_secrets_path == default_secrets:
            self.api_secrets_path = self.runtime_dir / "api_secrets.json"

    def ensure_dirs(self) -> None:
        """确保运行时、备份目录与持久化沙箱目录存在（Windows 下避免临时目录被占用）。"""
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.persona_backup_dir.mkdir(parents=True, exist_ok=True)
        self.stickers_dir.mkdir(parents=True, exist_ok=True)
        self.agy_sandbox_dir.mkdir(parents=True, exist_ok=True)
        self.codex_sandbox_dir.mkdir(parents=True, exist_ok=True)

    def load_persisted_settings(self) -> None:
        """从 runtime/settings.json 加载用户通过 WebUI 定制的非敏感配置。"""
        if not self.settings_path.is_file():
            if self.backend not in ("agy_acp", "codex_app_server"):
                self.backend = "agy_acp"
            return
        try:
            raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            if self.backend not in ("agy_acp", "codex_app_server"):
                self.backend = "agy_acp"
            return
        if not isinstance(raw, dict):
            return
        for key in PERSISTED_FIELDS:
            if key not in raw:
                continue
            val = raw[key]
            cur = getattr(self, key)
            if isinstance(cur, bool):
                setattr(self, key, bool(val))
            elif isinstance(cur, int):
                setattr(self, key, int(val))
            elif isinstance(cur, float):
                setattr(self, key, float(val))
            elif isinstance(cur, str) and isinstance(val, str):
                setattr(self, key, val.strip())
        # 兼容清理已下线的历史后端配置（如 gemini_cli_acp），安全回退默认主后端
        if self.backend not in ("agy_acp", "codex_app_server"):
            self.backend = "agy_acp"
        if self.post_review_mode not in ("off", "smart", "always"):
            self.post_review_mode = "smart"
        if self.gemini_api_provider not in VALID_GEMINI_PROVIDERS:
            self.gemini_api_provider = "ai_studio"

    def save_persisted_settings(self) -> None:
        """将非敏感配置持久化写入 runtime/settings.json。"""
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        payload = {key: getattr(self, key) for key in PERSISTED_FIELDS}
        tmp = self.settings_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.settings_path)

    def resolve_gemini_credentials(self, *, provider: str | None = None) -> GeminiApiCredentials:
        """按「WebUI 独立密钥文件 -> 环境变量」优先级解析 AI Studio 或 Vertex AI 凭据。"""
        target = (provider or self.gemini_api_provider or "ai_studio").strip().lower()
        if target not in VALID_GEMINI_PROVIDERS:
            target = "ai_studio"
        stored = ApiSecretStore(self.api_secrets_path).load()

        if target == "vertex_ai":
            ui_key = stored.get("vertex_api_key", "")
            env_key = (os.environ.get("VERTEX_API_KEY") or os.environ.get("GOOGLE_CLOUD_API_KEY") or "").strip()
            api_key = ui_key or env_key
            source = "webui" if ui_key else ("env" if env_key else "none")
            project = (
                stored.get("vertex_project")
                or os.environ.get("VERTEX_PROJECT")
                or os.environ.get("GOOGLE_CLOUD_PROJECT")
                or ""
            ).strip()
            location = (
                stored.get("vertex_location")
                or os.environ.get("VERTEX_LOCATION")
                or "global"
            ).strip() or "global"
            return GeminiApiCredentials(
                provider="vertex_ai",
                api_key=api_key,
                source=source,
                vertex_project=project,
                vertex_location=location,
            )

        ui_key = stored.get("ai_studio_api_key", "")
        env_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        api_key = ui_key or env_key
        source = "webui" if ui_key else ("env" if env_key else "none")
        return GeminiApiCredentials(provider="ai_studio", api_key=api_key, source=source)

    def get_gemini_credentials_summary(self) -> dict:
        """返回双渠道脱敏配置摘要（严禁包含任何明文 API Key）。"""
        ai_creds = self.resolve_gemini_credentials(provider="ai_studio")
        vx_creds = self.resolve_gemini_credentials(provider="vertex_ai")
        active = vx_creds if self.gemini_api_provider == "vertex_ai" else ai_creds
        return {
            "active_provider": self.gemini_api_provider,
            "active_ready": active.configured,
            "ai_studio": {
                "configured": ai_creds.configured,
                "source": ai_creds.source,
                "masked": mask_secret(ai_creds.api_key),
            },
            "vertex_ai": {
                "configured": vx_creds.configured,
                "source": vx_creds.source,
                "masked": mask_secret(vx_creds.api_key),
                "project": vx_creds.vertex_project,
                "location": vx_creds.vertex_location,
            },
        }

    def get_gemini_api_key(self) -> str:
        """返回当前激活渠道解析出的 Gemini API Key（仅内存使用）。"""
        return self.resolve_gemini_credentials().api_key

    @staticmethod
    def get_tavily_api_key() -> str:
        """仅从环境变量读取可选的 Tavily 只读搜索 API Key。"""
        return (os.environ.get("TAVILY_API_KEY") or "").strip()

    def has_gemini_api_key(self) -> bool:
        return bool(self.get_gemini_api_key())

    def has_tavily_api_key(self) -> bool:
        return bool(self.get_tavily_api_key())
