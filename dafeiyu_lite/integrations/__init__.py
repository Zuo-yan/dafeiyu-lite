"""第三方账号与外部 API 连接中心（插件化底座 + 三级隐私/主人写权限门控）。"""

from .base import (
    ActionResult,
    ActionSpec,
    BaseIntegration,
    IntegrationContext,
    PERMISSION_OWNER_WRITE,
    PERMISSION_PERSONAL_READ,
    PERMISSION_PUBLIC_QUERY,
)
from .manager import IntegrationManager, PLANNED_INTEGRATIONS, sanitize_qq_outbound_urls
from .secrets import IntegrationSecretStore
from .weather import WeatherIntegration

__all__ = [
    "ActionResult",
    "ActionSpec",
    "BaseIntegration",
    "IntegrationContext",
    "IntegrationManager",
    "IntegrationSecretStore",
    "PERMISSION_OWNER_WRITE",
    "PERMISSION_PERSONAL_READ",
    "PERMISSION_PUBLIC_QUERY",
    "PLANNED_INTEGRATIONS",
    "WeatherIntegration",
    "sanitize_qq_outbound_urls",
]
