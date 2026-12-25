"""实时天气与空气质量拓展（Open-Meteo）：全国 34 省 330+ 地级市二级联动选择 + 智能跟随「时空自知」。"""

from __future__ import annotations

import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Callable

import aiohttp

from dafeiyu_lite.integrations.base import (
    ActionResult,
    ActionSpec,
    BaseIntegration,
    IntegrationContext,
    PERMISSION_OWNER_WRITE,
    PERMISSION_PUBLIC_QUERY,
)

logger = logging.getLogger(__name__)

SYNC_SPACETIME_VALUE = "__sync_spacetime__"

# 常用城市瞬时坐标表（跳过地理编码，零延迟命中）
_FIXED_CITY_COORDS: dict[str, tuple[float, float, str]] = {
    "北京": (39.9042, 116.4074, "北京市"),
    "上海": (31.2304, 121.4737, "上海市"),
    "天津": (39.3434, 117.3616, "天津市"),
    "重庆": (29.5630, 106.5516, "重庆市"),
    "杭州": (30.2741, 120.1551, "浙江省·杭州市"),
    "南京": (32.0603, 118.7969, "江苏省·南京市"),
    "苏州": (31.2989, 120.5853, "江苏省·苏州市"),
    "无锡": (31.4912, 120.3119, "江苏省·无锡市"),
    "常州": (31.7736, 119.9540, "江苏省·常州市"),
    "徐州": (34.2044, 117.2839, "江苏省·徐州市"),
    "南通": (32.0303, 120.8747, "江苏省·南通市"),
    "宁波": (29.8683, 121.5440, "浙江省·宁波市"),
    "温州": (27.9943, 120.6994, "浙江省·温州市"),
    "合肥": (31.8206, 117.2272, "安徽省·合肥市"),
    "福州": (26.0745, 119.2965, "福建省·福州市"),
    "厦门": (24.4798, 118.0894, "福建省·厦门市"),
    "济南": (36.6512, 117.1201, "山东省·济南市"),
    "青岛": (36.0671, 120.3826, "山东省·青岛市"),
    "南昌": (28.6829, 115.8582, "江西省·南昌市"),
    "广州": (23.1291, 113.2644, "广东省·广州市"),
    "深圳": (22.5431, 114.0579, "广东省·深圳市"),
    "东莞": (23.0207, 113.7518, "广东省·东莞市"),
    "佛山": (23.0215, 113.1214, "广东省·佛山市"),
    "珠海": (22.2710, 113.5767, "广东省·珠海市"),
    "南宁": (22.8170, 108.3665, "广西·南宁市"),
    "海口": (20.0440, 110.1983, "海南省·海口市"),
    "三亚": (18.2528, 109.5120, "海南省·三亚市"),
    "石家庄": (38.0428, 114.5149, "河北省·石家庄市"),
    "太原": (37.8706, 112.5489, "山西省·太原市"),
    "呼和浩特": (40.8424, 111.7492, "内蒙古·呼和浩特市"),
    "沈阳": (41.8057, 123.4315, "辽宁省·沈阳市"),
    "大连": (38.9140, 121.6147, "辽宁省·大连市"),
    "长春": (43.8171, 125.3235, "吉林省·长春市"),
    "哈尔滨": (45.8038, 126.5349, "黑龙江·哈尔滨市"),
    "武汉": (30.5928, 114.3055, "湖北省·武汉市"),
    "长沙": (28.2282, 112.9388, "湖南省·长沙市"),
    "郑州": (34.7466, 113.6253, "河南省·郑州市"),
    "成都": (30.5728, 104.0668, "四川省·成都市"),
    "昆明": (24.8801, 102.8329, "云南省·昆明市"),
    "贵阳": (26.6470, 106.6302, "贵州省·贵阳市"),
    "拉萨": (29.6525, 91.1721, "西藏·拉萨市"),
    "西安": (34.3416, 108.9398, "陕西省·西安市"),
    "兰州": (36.0611, 103.8343, "甘肃省·兰州市"),
    "西宁": (36.6171, 101.7782, "青海省·西宁市"),
    "银川": (38.4872, 106.2309, "宁夏·银川市"),
    "乌鲁木齐": (43.8256, 87.6168, "新疆·乌鲁木齐市"),
    "香港": (22.3193, 114.1694, "香港"),
    "澳门": (22.1987, 113.5439, "澳门"),
    "台北": (25.0330, 121.5654, "台北"),
    "高雄": (22.6273, 120.3014, "高雄"),
    "东京": (35.6762, 139.6503, "东京"),
    "大阪": (34.6937, 135.5023, "大阪"),
    "京都": (35.0116, 135.7681, "京都"),
    "首尔": (37.5665, 126.9780, "首尔"),
    "新加坡": (1.3521, 103.8198, "新加坡"),
    "吉隆坡": (3.1390, 101.6869, "吉隆坡"),
    "曼谷": (13.7563, 100.5018, "曼谷"),
    "悉尼": (-33.8688, 151.2093, "悉尼"),
    "伦敦": (51.5072, -0.1276, "伦敦"),
    "巴黎": (48.8566, 2.3522, "巴黎"),
    "纽约": (40.7128, -74.0060, "纽约"),
    "洛杉矶": (34.0522, -118.2437, "洛杉矶"),
    "西雅图": (47.6062, -122.3321, "西雅图"),
}

