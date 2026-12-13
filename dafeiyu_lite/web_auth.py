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


LOGIN = "/_login"
COOKIE = "__Host-dafeiyu-session"
SESSION_SECONDS = 12 * 60 * 60
WINDOW_SECONDS = 300

LOGIN_PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0a1520">
<title>登录 · 大肥鱼 Lite 控制台</title>
<style>
  :root { color-scheme: dark; --mint: #a1e9d8; --muted: #a0b7c6; --ease: cubic-bezier(0.23, 1, 0.32, 1); }
  * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
  body { margin: 0; min-height: 100vh; min-height: 100dvh; display: grid; place-items: center;
    padding: max(22px, env(safe-area-inset-top)) 18px max(22px, env(safe-area-inset-bottom));
    color: #edf6f6; background: radial-gradient(ellipse at 18% 22%, #193d48, transparent 48%),
    radial-gradient(ellipse at 93% 100%, #212c49, transparent 50%), #0a1520;
    font: 14px/1.6 "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; }
  main { width: min(880px, 100%); display: grid; grid-template-columns: 1.13fr 1fr; border: 1px solid #39525e;
    border-radius: 24px; overflow: hidden; box-shadow: inset 0 1px #e4fffa17, 0 36px 100px #020a1266; background: #112331dc;
    backdrop-filter: blur(16px); }
  .plate { isolation: isolate; position: relative; min-height: 420px; padding: 35px; overflow: hidden;
    background: linear-gradient(150deg, #153840, #1f4351 55%, #17283c); }
  .plate::before { content: ""; position: absolute; inset: -10%; z-index: -1;
    background: radial-gradient(ellipse at 64% 48%, #92e3ca32, transparent 50%); animation: tide 9s ease-in-out infinite alternate; }
  @keyframes tide { to { transform: translate3d(5%, -4%, 0); } }
  .brand { display: flex; align-items: center; gap: 9px; color: #c1e1df; font-size: 13px; font-weight: 600; }
  .brand svg { width: 30px; height: 30px; }
  .whale-atlas { position: absolute; width: 106%; height: 58%; top: 15%; left: -2%; }
  .sea-lines { position: absolute; inset: 0; width: 100%; height: 100%; color: #77c7d5; opacity: .28; }
  .plate footer { position: absolute; left: 35px; bottom: 30px; }
  .signature { display: flex; align-items: center; gap: 9px; color: #94dacc; font: 600 10px/1.4 Consolas, monospace; letter-spacing: .22em; }
  .signature::before { content: ""; width: 20px; height: 1px; background: currentColor; }
  .plate h2 { margin: 5px 0 0; font: 400 clamp(32px, 4vw, 48px)/1.2 Georgia, serif; letter-spacing: -.03em; color: #e8f5ef; }
  form { display: flex; flex-direction: column; justify-content: center; padding: clamp(24px, 4vw, 46px); min-width: 0; }
  .keyhole { width: 40px; height: 40px; padding: 10px; border-radius: 12px; background: #203d46; border: 1px solid #395864; color: var(--mint); }
  h1 { margin: 12px 0 0; font-size: 28px; font-weight: 650; }
  .sub { color: var(--muted); margin: 3px 0 24px; font-size: 13px; }
  label { font-size: 13px; color: #cddde2; margin-bottom: 7px; }
  input, button { border-radius: 9px; font: inherit; }
  input { width: 100%; padding: 12px; background: #0c1b26; border: 1px solid #3c5261; color: white; font-size: 16px; outline: none; }
  input:focus { border-color: #78c8be; box-shadow: 0 0 0 3px #78c8be20; }
  button { display: flex; align-items: center; justify-content: space-between; width: 100%; margin-top: 16px; padding: 12px 16px;
    color: #102f36; border: 0; background: linear-gradient(110deg, #abefde, #79ced1); cursor: pointer; font-weight: 660;
    touch-action: manipulation; transition: transform 140ms var(--ease), filter 140ms var(--ease); }
  button svg { width: 17px; height: 17px; }button:active { transform: scale(.97); }
  button:focus-visible { outline: 2px solid var(--mint); outline-offset: 4px; }
  .feedback { color: #ffb7b6; background: #532e344d; border: 1px solid #86545a; border-radius: 8px; padding: 8px 12px; margin: 0 0 14px; }
  @media (hover: hover) and (pointer: fine) { button:hover { filter: brightness(1.07); } }
  @media (max-width: 640px) {
    main { max-width: 420px; grid-template-columns: 1fr; border-radius: 18px; }
    .plate { min-height: 155px; padding: 16px 20px; }.whale-atlas { left: 35%; width: 72%; top: 8%; height: 95%; }
    .plate footer { left: 20px; bottom: 16px; }.plate h2 { font-size: 28px; }.signature { font-size: 8px; }
    form { padding: 22px; }.keyhole { display: none; }h1 { margin: 0; }.sub { margin-bottom: 16px; }
  }
  @media (prefers-reduced-motion: reduce) { *, *::before { animation: none !important; transition: none !important; } }
</style>
</head>
<body>
<main>
  <section class="plate" aria-label="大肥鱼 Lite">
    <svg class="sea-lines" viewBox="0 0 1200 240" preserveAspectRatio="none" aria-hidden="true" fill="none"><g stroke="currentColor" stroke-width=".95"><path d="M-10 189 C190 173 296 287 480 193 S743 132 895 168 S1100 223 1210 104"/><path d="M-10 194 C190 178 296 283 480 196 S743 140 895 172 S1100 217 1210 110"/><path d="M-10 199 C190 183 296 279 480 199 S743 148 895 176 S1100 211 1210 116"/><path d="M-10 204 C190 188 296 275 480 202 S743 156 895 180 S1100 205 1210 122"/><path d="M-10 209 C190 193 296 271 480 205 S743 164 895 184 S1100 199 1210 128"/><path d="M-10 214 C190 198 296 267 480 208 S743 172 895 188 S1100 193 1210 134"/><path d="M-10 219 C190 203 296 263 480 211 S743 180 895 192 S1100 187 1210 140"/><path d="M-10 224 C190 208 296 259 480 214 S743 188 895 196 S1100 181 1210 146"/><path d="M-10 229 C190 213 296 255 480 217 S743 196 895 200 S1100 175 1210 152"/><path d="M-10 234 C190 218 296 251 480 220 S743 204 895 204 S1100 169 1210 158"/><path d="M-10 239 C190 223 296 247 480 223 S743 212 895 208 S1100 163 1210 164"/><path d="M-10 244 C190 228 296 243 480 226 S743 220 895 212 S1100 157 1210 170"/><path d="M-10 249 C190 233 296 239 480 229 S743 228 895 216 S1100 151 1210 176"/></g></svg>
    <div class="brand"><svg viewBox="0 0 48 48" fill="none" aria-hidden="true">
          <path d="M5 25c5-9 16-14 25-10 3 1 6 4 9 3 1-4 3-7 7-8 0 5-1 9-5 12 2 3 2 6 1 9-4-1-6-4-7-6-4 7-14 12-22 9-4-1-7-4-8-9Z" fill="#9af1e8"/>
          <path d="M7 27c6 3 13 1 17-3-2 5-7 8-13 8m12-5c2 1 6 4 5 9-3-1-6-3-8-6" fill="#318bb1"/>
          <path d="m15 5 1.4 3.6L20 10l-3.6 1.4L15 15l-1.4-3.6L10 10l3.6-1.4Z" fill="#efce91"/>
          <circle cx="13" cy="24" r="1.35" fill="#123445"/>
        </svg><span>大肥鱼 Lite</span></div>
    <svg class="whale-atlas" viewBox="0 0 530 218" fill="none" aria-hidden="true">
        <defs>
          <linearGradient id="cetacean" x1="0" y1="0" x2=".86" y2="1" gradientUnits="objectBoundingBox"><stop stop-color="#c0fae8"/><stop offset=".27" stop-color="#68ced4"/><stop offset=".57" stop-color="#3979a3"/><stop offset=".8" stop-color="#34537e"/><stop offset="1" stop-color="#777eba"/></linearGradient>
          <linearGradient id="flipper" x2="1" y2=".8"><stop stop-color="#416889"/><stop offset=".55" stop-color="#6ca6bd"/><stop offset="1" stop-color="#b2e3dc"/></linearGradient>
          <pattern id="skin" width="13" height="9" patternUnits="userSpaceOnUse"><circle cx="2" cy="3" r=".65" fill="#e6fff1"/><circle cx="8" cy="6" r=".6" fill="#b3f3ff"/><path d="m11 1 1.6-.5" stroke="#d2fffc" stroke-width=".75"/></pattern>
          <clipPath id="whale-clip"><path d="M56 126 C66 103 105 77 151 71 C194 65 219 78 237 77 C247 78 254 65 262 65 C264 71 260 78 255 81 C287 94 321 88 347 69 C363 57 373 45 381 37 C379 25 365 19 365 6 C378 12 392 12 400 28 C409 13 426 10 444 13 C434 19 431 35 419 41 C409 46 401 44 394 44 C372 79 342 108 309 122 C267 141 235 137 201 151 C169 166 128 174 94 163 C71 156 51 141 56 126Z"/></clipPath>
          <path id="star-sigil" d="m0-6 1.3 4.7L6 0 1.3 1.3 0 6-1.3 1.3-6 0l4.7-1.3Z"/>
        </defs>
        <g stroke="#83ccc7" opacity=".36"><circle cx="290" cy="106" r="87" stroke-dasharray="1 5"/><circle cx="290" cy="106" r="75" stroke-width=".6"/><ellipse cx="282" cy="105" rx="190" ry="77" transform="rotate(-12 282 105)" stroke-width=".7"/><path d="m40 82 53-34 50 9 32-32m209 132 46-22 47 10" stroke-width=".8"/></g>
        <g fill="#abdbdb"><circle cx="40" cy="82" r="2"/><circle cx="93" cy="48" r="2"/><circle cx="143" cy="57" r="1.5"/><circle cx="384" cy="157" r="1.6"/><circle cx="430" cy="135" r="2"/><circle cx="477" cy="145" r="2"/></g>
        <g fill="#e8d5a2"><use href="#star-sigil" x="175" y="25"/><use href="#star-sigil" x="442" y="90"/><use href="#star-sigil" x="69" y="184"/></g>
        <g transform="rotate(3 250 105)">
          <path d="M161 139q29 28 43 40-8 2-23-2-33-8-47-29" fill="#3b718d" stroke="#7ba9b3"/>
          <path d="M56 126 C66 103 105 77 151 71 C194 65 219 78 237 77 C247 78 254 65 262 65 C264 71 260 78 255 81 C287 94 321 88 347 69 C363 57 373 45 381 37 C379 25 365 19 365 6 C378 12 392 12 400 28 C409 13 426 10 444 13 C434 19 431 35 419 41 C409 46 401 44 394 44 C372 79 342 108 309 122 C267 141 235 137 201 151 C169 166 128 174 94 163 C71 156 51 141 56 126Z" fill="url(#cetacean)" stroke="#9ae0db" stroke-width="1.3"/>
          <g clip-path="url(#whale-clip)">
            <path d="M43 123q18 30 67 14c66-27 107-12 161-26q55-7 92-43-53 76-124 77-104 55-166 34Z" fill="#aad7d9" opacity=".72"/>
            <g stroke="#43758c" stroke-width=".85"><path d="M49 130 Q99 169 178 126 T329 94"/>
          <path d="M50.3 131.1 Q102.6 172.1 182.6 126.6 T331 94.25"/>
          <path d="M51.6 132.2 Q106.2 175.2 187.2 127.2 T333 94.5"/>
          <path d="M52.9 133.3 Q109.8 178.3 191.8 127.8 T335 94.75"/>
          <path d="M54.2 134.4 Q113.4 181.4 196.4 128.4 T337 95"/>
          <path d="M55.5 135.5 Q117 184.5 201 129 T339 95.25"/>
          <path d="M56.8 136.6 Q120.6 187.6 205.6 129.6 T341 95.5"/>
          <path d="M58.1 137.7 Q124.2 190.7 210.2 130.2 T343 95.75"/>
          <path d="M59.4 138.8 Q127.8 193.8 214.8 130.8 T345 96"/>
          <path d="M60.7 139.9 Q131.4 196.9 219.4 131.4 T347 96.25"/>
          <path d="M62 141 Q135 200 224 132 T349 96.5"/></g>
            <path d="M55 122q78-66 177-40t159-43" stroke="#c9fff3" opacity=".65" stroke-width="2"/>
            <path d="M56 126 C66 103 105 77 151 71 C194 65 219 78 237 77 C247 78 254 65 262 65 C264 71 260 78 255 81 C287 94 321 88 347 69 C363 57 373 45 381 37 C379 25 365 19 365 6 C378 12 392 12 400 28 C409 13 426 10 444 13 C434 19 431 35 419 41 C409 46 401 44 394 44 C372 79 342 108 309 122 C267 141 235 137 201 151 C169 166 128 174 94 163 C71 156 51 141 56 126Z" fill="url(#skin)" opacity=".72"/>
          </g>
          <path d="M156 122c28 1 44 32 67 42 19 8 34 14 48 13-14 11-39 13-63 4-23-8-42-24-52-37" fill="url(#flipper)" stroke="#99cdcf" stroke-width="1.2"/>
          <path d="M162 130q46 53 86 52m-79-47q41 39 66 43M59 130q19 15 55-1" stroke="#34647f" stroke-linecap="round"/>
          <path d="M93 121q6-6 15-3" stroke="#9de2dd"/><ellipse cx="101" cy="122" rx="3" ry="2.7" fill="#112c42"/><circle cx="101.8" cy="121.3" r=".8" fill="white"/>
          <g stroke="#c7ffef" stroke-width=".7" opacity=".83"><path d="m138 100 23-11 27 8 28-8"/><g fill="#e1faf1"><circle cx="138" cy="100" r="1.6"/><circle cx="161" cy="89" r="2"/><circle cx="188" cy="97" r="1.6"/><circle cx="216" cy="89" r="1.8"/></g></g>
        </g>
      </svg>
    <footer><div class="signature">大肥鱼的深海工坊</div><h2 lang="en">Abyssal Atelier</h2></footer>
  </section>
  <form method="post" action="/_login">
    <svg class="keyhole" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true"><rect x="4" y="10" width="16" height="12" rx="3"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 5v3"/></svg>
    <h1>登录控制台</h1>
    <p class="sub">使用访问密码进入大肥鱼的工作台。</p>
    __FEEDBACK__
    <label for="password">访问密码</label>
    <input id="password" name="password" type="password" autocomplete="current-password" maxlength="256" placeholder="输入控制台密码" required autofocus>
    <button type="submit">进入控制台<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M4 12h15m-6-6 6 6-6 6"/></svg></button>
  </form>
</main>
</body>
</html>"""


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
    def login_page(feedback: str = "", *, status: int = 200) -> web.Response:
        message = f'<p class="feedback" role="alert">{feedback}</p>' if feedback else ""
        result = web.Response(
            text=LOGIN_PAGE.replace("__FEEDBACK__", message),
            content_type="text/html", charset="utf-8", status=status,
        )
        if status == 429:
            result.headers["Retry-After"] = str(WINDOW_SECONDS)
        return result

    async def login(self, request: web.Request) -> web.StreamResponse:
        if self.valid_session(request.cookies.get(COOKIE, "")):
            return web.HTTPSeeOther("/")
        if request.method == "GET":
            return self.login_page()
        if request.method != "POST":
            raise web.HTTPMethodNotAllowed(request.method, ("GET", "POST"))
        if request.content_type != "application/x-www-form-urlencoded":
            raise web.HTTPUnsupportedMediaType()
        if request.content_length is None or request.content_length > 2048:
            raise web.HTTPRequestEntityTooLarge(max_size=2048, actual_size=request.content_length or 0)
        password = (await request.post()).get("password", "")
        if not isinstance(password, str) or not 0 < len(password) <= 256:
            return self.login_page("请输入访问密码。", status=400)
        try:
            address = str(ipaddress.ip_address(request.headers.get("X-Dafeiyu-Client-IP", "")))
        except ValueError:
            raise web.HTTPForbidden() from None
        async with self.verify_lock:
            now = time.monotonic()
            while self.attempts and self.attempts[0][0] <= now - WINDOW_SECONDS:
                self.attempts.popleft()
            if len(self.attempts) >= 30 or sum(ip == address for _, ip in self.attempts) >= 5:
                return self.login_page("尝试次数过多，请五分钟后再试。", status=429)
            salt, expected, session_key = self.credential
            actual = await asyncio.to_thread(password_digest, password, salt)
            if not hmac.compare_digest(actual, expected):
                self.attempts.append((now, address))
                return self.login_page("密码错误。", status=401)
            self.attempts = deque(item for item in self.attempts if item[1] != address)

        expiry = str(int(time.time()) + SESSION_SECONDS)
        signature = hmac.digest(session_key, expiry.encode(), "sha256").hex()
        result = web.HTTPSeeOther("/")
        result.set_cookie(
            COOKIE, f"{expiry}.{signature}", max_age=SESSION_SECONDS,
            secure=True, httponly=True, samesite="Strict", path="/",
        )
        return result

    def middleware(self):
        @web.middleware
        async def authenticate(request, handler):
            if request.headers.get("X-Dafeiyu-Public") != "1":
                return await handler(request)
            if not self.credential:
                raise web.HTTPServiceUnavailable(text="控制台认证尚未配置。")
            if request.path == LOGIN:
                return await self.login(request)
            if not self.valid_session(request.cookies.get(COOKIE, "")):
                if request.path == "/" and request.method == "GET":
                    raise web.HTTPSeeOther(LOGIN)
                raise web.HTTPUnauthorized(text="请登录控制台。")
            return await handler(request)
        return authenticate
