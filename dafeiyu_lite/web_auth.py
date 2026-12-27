"""Password and session handling for the HTTPS console."""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import time
from collections import deque
from pathlib import Path

from aiohttp import web

from . import legacy_login as _legacy


LOGIN = "/_login"
LOGIN_ASSETS_PREFIX = "/_login/assets/"
ASSETS_DIR = Path(__file__).resolve().parent / "web_assets"
LOGIN_ASSET_FILES: dict[str, tuple[str, str, str]] = {
    "mascot_front.png": ("mascot_front.png", "image/png", "public, max-age=86400"),
    "mascot_back.png": ("mascot_back.png", "image/png", "public, max-age=86400"),
    "mascot_side.png": ("mascot_side.png", "image/png", "public, max-age=86400"),
    "sprite_run.webp": ("sprite_run.webp", "image/webp", "public, max-age=86400"),
    "sprite_idle.webp": ("sprite_idle.webp", "image/webp", "public, max-age=86400"),
    "sprite_float.webp": ("sprite_float.webp", "image/webp", "public, max-age=86400"),
    "changelog.json": ("changelog.json", "application/json; charset=utf-8", "no-cache"),
}
LOGIN_ROUTES: dict[str, str] = {
    "water": "/",
    "milk": "/",  # 牛奶路线：目的地待定，确定后只需修改这一行
}
DEFAULT_LOGIN_ROUTE = "water"
COOKIE = "__Host-dafeiyu-session"
SESSION_SECONDS = 12 * 60 * 60
WINDOW_SECONDS = 300


def password_digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=64 * 1024**2)


