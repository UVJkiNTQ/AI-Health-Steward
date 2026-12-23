"""Bearer authentication and per-member rate limiting."""
from __future__ import annotations

import hashlib
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import Callable

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import get_settings, settings

_bearer_scheme = HTTPBearer(auto_error=False)


# Cache of valid pairing token hashes (populated lazily from DB)
# token_hash → {device_id, role, member_id}
_pairing_cache: dict[str, dict] = {}
_pairing_cache_time: float = 0
_PAIRING_CACHE_TTL = 30  # refresh every 30 seconds


async def _refresh_pairing_cache() -> None:
    """Refresh the in-memory pairing token cache from the database."""
    global _pairing_cache, _pairing_cache_time
    now = time.time()
    if now - _pairing_cache_time < _PAIRING_CACHE_TTL:
        return
    try:
        from app.core.database import async_session_factory
        from app.models.paired_device import PairedDevice
        from sqlalchemy import select

        now_dt = datetime.now(timezone.utc)
        async with async_session_factory() as db:
            result = await db.execute(
                select(
                    PairedDevice.token_hash,
                    PairedDevice.id,
                    PairedDevice.role,
                    PairedDevice.member_id,
                    PairedDevice.token_issued_at,
                    PairedDevice.token_ttl, PairedDevice.previous_hash, PairedDevice.previous_until,
                ).where(PairedDevice.is_revoked.is_(False))
            )
            fresh: dict[str, dict] = {}
            for token_hash, dev_id, role, member_id, issued_at, ttl, previous, until in result:
                if issued_at is not None and ttl is not None:
                    issued_utc = (
                        issued_at.replace(tzinfo=timezone.utc)
                        if issued_at.tzinfo is None
                        else issued_at
                    )
                    if (now_dt - issued_utc).total_seconds() >= ttl:
                        continue
                info = {"device_id": dev_id, "role": role, "member_id": member_id}
                expires = issued_utc.timestamp() + ttl if issued_at and ttl is not None else 0
                fresh[token_hash] = dict(info, expires=expires)
                if previous and until:
                    fresh[previous] = dict(info, expires=min(expires, until.timestamp()))
            _pairing_cache = fresh
            _pairing_cache_time = now
    except Exception:
        # Clear stale entries rather than honoring revoked/expired cached tokens on DB failure.
        _pairing_cache = {}
        _pairing_cache_time = 0


async def require_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> dict | None:
    token = get_settings().AUTH_TOKEN.strip()
    if token and credentials and secrets.compare_digest(credentials.credentials.encode(), token.encode()):
        return None

    # Check pairing token
    if credentials:
        token_hash = hashlib.sha256(credentials.credentials.encode()).hexdigest()
        await _refresh_pairing_cache()
        device_info = _pairing_cache.get(token_hash)
        if device_info is not None and device_info.get("expires", float("inf")) > time.time():
            if request.method not in ("GET", "HEAD", "OPTIONS"):
                check_write_permission(device_info)
            if device_info.get("member_id") is not None or device_info["role"] not in ("admin", "viewer"):
                raise HTTPException(403, "该设备没有全家庭访问权限")
            return device_info

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="未授权：缺少或无效的访问令牌",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def require_admin(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> None:
    """Administrator privileges always require the configured global token."""
    token = get_settings().AUTH_TOKEN.strip()
    if not token or not credentials or not secrets.compare_digest(credentials.credentials.encode(), token.encode()):
        raise HTTPException(403, "需要管理员访问令牌")


def _invalidate_pairing_cache() -> None:
    """Clear the pairing token cache immediately (call after revoke/renew)."""
    global _pairing_cache, _pairing_cache_time
    _pairing_cache = {}
    _pairing_cache_time = 0


def check_write_permission(device_info: dict | None) -> None:
    """Check if the authenticated device has write permission.

    Call this in write routes to enforce role-based access:
    - None (localhost / global token) → full access
    - admin → full access
    - viewer → read-only, raise 403
    - limited → only their member_id, raise 403 for others
    """
    if device_info is None:
        return  # localhost or global admin

    role = device_info.get("role", "admin")
    if role == "admin":
        return

    if role == "viewer":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="只读设备无写入权限",
        )

    if role == "limited":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="受限设备仅可访问指定成员数据",
        )


# ---------------------------------------------------------------------------
# Rate limiting (in-memory sliding window, keyed by member id)
# ---------------------------------------------------------------------------

class _SlidingWindowLimiter:
    """Minimal per-key sliding-window rate limiter using deque timestamps."""

    def __init__(self, max_requests: int, window_seconds: int = 60) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = __import__("asyncio").Lock()

    async def acquire(self, key: str) -> bool:
        now = time.monotonic()
        async with self._lock:
            q = self._hits[key]
            # Drop timestamps outside the window
            while q and now - q[0] > self.window_seconds:
                q.popleft()
            if len(q) >= self.max_requests:
                return False
            q.append(now)
            return True

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)


_chat_limiter = _SlidingWindowLimiter(
    max_requests=settings.CHAT_RATE_LIMIT_PER_MIN,
    window_seconds=60,
)

# Named limiters, created once. ``rate_limited()`` used to build a fresh
# _SlidingWindowLimiter on every call, so /chat and /chat/stream each got an
# independent counter — a client could use 2x the intended budget by alternating
# endpoints. Sharing a named limiter makes the documented "per-member limit"
# actually hold across the chat surface.
_LIMITERS: dict[str, _SlidingWindowLimiter] = {"chat": _chat_limiter}


def _get_limiter(name: str, max_requests: int, window_seconds: int) -> _SlidingWindowLimiter:
    limiter = _LIMITERS.get(name)
    if limiter is None:
        limiter = _SlidingWindowLimiter(
            max_requests=max_requests, window_seconds=window_seconds
        )
        _LIMITERS[name] = limiter
    return limiter


def rate_limited(
    name: str = "chat",
    max_requests: int | None = None,
    window_seconds: int = 60,
) -> Callable:
    """Return a FastAPI dependency that rate-limits a route.

    Key is derived from the request path's member_id (if present) else the
    client host. Routes that should share a budget must pass the same ``name``.
    When max_requests is None, uses the global chat limit.
    """
    if max_requests is None:
        max_requests = settings.CHAT_RATE_LIMIT_PER_MIN
    limiter = _get_limiter(name, max_requests, window_seconds)

    async def dependency(request: Request) -> None:
        # Prefer explicit FastAPI path param when present; fall back to path scan.
        raw_mid = request.path_params.get("member_id")
        if raw_mid is not None and str(raw_mid).isdigit():
            member_id: int | None = int(raw_mid)
        else:
            member_id = _extract_member_id(request.url.path)
        client_host = request.client.host if request.client else "unknown"
        key = f"member:{member_id}" if member_id is not None else f"host:{client_host}"
        ok = await limiter.acquire(key)
        if not ok:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"请求过于频繁，请稍后再试（{max_requests} 次/分钟）",
            )

    return dependency


def _extract_member_id(path: str) -> int | None:
    """Parse member id from `/members/{id}/...` path segments."""
    parts = [p for p in path.split("/") if p.isdigit()]
    return int(parts[0]) if parts else None

async def require_write_auth(
    device_info: dict | None = Depends(require_auth),
) -> dict | None:
    """Dependency for write endpoints: require_auth + check_write_permission."""
    check_write_permission(device_info)
    return device_info
