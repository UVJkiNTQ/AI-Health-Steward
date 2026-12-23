"""FastAPI application entry point."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api.v1.router import api_router, pairing_router, admin_router
from app.core.config import get_settings, settings
from app.core.database import async_session_factory
from app.services.feishu import feishu_bot
from app.services.summary_scheduler import scheduler_loop
from app.services.patrol_engine import patrol_loop


@asynccontextmanager
async def lifespan(app: FastAPI):
    jobs = []
    config = get_settings()
    if not config.OFFLINE_MODE:
        jobs.append(asyncio.create_task(feishu_bot.start_all()))
    if config.AUTO_AI_ENABLED:
        jobs.extend(asyncio.create_task(loop(async_session_factory))
                    for loop in (scheduler_loop, patrol_loop))
    try:
        yield
    finally:
        for job in jobs:
            job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        await feishu_bot.stop_all()


app = FastAPI(
    title="AI Health Steward API",
    version="0.1.0",
    debug=settings.APP_DEBUG,
    lifespan=lifespan,
    openapi_url="/openapi.json" if settings.APP_DEBUG else None,
)

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response as StarletteResponse


_CAPACITOR_ORIGINS = {"capacitor://localhost", "https://localhost"}


class CORSSecurityMiddleware(BaseHTTPMiddleware):
    """Allowlist-based CORS middleware honoring settings.CORS_ORIGINS.

    Permits configured origins plus Capacitor WebView origins, and never
    reflects arbitrary untrusted origins.
    """

    @staticmethod
    def _is_allowed_origin(origin: str) -> bool:
        if not origin:
            return False
        if origin in _CAPACITOR_ORIGINS:
            return True
        return origin in get_settings().cors_origins_list

    async def dispatch(self, request, call_next):
        origin = request.headers.get("origin", "")
        allowed = self._is_allowed_origin(origin)

        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            if (origin and not allowed and request.headers.get("sec-fetch-site") != "same-origin") or (
                not origin and request.headers.get("sec-fetch-site") == "cross-site"
            ):
                return StarletteResponse(status_code=403)
            media = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if media not in {"application/json", "multipart/form-data"} and (
                request.headers.get("content-length", "0") != "0" or "transfer-encoding" in request.headers
            ):
                return StarletteResponse(status_code=415)

            if media == "multipart/form-data":
                from app.core.security import require_auth, _bearer_scheme
                from fastapi import HTTPException
                try:
                    await require_auth(request, await _bearer_scheme(request))
                except HTTPException as exc:
                    return StarletteResponse(status_code=exc.status_code)
                if not request.headers.get("content-length", "").isdigit():
                    return StarletteResponse(status_code=411)
                if int(request.headers["content-length"]) > 80 * 1024 * 1024:
                    return StarletteResponse(status_code=413)

        # Handle preflight OPTIONS
        if request.method == "OPTIONS" and origin:
            if not allowed:
                return StarletteResponse(status_code=403)
            return StarletteResponse(
                status_code=204,
                headers={
                    "Access-Control-Allow-Origin": origin,
                    "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
                    "Access-Control-Allow-Headers": "Content-Type, Authorization",
                    "Access-Control-Max-Age": "600",
                    "Vary": "Origin",
                },
            )

        # Process normal request
        response = await call_next(request)

        # Add CORS headers only for allowlisted origins
        if allowed:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"

        return response


app.add_middleware(CORSSecurityMiddleware)

app.include_router(api_router)
app.include_router(admin_router)
app.include_router(pairing_router)


@app.get("/health", tags=["health"])
async def health_check() -> dict[str, str]:
    return {"status": "ok"}


from sqlalchemy.orm.exc import StaleDataError
from fastapi.responses import JSONResponse


@app.exception_handler(StaleDataError)
async def stale_write(request, exc):
    return JSONResponse(status_code=409, content={"detail": "记录已更新，请刷新后再试"})
