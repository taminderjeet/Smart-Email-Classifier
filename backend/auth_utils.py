"""Centralized Google OAuth token verification, short-lived auth code exchange,
and email normalization utilities.

All tokens and exchange codes are kept strictly in memory with bounded size and
TTLs and are never written to logs or disk.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

import requests
from fastapi import Header, HTTPException

logger = logging.getLogger(__name__)

GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_USERINFO_TIMEOUT_SECONDS = 8

_TOKEN_CACHE_TTL_SECONDS = 300
_TOKEN_CACHE_MAX_SIZE = 256
_TOKEN_CACHE: Dict[str, Dict[str, Any]] = {}
_TOKEN_CACHE_LOCK = threading.Lock()

_AUTH_EXCHANGE_TTL_SECONDS = 120
_AUTH_EXCHANGE_MAX_CODES = 256
_AUTH_EXCHANGE_CODES: Dict[str, Dict[str, Any]] = {}
_AUTH_EXCHANGE_LOCK = threading.Lock()


@dataclass(frozen=True)
class AuthenticatedUser:
    """Verified Google user profile extracted from a Bearer access token."""

    email: str
    name: str
    picture: str
    access_token: str = field(repr=False)


def normalize_user_email(email: str) -> str:
    """Return canonical lowercase email address or raise ValueError."""
    normalized = (email or "").strip().lower()
    if not normalized or "@" not in normalized:
        raise ValueError("Invalid user email")
    return normalized


def _token_cache_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _prune_token_cache_locked(now: float) -> None:
    expired = [k for k, v in _TOKEN_CACHE.items() if v.get("expires_at", 0) <= now]
    for k in expired:
        _TOKEN_CACHE.pop(k, None)
    while len(_TOKEN_CACHE) >= _TOKEN_CACHE_MAX_SIZE:
        oldest_key = next(iter(_TOKEN_CACHE), None)
        if oldest_key is None:
            break
        _TOKEN_CACHE.pop(oldest_key, None)


def cache_verified_user(
    token: str,
    *,
    email: str,
    name: str = "",
    picture: str = "",
    ttl_seconds: int = _TOKEN_CACHE_TTL_SECONDS,
) -> AuthenticatedUser:
    """Store a verified user profile in the bounded token cache."""
    normalized_email = normalize_user_email(email)
    key = _token_cache_key(token)
    now = time.time()
    with _TOKEN_CACHE_LOCK:
        _prune_token_cache_locked(now)
        _TOKEN_CACHE[key] = {
            "email": normalized_email,
            "name": str(name or ""),
            "picture": str(picture or ""),
            "expires_at": now + max(1, int(ttl_seconds)),
        }
    return AuthenticatedUser(
        email=normalized_email,
        name=str(name or ""),
        picture=str(picture or ""),
        access_token=token,
    )


def invalidate_cached_token(token: Optional[str]) -> None:
    """Immediately evict a token from the in-memory verification cache."""
    if not token:
        return
    key = _token_cache_key(token)
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE.pop(key, None)


def clear_token_cache() -> None:
    """Clear all entries in the in-memory verification cache (primarily for tests)."""
    with _TOKEN_CACHE_LOCK:
        _TOKEN_CACHE.clear()


def extract_bearer_token(authorization: Optional[str]) -> str:
    """Extract and validate the Bearer token from an Authorization header."""
    if not authorization or not isinstance(authorization, str):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    token = parts[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    return token


def verify_google_access_token(token: str) -> AuthenticatedUser:
    """Verify a Google OAuth2 access token via cache or Google's UserInfo endpoint."""
    key = _token_cache_key(token)
    now = time.time()
    with _TOKEN_CACHE_LOCK:
        cached = _TOKEN_CACHE.get(key)
        if cached is not None:
            if cached.get("expires_at", 0) > now:
                return AuthenticatedUser(
                    email=cached["email"],
                    name=cached.get("name", ""),
                    picture=cached.get("picture", ""),
                    access_token=token,
                )
            _TOKEN_CACHE.pop(key, None)

    try:
        resp = requests.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {token}"},
            timeout=GOOGLE_USERINFO_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        logger.warning("Google UserInfo verification error: %s", exc.__class__.__name__)
        raise HTTPException(status_code=503, detail="Authentication service temporarily unavailable")

    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid or expired Google access token")

    try:
        payload = resp.json()
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid or expired Google access token")

    if not isinstance(payload, dict):
        raise HTTPException(status_code=401, detail="Invalid or expired Google access token")

    raw_email = payload.get("email")
    if not isinstance(raw_email, str) or "@" not in raw_email.strip():
        raise HTTPException(status_code=401, detail="Invalid or expired Google access token")

    if payload.get("email_verified") is False:
        raise HTTPException(status_code=401, detail="Invalid or expired Google access token")

    try:
        normalized_email = normalize_user_email(raw_email)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid or expired Google access token")

    return cache_verified_user(
        token,
        email=normalized_email,
        name=str(payload.get("name") or ""),
        picture=str(payload.get("picture") or ""),
    )