class ConsoleAuth:
    def __init__(self) -> None:
        credential_dir = os.environ.get("CREDENTIALS_DIRECTORY")
        self.credential = None
        if credential_dir:
            path = Path(credential_dir) / "dafeiyu-web-auth"
            if path.is_file():
                data = json.loads(path.read_text(encoding="utf-8"))
                self.credential = tuple(bytes.fromhex(data[key]) for key in ("salt", "digest", "session_key"))
        self.attempts: deque[tuple[float, str]] = deque()
        self.verify_lock = asyncio.Lock()

    def valid_session(self, token: str) -> bool:
        if not self.credential or len(token) > 100:
            return False
        expiry, _, signature = token.partition(".")
        if not expiry.isascii() or not expiry.isdigit() or int(expiry) <= time.time():
            return False
        expected = hmac.digest(self.credential[2], expiry.encode(), "sha256").hex()
        return hmac.compare_digest(signature.encode(), expected.encode())

    @staticmethod
    def _wants_json(request: web.Request) -> bool:
        return "application/json" in request.headers.get("Accept", "").lower()

    @staticmethod
    def _issue_session_cookie(response: web.StreamResponse, session_key: bytes) -> None:
        expiry = str(int(time.time()) + SESSION_SECONDS)
        signature = hmac.digest(session_key, expiry.encode(), "sha256").hex()
        response.set_cookie(
            COOKIE, f"{expiry}.{signature}", max_age=SESSION_SECONDS,
            secure=True, httponly=True, samesite="Strict", path="/",
        )

    @staticmethod
    def login_page(feedback: str = "", *, status: int = 200, scene_override: str = "") -> web.Response:
        return _legacy.ConsoleAuth.login_page(feedback, status=status, scene_override=scene_override)

    def _login_error(self, request: web.Request, message: str, *, status: int) -> web.Response:
        if self._wants_json(request):
            headers = {"Retry-After": str(WINDOW_SECONDS)} if status == 429 else None
            return web.json_response({"ok": False, "error": message}, status=status, headers=headers)
        return self.login_page(message, status=status)

    @staticmethod
    def _etag_matches(if_none_match: str, etag: str) -> bool:
        if not if_none_match:
            return False
        weak_target = etag.removeprefix("W/").strip()
        for raw_token in if_none_match.split(","):
            token = raw_token.strip()
            if not token:
                continue
            if token == "*" or token == etag or token.removeprefix("W/").strip() == weak_target:
                return True
        return False

    async def login_asset(self, request: web.Request) -> web.StreamResponse:
        if request.method not in {"GET", "HEAD"}:
            raise web.HTTPMethodNotAllowed(request.method, ("GET", "HEAD"))
        raw_path = request.raw_path.split("?", 1)[0]
        if (
            not request.path.startswith(LOGIN_ASSETS_PREFIX)
            or not raw_path.startswith(LOGIN_ASSETS_PREFIX)
            or request.path != raw_path
        ):
            raise web.HTTPNotFound()
        asset_name = request.path.removeprefix(LOGIN_ASSETS_PREFIX)
        spec = LOGIN_ASSET_FILES.get(asset_name)
        if spec is None:
            raise web.HTTPNotFound()
        file_name, content_type, cache_control = spec
        assets_root = ASSETS_DIR.resolve()
        asset_path = (assets_root / file_name).resolve()
        if asset_path.parent != assets_root or not asset_path.is_file():
            raise web.HTTPNotFound()
        st = asset_path.stat()
        etag = f'W/"{st.st_size:x}-{st.st_mtime_ns:x}"'
        if self._etag_matches(request.headers.get("If-None-Match", ""), etag):
            return web.Response(
                status=304,
                headers={
                    "Cache-Control": cache_control,
                    "ETag": etag,
                },
            )
        data = asset_path.read_bytes()
        return web.Response(
            body=data,
            headers={
                "Content-Type": content_type,
                "Cache-Control": cache_control,
                "ETag": etag,
            },
        )

    async def login(self, request: web.Request) -> web.StreamResponse:
        if self.valid_session(request.cookies.get(COOKIE, "")):
            if self._wants_json(request):
                return web.json_response({"ok": True, "redirect": "/"})
            raise web.HTTPSeeOther("/")
        if request.method == "GET":
            scene = request.query.get("scene", "").strip().lower()
            return self.login_page(scene_override=scene)
        if request.method != "POST":
            raise web.HTTPMethodNotAllowed(request.method, ("GET", "POST"))
        if request.content_type != "application/x-www-form-urlencoded":
            raise web.HTTPUnsupportedMediaType()
        if request.content_length is None or request.content_length > 2048:
            raise web.HTTPRequestEntityTooLarge(max_size=2048, actual_size=request.content_length or 0)
        form = await request.post()
        password = form.get("password", "")
        if not isinstance(password, str) or not 0 < len(password) <= 256:
            return self._login_error(request, "请输入访问密码。", status=400)
        try:
            address = str(ipaddress.ip_address(request.headers.get("X-Dafeiyu-Client-IP", "")))
        except ValueError:
            raise web.HTTPForbidden() from None
        async with self.verify_lock:
            now = time.monotonic()
            while self.attempts and self.attempts[0][0] <= now - WINDOW_SECONDS:
                self.attempts.popleft()
            if len(self.attempts) >= 30 or sum(ip == address for _, ip in self.attempts) >= 5:
                return self._login_error(request, "尝试次数过多，请五分钟后再试。", status=429)
            salt, expected, session_key = self.credential
            actual = await asyncio.to_thread(password_digest, password, salt)
            if not hmac.compare_digest(actual, expected):
                self.attempts.append((now, address))
                return self._login_error(request, "密码错误。", status=401)
            self.attempts = deque(item for item in self.attempts if item[1] != address)

        raw_route = form.get("route", DEFAULT_LOGIN_ROUTE)
        route = raw_route if isinstance(raw_route, str) and raw_route in LOGIN_ROUTES else DEFAULT_LOGIN_ROUTE
        target_redirect = LOGIN_ROUTES[route]

        if self._wants_json(request):
            result: web.StreamResponse = web.json_response(
                {"ok": True, "redirect": target_redirect, "route": route}
            )
            self._issue_session_cookie(result, session_key)
            return result
        redirect = web.HTTPSeeOther(target_redirect)
        self._issue_session_cookie(redirect, session_key)
        raise redirect

    def middleware(self):
        @web.middleware
        async def authenticate(request, handler):
            if request.headers.get("X-Dafeiyu-Public") != "1":
                return await handler(request)
            if not self.credential:
                raise web.HTTPServiceUnavailable(text="控制台认证尚未配置。")
            if request.path.startswith(_legacy.COVER_PREFIX):
                return _legacy.ConsoleAuth.serve_cover(request)
            if request.path == LOGIN:
                return await self.login(request)
            if request.path.startswith(LOGIN_ASSETS_PREFIX) or request.raw_path.startswith(LOGIN_ASSETS_PREFIX):
                return await self.login_asset(request)
            if not self.valid_session(request.cookies.get(COOKIE, "")):
                if request.path == "/" and request.method == "GET":
                    raise web.HTTPSeeOther(LOGIN)
                raise web.HTTPUnauthorized(text="请登录控制台。")
            return await handler(request)
        return authenticate