_FALLBACK_REGIONS: list[dict[str, Any]] = [
    {
        "province": "智能联动",
        "cities": [{"value": SYNC_SPACETIME_VALUE, "label": "自动跟随「时空自知」主人地点"}],
    },
    {"province": "直辖市", "cities": ["北京", "上海", "天津", "重庆"]},
    {"province": "江苏省", "cities": ["南京", "无锡", "徐州", "常州", "苏州", "南通"]},
]


def _load_regions() -> tuple[list[dict[str, Any]], dict[str, str]]:
    """从同目录 cn_regions.json 加载全量省/市表，并建立 city -> province 反查索引。"""
    path = Path(__file__).with_name("cn_regions.json")
    regions = _FALLBACK_REGIONS
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, list) and loaded:
                regions = loaded
        except (OSError, json.JSONDecodeError) as err:
            logger.warning("读取 cn_regions.json 失败，使用内置兜底表: %s", err)

    city_to_prov: dict[str, str] = {}
    for entry in regions:
        if not isinstance(entry, dict):
            continue
        prov = str(entry.get("province") or "").strip()
        if prov in ("智能联动", "常用海外"):
            continue
        for item in entry.get("cities") or []:
            if isinstance(item, str):
                cname = item.strip()
            elif isinstance(item, dict):
                cname = str(item.get("value") or "").strip()
            else:
                continue
            if cname and cname != SYNC_SPACETIME_VALUE:
                city_to_prov[cname] = prov
    return regions, city_to_prov


_REGIONS, _CITY_TO_PROVINCE = _load_regions()
_ALL_KNOWN_CITIES: tuple[str, ...] = tuple(
    sorted(set(_FIXED_CITY_COORDS.keys()) | set(_CITY_TO_PROVINCE.keys()), key=len, reverse=True)
)

_WMO_ZH: dict[int, str] = {
    0: "晴朗",
    1: "大部晴朗",
    2: "多云",
    3: "阴天",
    45: "有雾",
    48: "冻雾",
    51: "小毛毛雨",
    53: "毛毛雨",
    55: "浓毛毛雨",
    56: "冻毛毛雨",
    57: "强冻毛毛雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "小冻雨",
    67: "强冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "雪粒",
    80: "小阵雨",
    81: "阵雨",
    82: "强阵雨",
    85: "小阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴小冰雹",
    99: "强雷暴伴冰雹",
}


def describe_wmo_code(code: int) -> str:
    return _WMO_ZH.get(int(code), f"天气码{code}")


def describe_aqi(aqi: int | None) -> str:
    if aqi is None:
        return ""
    if aqi <= 50:
        return f"AQI {aqi}(优)"
    if aqi <= 100:
        return f"AQI {aqi}(良)"
    if aqi <= 150:
        return f"AQI {aqi}(轻度污染)"
    if aqi <= 200:
        return f"AQI {aqi}(中度污染)"
    return f"AQI {aqi}(重度污染)"


