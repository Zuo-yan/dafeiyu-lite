"""第三方连接中心总管：统一管理插件注册、配置/密钥隔离、三级隐私权限、状态缓存与动作执行。"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any

from .base import (
    ActionResult,
    ActionSpec,
    BaseIntegration,
    IntegrationContext,
    PERMISSION_OWNER_WRITE,
    PERMISSION_PERSONAL_READ,
    PERMISSION_PUBLIC_QUERY,
)
from .secrets import IntegrationSecretStore
from .weather import WeatherIntegration

logger = logging.getLogger(__name__)

# 后续按单功能逐个接入的路线清单（展示在控制台「第三方连接」规划区）
PLANNED_INTEGRATIONS: tuple[dict[str, str], ...] = (
    {
        "service_id": "wiki_moegirl",
        "display_name": "萌娘百科 & 维基百科",
        "region": "cn",
        "auth_mode": "免申请 MediaWiki API",
        "summary": "作为大肥鱼可调用的知识库工具：按需搜索萌娘百科二次元梗、角色词条与配图，或查询中文维基百科摘要。",
    },
    {
        "service_id": "bilibili",
        "display_name": "Bilibili（B站）",
        "region": "cn",
        "auth_mode": "免申请解析 + 控制台扫码",
        "summary": "自动解析群/私聊发来的 B站视频链接与 BV 号；扫码后支持读取追番/历史及主人遥控点赞、收藏与稍后再看。",
    },
    {
        "service_id": "netease_music",
        "display_name": "网易云音乐",
        "region": "cn",
        "auth_mode": "控制台扫码 + 实时播放接收口",
        "summary": "读取最近常听、听歌排行与红心歌单，支持主人聊天遥控收藏红心与加入歌单；配合通用实时播放接口可秒级感知正在听的歌。",
    },
    {
        "service_id": "bangumi",
        "display_name": "Bangumi 番组计划",
        "region": "cn",
        "auth_mode": "官方 Access Token",
        "summary": "读取你的追番进度与评分，支持聊天直接标记「第 X 集已看」或加入想看。",
    },
    {
        "service_id": "ticktick",
        "display_name": "滴答清单（TickTick）",
        "region": "cn",
        "auth_mode": "官方 OAuth2",
        "summary": "感知今日待办与到期提醒，支持聊天直接让大肥鱼帮你新建日程提醒或勾选完成。",
    },
    {
        "service_id": "spotify",
        "display_name": "Spotify",
        "region": "global",
        "auth_mode": "官方 OAuth2",
        "summary": "秒级感知当前正在播放的歌曲与最近常听，支持主人遥控切歌/暂停/红心收藏/加歌单。",
    },
    {
        "service_id": "steam",
        "display_name": "Steam",
        "region": "global",
        "auth_mode": "官方 Web API Key",
        "summary": "实时感知正在玩的游戏、近两周游玩时长、成就进度与游戏库状态。",
    },
    {
        "service_id": "discord",
        "display_name": "Discord",
        "region": "global",
        "auth_mode": "官方 Bot Token / Webhook",
        "summary": "向指定 Discord 频道转发/发送消息、查看在线状态，并支持未来跨平台同步接入。",
    },
)

_URL_PATTERN = re.compile(r"https?://([^\s<>\"'）】\]，。！？]+)", re.IGNORECASE)


def sanitize_qq_outbound_urls(text: str) -> str:
    """当 QQ 官方接口因包含未加白外链（40034005）拒发时，自动脱敏 URL 协议头并保留可读短提示。"""
    def _repl(match: re.Match[str]) -> str:
        body = match.group(1).rstrip(".,;:!?)")
        # 避免残留域名被腾讯正则再次拦截，将点号替换为中间点
        safe = body.replace(".", "·")
        return f"「{safe[:64]}」"

    return _URL_PATTERN.sub(_repl, text or "")


class IntegrationManager:
    """统一管理全部第三方连接器、三级权限门控、缓存刷新与通用实时播放状态。"""

    NOW_PLAYING_TTL_SEC = 600.0  # 10 分钟未续报自动过期

    def __init__(self, config_path: Path, secrets_path: Path) -> None:
        self.config_path = Path(config_path)
        self.secret_store = IntegrationSecretStore(secrets_path)
        self._services: dict[str, BaseIntegration] = {}
        self._configs: dict[str, dict[str, Any]] = {}
        self._now_playing: dict[str, Any] = {}
        self._last_error: dict[str, str] = {}

        self.register(WeatherIntegration())
        self._load_configs()

    def register(self, service: BaseIntegration) -> None:
        self._services[service.service_id] = service

    def _load_configs(self) -> None:
        loaded: dict[str, Any] = {}
        if self.config_path.is_file():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    loaded = raw
            except (OSError, json.JSONDecodeError):
                loaded = {}
        merged: dict[str, dict[str, Any]] = {}
        for sid, svc in self._services.items():
            base = svc.default_config()
            saved = loaded.get(sid)
            if isinstance(saved, dict):
                base.update(saved)
            merged[sid] = base
        # 保留通用 now_playing 开关配置
        np_cfg = loaded.get("_now_playing")
        merged["_now_playing"] = {
            "enabled": bool(np_cfg.get("enabled", True)) if isinstance(np_cfg, dict) else True,
            "allow_in_group": bool(np_cfg.get("allow_in_group", False)) if isinstance(np_cfg, dict) else False,
        }
        self._configs = merged

    def _save_configs(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.config_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._configs, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.config_path)

    def get_config(self, service_id: str) -> dict[str, Any]:
        return dict(self._configs.get(service_id, {}))

    def update_service(
        self,
        service_id: str,
        *,
        config_updates: dict[str, Any] | None = None,
        secret_updates: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if service_id not in self._services:
            raise ValueError(f"未知的第三方服务: {service_id}")
        cur = dict(self._configs.get(service_id, self._services[service_id].default_config()))
        if config_updates:
            for k, v in config_updates.items():
                if k in ("enabled", "allow_in_group"):
                    cur[k] = bool(v)
                elif isinstance(v, (str, int, float, bool)):
                    cur[k] = v.strip() if isinstance(v, str) else v
        self._configs[service_id] = cur
        self._save_configs()
        if secret_updates:
            self.secret_store.update_service(service_id, secret_updates)
        return self.get_service_summary(service_id)

    def clear_service_secrets(self, service_id: str) -> dict[str, Any]:
        if service_id not in self._services:
            raise ValueError(f"未知的第三方服务: {service_id}")
        self.secret_store.clear_service(service_id)
        return self.get_service_summary(service_id)

    def update_now_playing(
        self,
        *,
        title: str = "",
        artist: str = "",
        album: str = "",
        source_app: str = "",
        playing: bool = True,
        allow_in_group: bool | None = None,
    ) -> dict[str, Any]:
        """接收外部（如 Windows SMTC 托盘小助手）上报的实时播放状态。"""
        if allow_in_group is not None:
            self._configs.setdefault("_now_playing", {"enabled": True, "allow_in_group": False})
            self._configs["_now_playing"]["allow_in_group"] = bool(allow_in_group)
            self._save_configs()
        clean_title = (title or "").strip()[:120]
        if not clean_title or not playing:
            if allow_in_group is None or not clean_title or not playing:
                if not (allow_in_group is not None and not clean_title and playing):
                    self._now_playing = {}
            return {
                "active": bool(self._now_playing),
                "allow_in_group": bool(self._configs.get("_now_playing", {}).get("allow_in_group", False)),
            }
        self._now_playing = {
            "title": clean_title,
            "artist": (artist or "").strip()[:80],
            "album": (album or "").strip()[:80],
            "source_app": (source_app or "").strip()[:40],
            "playing": True,
            "updated_at": time.time(),
        }
        return {
            "active": True,
            "allow_in_group": bool(self._configs.get("_now_playing", {}).get("allow_in_group", False)),
            **self._now_playing,
        }

    def get_now_playing_line(self, ctx: IntegrationContext) -> str | None:
        np_cfg = self._configs.get("_now_playing", {})
        if not np_cfg.get("enabled", True):
            return None
        if not self._now_playing:
            return None
        if (time.time() - float(self._now_playing.get("updated_at") or 0.0)) > self.NOW_PLAYING_TTL_SEC:
            self._now_playing = {}
            return None
        if ctx.scope_type == "group" and not np_cfg.get("allow_in_group", False):
            return None
        if ctx.scope_type == "private" and not ctx.is_owner:
            return None
        title = self._now_playing["title"]
        artist = self._now_playing.get("artist", "")
        app = self._now_playing.get("source_app", "")
        src_part = f"（{app}）" if app else ""
        song_part = f"{artist}《{title}》" if artist else f"《{title}》"
        return f"主人此刻正在播放{src_part}：{song_part}"

    def _can_read_ambient(self, svc: BaseIntegration, cfg: dict[str, Any], ctx: IntegrationContext) -> bool:
        if not cfg.get("enabled", False):
            return False
        if not svc.is_personal_ambient:
            return True
        if ctx.scope_type == "private":
            return bool(ctx.is_owner)
        return bool(cfg.get("allow_in_group", False))

    def _can_use_action(self, spec: ActionSpec, cfg: dict[str, Any], ctx: IntegrationContext) -> bool:
        if not cfg.get("enabled", False):
            return False
        if spec.permission == PERMISSION_OWNER_WRITE:
            return bool(ctx.is_owner)
        if spec.permission == PERMISSION_PERSONAL_READ:
            if ctx.scope_type == "private":
                return bool(ctx.is_owner)
            return bool(cfg.get("allow_in_group", False))
        return True

    async def refresh_ambient_caches(self) -> dict[str, str]:
        """后台定时刷新所有已启用连接器的状态缓存（单连接器出错不影响其他服务）。"""
        refreshed: dict[str, str] = {}
        for sid, svc in self._services.items():
            cfg = self.get_config(sid)
            if not cfg.get("enabled", False):
                continue
            secrets = self.secret_store.get_service(sid)
            if not svc.is_configured(cfg, secrets):
                continue
            try:
                line = await svc.refresh_cache(cfg, secrets)
                if line:
                    refreshed[sid] = line
                self._last_error.pop(sid, None)
            except Exception as err:
                self._last_error[sid] = f"{type(err).__name__}: {err}"
                logger.warning("刷新第三方集成 %s 缓存失败: %s", sid, err)
        return refreshed

    async def build_prompt_context(self, ctx: IntegrationContext, user_text: str) -> tuple[str, str]:
        """返回 `(ambient_and_enrichment_text, available_actions_guide)` 供本轮主提示词注入。"""
        ambient_lines: list[str] = []
        enriched_lines: list[str] = []
        action_lines: list[str] = []

        np_line = self.get_now_playing_line(ctx)
        if np_line:
            ambient_lines.append(f"- {np_line}")

        for sid, svc in self._services.items():
            cfg = self.get_config(sid)
            if not cfg.get("enabled", False):
                continue
            secrets = self.secret_store.get_service(sid)
            if not svc.is_configured(cfg, secrets):
                continue

            if self._can_read_ambient(svc, cfg, ctx):
                cached = svc.get_cached_ambient(cfg)
                if cached:
                    ambient_lines.append(f"- [{svc.display_name}] {cached}")

            try:
                enriched = await svc.enrich_message(user_text, ctx, cfg, secrets)
                if enriched:
                    enriched_lines.append(f"- [{svc.display_name}预解析] {enriched}")
            except Exception as err:
                logger.warning("第三方链接预解析失败 (%s): %s", sid, err)

            for spec in svc.list_actions():
                if self._can_use_action(spec, cfg, ctx):
                    role_tag = "主人写操作" if spec.permission == PERMISSION_OWNER_WRITE else "查询"
                    action_lines.append(
                        f'  - service="{sid}", action="{spec.name}"（{role_tag}）：{spec.description}；params={spec.params_hint}'
                    )

        context_parts: list[str] = []
        if ambient_lines:
            context_parts.append("当前已感知到的实时外部状态（自然聊到相关话题时可顺口接梗，别生硬播报）：\n" + "\n".join(ambient_lines))
        if enriched_lines:
            context_parts.append("本条消息自动解析到的外部内容：\n" + "\n".join(enriched_lines))

        actions_guide = ""
        if action_lines:
            actions_guide = (
                "可选第三方连接动作（integration_op，平时不需要调用时省略或填 null）：\n"
                "当用户明确要求查询实时外部数据（如问另一个城市的天气）或主人明确要求执行遥控操作时，可返回可选字段：\n"
                '"integration_op": {"service": "...", "action": "...", "params": {...}}\n'
                "当前可用动作：\n" + "\n".join(action_lines)
            )
        return "\n\n".join(context_parts), actions_guide

    async def execute_op(self, op: dict[str, Any] | None, ctx: IntegrationContext) -> ActionResult | None:
        """严格校验三级隐私与主人写权限后执行模型请求的第三方动作。"""
        if not isinstance(op, dict):
            return None
        sid = str(op.get("service") or "").strip()
        action = str(op.get("action") or "").strip()
        params = op.get("params") if isinstance(op.get("params"), dict) else {}
        if not sid or not action or action == "none":
            return None
        svc = self._services.get(sid)
        if svc is None:
            return ActionResult(ok=False, summary=f"未注册的第三方服务：{sid}", error="unknown_service")
        cfg = self.get_config(sid)
        if not cfg.get("enabled", False):
            return ActionResult(ok=False, summary=f"第三方服务「{svc.display_name}」尚未启用", error="disabled")
        spec = next((a for a in svc.list_actions() if a.name == action), None)
        if spec is None:
            return ActionResult(ok=False, summary=f"服务「{svc.display_name}」不支持动作 {action}", error="unknown_action")

        if not self._can_use_action(spec, cfg, ctx):
            if spec.permission == PERMISSION_OWNER_WRITE:
                return ActionResult(ok=False, summary="该遥控操作仅限主人本人触发哦", error="owner_only")
            return ActionResult(ok=False, summary="当前会话未开放此个人账号查询权限", error="scope_forbidden")

        secrets = self.secret_store.get_service(sid)
        try:
            res = await svc.execute_action(
                action,
                params,
                ctx,
                cfg,
                secrets,
                lambda upd: self.update_service(sid, config_updates=upd),
            )
            self._last_error.pop(sid, None)
            return res
        except Exception as err:
            self._last_error[sid] = f"{type(err).__name__}: {err}"
            logger.warning("执行第三方动作失败 (%s.%s): %s", sid, action, err)
            return ActionResult(ok=False, summary=f"{svc.display_name}调用失败：{err}", error=str(err))

    async def test_service(self, service_id: str) -> dict[str, Any]:
        svc = self._services.get(service_id)
        if svc is None:
            raise ValueError(f"未知的第三方服务: {service_id}")
        cfg = self.get_config(service_id)
        secrets = self.secret_store.get_service(service_id)
        try:
            res = await svc.test_connection(cfg, secrets)
            self._last_error.pop(service_id, None)
            return res
        except Exception as err:
            self._last_error[service_id] = f"{type(err).__name__}: {err}"
            return {"ok": False, "detail": f"{type(err).__name__}: {err}"}

    def get_service_summary(self, service_id: str) -> dict[str, Any]:
        svc = self._services[service_id]
        cfg = self.get_config(service_id)
        secrets = self.secret_store.get_service(service_id)
        return {
            "service_id": svc.service_id,
            "display_name": svc.display_name,
            "region": svc.region,
            "auth_mode": svc.auth_mode,
            "category": svc.category,
            "description": svc.description,
            "is_personal_ambient": svc.is_personal_ambient,
            "enabled": bool(cfg.get("enabled", False)),
            "allow_in_group": bool(cfg.get("allow_in_group", False)),
            "configured": svc.is_configured(cfg, secrets),
            "config": cfg,
            "config_schema": svc.config_schema(),
            "secret_fields": svc.secret_fields(),
            "secrets_masked": self.secret_store.masked_summary(service_id),
            "cached_ambient": svc.get_cached_ambient(cfg) or "",
            "last_error": self._last_error.get(service_id, ""),
            "actions": [
                {
                    "name": a.name,
                    "description": a.description,
                    "permission": a.permission,
                    "needs_followup": a.needs_followup,
                }
                for a in svc.list_actions()
            ],
        }

    def list_summary(self) -> dict[str, Any]:
        items = [self.get_service_summary(sid) for sid in self._services]
        np_active = bool(
            self._now_playing
            and (time.time() - float(self._now_playing.get("updated_at") or 0.0)) <= self.NOW_PLAYING_TTL_SEC
        )
        return {
            "items": items,
            "enabled_count": sum(1 for x in items if x["enabled"]),
            "now_playing": {
                "active": np_active,
                "title": self._now_playing.get("title", "") if np_active else "",
                "artist": self._now_playing.get("artist", "") if np_active else "",
                "source_app": self._now_playing.get("source_app", "") if np_active else "",
                "allow_in_group": bool(self._configs.get("_now_playing", {}).get("allow_in_group", False)),
            },
            "planned": list(PLANNED_INTEGRATIONS),
        }
