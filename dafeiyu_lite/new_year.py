"""Instance-wide, one-time 2027 New Year invitation, independent of browser storage."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiohttp import web

SHANGHAI_TZ = ZoneInfo("Asia/Shanghai")
SEEN_FILENAME = "new-year-2027.seen"
SOUNDTRACK_FILENAME = "new_year_2027.mp3"


def eligible(now: datetime | None = None) -> bool:
    """Return True iff the current (or supplied) instant falls in calendar year 2027 in Asia/Shanghai."""
    if now is None:
        dt = datetime.now(SHANGHAI_TZ)
    elif now.tzinfo is None:
        dt = now.replace(tzinfo=SHANGHAI_TZ)
    else:
        dt = now.astimezone(SHANGHAI_TZ)
    return dt.year == 2027


def pending(runtime: Path | None, now: datetime | None = None) -> bool:
    """Return True iff 2027 is active in Asia/Shanghai and this instance has not yet claimed the invitation."""
    if runtime is None:
        return False
    return eligible(now) and not (runtime / SEEN_FILENAME).exists()


def claim(runtime: Path | None, now: datetime | None = None) -> bool:
    """Atomically claim the instance-wide 2027 New Year invitation once across concurrent clients."""
    if runtime is None or not eligible(now):
        return False
    runtime.mkdir(parents=True, exist_ok=True)
    try:
        (runtime / SEEN_FILENAME).touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        return False
    return True


def register(app: web.Application, runtime: Path | None, assets: Path) -> None:
    """Register the New Year claim and soundtrack endpoints on the WebUI aiohttp app."""

    async def take(request: web.Request) -> web.Response:
        if request.headers.get("X-New-Year") != "2027":
            raise web.HTTPBadRequest(text="invalid header")
        return web.json_response(
            {"claimed": claim(runtime)},
            headers={"Cache-Control": "no-store"},
        )

    async def soundtrack(_request: web.Request) -> web.StreamResponse:
        audio = assets / SOUNDTRACK_FILENAME
        if not audio.is_file():
            raise web.HTTPNotFound(text="new year soundtrack not found")
        return web.FileResponse(
            audio,
            headers={"Cache-Control": "private, max-age=86400"},
        )

    app.router.add_post("/api/new-year/claim", take)
    app.router.add_get("/api/new-year/music", soundtrack)