def get_current_user(
    authorization: Optional[str] = Header(default=None),
) -> AuthenticatedUser:
    """FastAPI dependency enforcing verified Google Bearer token authentication."""
    token = extract_bearer_token(authorization)
    return verify_google_access_token(token)


def _prune_exchange_codes_locked(now: float) -> None:
    expired = [k for k, v in _AUTH_EXCHANGE_CODES.items() if v.get("expires_at", 0) <= now]
    for k in expired:
        _AUTH_EXCHANGE_CODES.pop(k, None)
    while len(_AUTH_EXCHANGE_CODES) >= _AUTH_EXCHANGE_MAX_CODES:
        oldest_key = next(iter(_AUTH_EXCHANGE_CODES), None)
        if oldest_key is None:
            break
        _AUTH_EXCHANGE_CODES.pop(oldest_key, None)


def create_auth_exchange_code(
    access_token: str,
    user: Dict[str, Any],
    *,
    ttl_seconds: int = _AUTH_EXCHANGE_TTL_SECONDS,
) -> str:
    """Create a short-lived, single-use authorization exchange code."""
    normalized_email = normalize_user_email(str(user.get("email") or ""))
    auth_code = secrets.token_urlsafe(32)
    now = time.time()
    with _AUTH_EXCHANGE_LOCK:
        _prune_exchange_codes_locked(now)
        _AUTH_EXCHANGE_CODES[auth_code] = {
            "access_token": access_token,
            "user": {
                "email": normalized_email,
                "name": str(user.get("name") or ""),
                "picture": str(user.get("picture") or ""),
            },
            "expires_at": now + max(1, int(ttl_seconds)),
        }
    return auth_code


def redeem_auth_exchange_code(code: str) -> Dict[str, Any]:
    """Atomically pop and validate a one-time auth exchange code and warm token cache."""
    now = time.time()
    with _AUTH_EXCHANGE_LOCK:
        entry = _AUTH_EXCHANGE_CODES.pop(code, None)
        expired = [k for k, v in _AUTH_EXCHANGE_CODES.items() if v.get("expires_at", 0) <= now]
        for k in expired:
            _AUTH_EXCHANGE_CODES.pop(k, None)

    if entry is None or now > entry.get("expires_at", 0):
        raise HTTPException(status_code=401, detail="Invalid or expired authorization code")

    user = entry["user"]
    cache_verified_user(
        entry["access_token"],
        email=user["email"],
        name=user.get("name", ""),
        picture=user.get("picture", ""),
    )
    return entry


def clear_auth_exchange_codes() -> None:
    """Clear all pending auth exchange codes (primarily for tests)."""
    with _AUTH_EXCHANGE_LOCK:
        _AUTH_EXCHANGE_CODES.clear()