def _clean_city_name(raw: str) -> str:
    s = (raw or "").strip()
    s = re.sub(r"[省市县区]$", "", s) if len(s) >= 3 and re.fullmatch(r"[\u4e00-\u9fff]+", s) else s
    return s.strip()[:40]


def _short_province_token(prov: str) -> str:
    p = (prov or "").strip()
    for suffix in ("壮族自治区", "回族自治区", "维吾尔自治区", "自治区", "特别行政区", "省", "市"):
        if p.endswith(suffix):
            return p[: -len(suffix)]
    return p


def _match_city_from_location(location_text: str) -> str:
    text = (location_text or "").strip()
    if not text:
        return ""
    # 按城市名长度倒序匹配，覆盖全部 330+ 地级市，避免短名误命中
    for city in _ALL_KNOWN_CITIES:
        if city in text:
            return city
    return ""


class WeatherIntegration(BaseIntegration):
    """实时天气与空气质量感知（Open-Meteo，全国省市二级联动 + 智能跟随「时空自知」）。"""

    service_id = "weather"
    display_name = "实时天气与空气质量"
    plugin_version = "1.2.0"
    region = "cn"
    auth_mode = "none"
    category = "companion"
    description = (
        "自动感知你所在城市的实时气温、体感温度、今日最高/最低温、降雨概率与空气质量（AQI），"
        "天冷、降温、下雨或雾霾时在聊天中自然提醒穿衣带伞；聊天里也能随时问任意其他城市的天气，"
        "或让主人一句话切换关注城市。"
    )
    is_personal_ambient = True

    CACHE_TTL_SEC = 900.0  # 15 分钟缓存

    def __init__(self) -> None:
        self._geo_cache: dict[str, tuple[float, float, str]] = {}
        self._weather_cache: dict[str, tuple[float, dict[str, Any], str]] = {}

    def default_config(self) -> dict[str, Any]:
        return {
            "enabled": False,
            "allow_in_group": False,
            "city": "北京",
        }

    def config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "city",
                "label": "默认关注地区（按省/大区 → 城市二级选择）",
                "type": "region_select",
                "default": "北京",
                "regions": _REGIONS,
            }
        ]

    def is_configured(self, config: dict[str, Any], secrets: dict[str, str]) -> bool:
        return bool(str(config.get("city") or "").strip())

    def _effective_city(self, config: dict[str, Any]) -> tuple[str, str]:
        selected = str(config.get("city") or "北京").strip() or "北京"
        if selected == SYNC_SPACETIME_VALUE:
            host_loc = self.host_user_location()
            matched = _match_city_from_location(host_loc)
            if matched:
                return matched, f"已从「时空自知」地点「{host_loc}」自动识别为「{matched}」"
            return (
                "北京",
                f"当前「时空自知」地点「{host_loc or '未填写'}」未包含具体城市，暂按「北京」兜底（建议在上方直接选定省市或细化时空地点）",
            )
        return selected, ""

    def list_actions(self) -> tuple[ActionSpec, ...]:
        return (
            ActionSpec(
                name="query_city",
                description="实时查询任意指定城市的当前天气、今日高低温、降雨概率与空气质量",
                permission=PERMISSION_PUBLIC_QUERY,
                params_hint='{"city": "城市名，如 常州/上海/东京"}',
                needs_followup=True,
            ),
            ActionSpec(
                name="set_city",
                description="将主人默认关注的天气城市切换为新城市并立即刷新状态",
                permission=PERMISSION_OWNER_WRITE,
                params_hint='{"city": "新城市名，如 常州/杭州"}',
                needs_followup=False,
            ),
        )

    async def _resolve_city(self, city_raw: str) -> tuple[float, float, str]:
        raw = (city_raw or "").strip()
        if not raw:
            raise ValueError("城市名称不能为空")
        key = _clean_city_name(raw)
        if key in self._geo_cache:
            return self._geo_cache[key]
        if key in _FIXED_CITY_COORDS:
            self._geo_cache[key] = _FIXED_CITY_COORDS[key]
            return _FIXED_CITY_COORDS[key]

        has_cjk = bool(re.search(r"[\u4e00-\u9fff]", raw))
        prov_hint = _short_province_token(_CITY_TO_PROVINCE.get(key, ""))
        # 修复 Open-Meteo GeoNames 中文搜索坑：例如搜「常州」为空，但搜「常州市」精准命中
        queries: list[str] = []
        if has_cjk and not raw.endswith(("市", "县", "区", "盟", "州")):
            queries.append(f"{key}市")
        if raw not in queries:
            queries.append(raw)
        if key and key not in queries:
            queries.append(key)

        timeout = aiohttp.ClientTimeout(total=6.0)
        url = "https://geocoding-api.open-meteo.com/v1/search"
        results: list[dict[str, Any]] = []
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for q_name in queries:
                params = {"name": q_name, "count": "8", "language": "zh", "format": "json"}
                async with session.get(url, params=params) as resp:
                    if resp.status != 200:
                        continue
                    payload = await resp.json()
                hits = payload.get("results") or []
                if hits:
                    results = hits
                    break

        if not results:
            raise ValueError(f"未找到城市「{raw}」，请尝试选择或输入地级市全称（如常州市）")

        picked = results[0]
        if has_cjk:
            cn_hits = [
                r for r in results
                if str(r.get("country_code") or "").upper() in ("CN", "HK", "MO", "TW")
            ]
            if cn_hits:
                picked = cn_hits[0]
                if prov_hint:
                    prov_hit = next(
                        (r for r in cn_hits if prov_hint in str(r.get("admin1") or "")),
                        None,
                    )
                    if prov_hit is not None:
                        picked = prov_hit

        lat = float(picked["latitude"])
        lon = float(picked["longitude"])
        name = str(picked.get("name") or raw).strip()
        admin1 = str(picked.get("admin1") or "").strip()
        label = f"{name}" if (not admin1 or admin1 == name) else f"{admin1}·{name}"
        resolved = (lat, lon, label)
        self._geo_cache[key] = resolved
        return resolved

    async def fetch_city_weather(self, city_raw: str, *, force: bool = False) -> tuple[dict[str, Any], str]:
        key = _clean_city_name(city_raw)
        now = time.time()
        cached = self._weather_cache.get(key)
        if not force and cached and (now - cached[0]) < self.CACHE_TTL_SEC:
            return cached[1], cached[2]

        lat, lon, label = await self._resolve_city(city_raw)
        timeout = aiohttp.ClientTimeout(total=7.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            f_params = {
                "latitude": f"{lat:.4f}",
                "longitude": f"{lon:.4f}",
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                "forecast_days": "2",
                "timezone": "auto",
            }
            async with session.get("https://api.open-meteo.com/v1/forecast", params=f_params) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"天气接口 HTTP {resp.status}")
                w_json = await resp.json()

            aqi_val: int | None = None
            try:
                a_params = {
                    "latitude": f"{lat:.4f}",
                    "longitude": f"{lon:.4f}",
                    "current": "us_aqi",
                    "timezone": "auto",
                }
                async with session.get("https://air-quality-api.open-meteo.com/v1/air-quality", params=a_params) as aresp:
                    if aresp.status == 200:
                        a_json = await aresp.json()
                        raw_aqi = (a_json.get("current") or {}).get("us_aqi")
                        if raw_aqi is not None:
                            aqi_val = int(round(float(raw_aqi)))
            except Exception:
                aqi_val = None

        cur = w_json.get("current") or {}
        daily = w_json.get("daily") or {}
        temp = cur.get("temperature_2m")
        feels = cur.get("apparent_temperature")
        humidity = cur.get("relative_humidity_2m")
        wcode = int(cur.get("weather_code") or 0)
        wind = cur.get("wind_speed_10m")
        t_max = (daily.get("temperature_2m_max") or [None])[0]
        t_min = (daily.get("temperature_2m_min") or [None])[0]
        rain_prob = (daily.get("precipitation_probability_max") or [None])[0]

        cond = describe_wmo_code(wcode)
        aqi_text = describe_aqi(aqi_val)
        tips: list[str] = []
        if rain_prob is not None and int(rain_prob) >= 50:
            tips.append(f"今日降水概率{int(rain_prob)}%建议带伞")
        if temp is not None and float(temp) <= 8.0:
            tips.append("气温偏冷注意保暖")
        elif temp is not None and float(temp) >= 32.0:
            tips.append("天气炎热注意防暑补水")
        if aqi_val is not None and aqi_val > 120:
            tips.append("空气质量偏弱户外可戴口罩")

        parts = [f"{label}实时天气：{cond}"]
        if temp is not None:
            t_part = f"{round(float(temp), 1)}°C"
            if feels is not None:
                t_part += f"（体感{round(float(feels), 1)}°C）"
            parts.append(t_part)
        if t_min is not None and t_max is not None:
            parts.append(f"今日{round(float(t_min))}~{round(float(t_max))}°C")
        if humidity is not None:
            parts.append(f"湿度{int(round(float(humidity)))}%")
        if wind is not None:
            parts.append(f"风速{round(float(wind), 1)}km/h")
        if aqi_text:
            parts.append(aqi_text)
        if tips:
            parts.append("；".join(tips))
        summary = "，".join(parts)

        data = {
            "city": label,
            "lat": lat,
            "lon": lon,
            "condition": cond,
            "weather_code": wcode,
            "temp_c": temp,
            "feels_like_c": feels,
            "humidity_pct": humidity,
            "wind_kmh": wind,
            "temp_min_c": t_min,
            "temp_max_c": t_max,
            "rain_prob_pct": rain_prob,
            "us_aqi": aqi_val,
            "updated_at": now,
        }
        self._weather_cache[key] = (now, data, summary)
        return data, summary

    async def refresh_cache(self, config: dict[str, Any], secrets: dict[str, str]) -> str | None:
        city, _note = self._effective_city(config)
        if not city:
            return None
        _data, summary = await self.fetch_city_weather(city, force=False)
        return summary

    def get_cached_ambient(self, config: dict[str, Any]) -> str | None:
        city, note = self._effective_city(config)
        if not city:
            return None
        key = _clean_city_name(city)
        cached = self._weather_cache.get(key)
        if not cached:
            return None
        if (time.time() - cached[0]) > 5400.0:
            return None
        return f"{cached[2]}（{note}）" if note and "兜底" in note else cached[2]

    async def execute_action(
        self,
        action: str,
        params: dict[str, Any],
        ctx: IntegrationContext,
        config: dict[str, Any],
        secrets: dict[str, str],
        update_config: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> ActionResult:
        if action == "query_city":
            fallback_city, _note = self._effective_city(config)
            target = str((params or {}).get("city") or fallback_city or "").strip()
            if not target:
                return ActionResult(ok=False, summary="缺少要查询的城市名", error="missing city")
            data, summary = await self.fetch_city_weather(target, force=True)
            return ActionResult(ok=True, summary=summary, data=data, needs_followup=True)

        if action == "set_city":
            target = str((params or {}).get("city") or "").strip()
            if not target:
                return ActionResult(ok=False, summary="缺少目标城市名", error="missing city")
            data, summary = await self.fetch_city_weather(target, force=True)
            update_config({"city": target, "enabled": True})
            return ActionResult(
                ok=True,
                summary=f"已将默认关注城市切换为「{target}」。{summary}",
                data=data,
                needs_followup=False,
            )

        return ActionResult(ok=False, summary=f"天气模块不支持动作 {action}", error="unknown action")

    async def test_connection(self, config: dict[str, Any], secrets: dict[str, str]) -> dict[str, Any]:
        city, note = self._effective_city(config)
        t0 = time.perf_counter()
        data, summary = await self.fetch_city_weather(city, force=True)
        detail = f"{summary} · {note}" if note else summary
        return {
            "ok": True,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "detail": detail,
            "data": data,
        }


def create_integration() -> WeatherIntegration:
    return WeatherIntegration()
