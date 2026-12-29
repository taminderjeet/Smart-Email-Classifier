from __future__ import annotations

import importlib
import logging
import os
import secrets
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Ensure backend/ and project root are on sys.path to import ai_model.inference and sibling modules
BACKEND_DIR = Path(__file__).resolve().parent
ROOT_DIR = BACKEND_DIR.parent
for _dir in (BACKEND_DIR, ROOT_DIR):
    if str(_dir) not in sys.path:
        sys.path.insert(0, str(_dir))

_EMAIL_CLASSIFIER_IMPORT_ERROR: Optional[Exception] = None
try:
    from ai_model.inference import EmailClassifier  # type: ignore
except Exception as e:  # pragma: no cover - import-time guard
    EmailClassifier = None  # type: ignore
    _EMAIL_CLASSIFIER_IMPORT_ERROR = e
    logger.exception("Failed to import EmailClassifier from ai_model.inference: %s", e)

# OAuth dependencies
try:
    from google_auth_oauthlib.flow import Flow as GoogleFlow  # type: ignore
except Exception:
    GoogleFlow = None  # type: ignore

import requests  # type: ignore
from dotenv import load_dotenv

from auth_utils import (
    AuthenticatedUser,
    create_auth_exchange_code,
    extract_bearer_token,
    get_current_user,
    invalidate_cached_token,
    normalize_user_email,
    redeem_auth_exchange_code,
)

load_dotenv()

app = FastAPI(title="Email Classification API (Transformers)", version="0.2.0")

# CORS: strip any trailing slash on origins so browser Origin headers match cleanly.
_default_frontend = (os.getenv("FRONTEND_URL") or "http://localhost:3000").strip().rstrip("/")
_extra = os.getenv("ALLOWED_ORIGINS")  # comma-separated
if _extra:
    _default_origins = sorted({o.strip().rstrip("/") for o in _extra.split(",") if o.strip()})
else:
    _default_origins = sorted({_default_frontend, "http://localhost:3000", "http://127.0.0.1:3000"})

app.add_middleware(
    CORSMiddleware,
    allow_origins=_default_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class EmailInput(BaseModel):
    subject: str = Field(..., min_length=1)
    body: str = Field(..., min_length=1)


class EmailBatchInput(BaseModel):
    emails: List[EmailInput]


class AuthExchangeInput(BaseModel):
    code: str


# Kept for backward import compatibility with main.py; OAuth tokens are NOT persisted to disk.
SESSIONS: Dict[str, Dict[str, object]] = {}
OAUTH_STATES: Dict[str, Dict[str, Optional[str]]] = {}


def _get_env(name: str, required: bool = True) -> Optional[str]:
    val = os.getenv(name)
    if required and not val:
        raise RuntimeError(f"Missing required env var: {name}")
    return val


def _build_google_flow() -> Any:
    if GoogleFlow is None:
        raise RuntimeError("google-auth-oauthlib is not installed")
    client_id = _get_env("GOOGLE_CLIENT_ID")
    client_secret = _get_env("GOOGLE_CLIENT_SECRET")
    redirect_uri = _get_env("OAUTH_REDIRECT_URI")
    client_config = {
        "web": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [redirect_uri],
        }
    }
    scopes = [
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "https://www.googleapis.com/auth/gmail.readonly",
    ]
    return GoogleFlow.from_client_config(client_config, scopes=scopes, redirect_uri=redirect_uri)


def _oauth_error_redirect(error_code: str = "oauth_failed") -> RedirectResponse:
    frontend = (_get_env("FRONTEND_URL") or "http://localhost:3000").strip().rstrip("/")
    target = f"{frontend}/dashboard?{urlencode({'auth_error': error_code})}"
    return RedirectResponse(url=target, status_code=302)


# Global classifier instance
classifier = None


def load_classifier():
    """Load the AI model classifier on startup."""
    global classifier
    here = Path(__file__).resolve().parent
    env_model_path = os.getenv("MODEL_PATH")
    if env_model_path:
        model_dir = Path(env_model_path)
        if not model_dir.is_absolute():
            candidate = here / model_dir
            # Support legacy MODEL_PATH values prefixed with "backend/"
            if not candidate.exists() and (here.parent / model_dir).exists():
                model_dir = here.parent / model_dir
            else:
                model_dir = candidate
    else:
        model_dir = here / "ai_model" / "email_classification_model"
    if EmailClassifier is None:
        raise RuntimeError(
            f"Failed to import EmailClassifier from ai_model.inference: {_EMAIL_CLASSIFIER_IMPORT_ERROR}"
        ) from _EMAIL_CLASSIFIER_IMPORT_ERROR
    classifier = EmailClassifier(str(model_dir))


@app.on_event("startup")
async def startup() -> None:
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    os.environ["OMP_NUM_THREADS"] = "1"
    load_classifier()


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/")
async def root() -> dict:
    return {"status": "ok", "docs": "/docs", "openapi": "/openapi.json"}


@app.get("/favicon.ico")
async def favicon() -> Response:
    return Response(status_code=204)


@app.get("/predict")
async def predict_info() -> dict:
    return {"message": "Use POST /predict with JSON {subject, body}"}


@app.post("/predict", response_model=List[str])
async def predict(payload: EmailInput) -> List[str]:
    """Predict email categories using AI model - strict mode, no fallbacks."""
    if classifier is None:
        raise HTTPException(status_code=503, detail="Model not loaded")

    result = classifier.predict(payload.subject, payload.body, top_k=2)
    if not result.get("success"):
        raise HTTPException(status_code=500, detail=f"Model error: {result.get('error')}")

    top2 = result.get("top_2_categories") or result.get("top_categories", [])
    labels = [str(x) for x in (top2 or [])]

    if len(labels) < 2:
        raise HTTPException(status_code=500, detail="Model did not return two categories")

    return labels[:2]


@app.post("/predict-batch", response_model=List[List[str]])
async def predict_batch(payload: EmailBatchInput) -> List[List[str]]:
    """Batch predict email categories using AI model - strict mode, no fallbacks."""
    if classifier is None:
        raise HTTPException(status_code=503, detail="Model not loaded")

    emails_dicts = [{"subject": e.subject, "body": e.body} for e in payload.emails]
    results = classifier.predict_batch(emails_dicts, top_k=2)

    labels_list: List[List[str]] = []
    for i, r in enumerate(results):
        if not r.get("success"):
            raise HTTPException(
                status_code=500,
                detail=f"Model error for email {i}: {r.get('error')}",
            )
        top2 = r.get("top_2_categories") or r.get("top_categories", [])
        labels = [str(x) for x in (top2 or [])]

        if len(labels) < 2:
            raise HTTPException(
                status_code=500,
                detail=f"Model did not return two categories for email {i}",
            )
        labels_list.append(labels[:2])

    return labels_list


# ------------------ OAuth2: Gmail login ------------------
@app.get("/auth/login")
async def auth_login() -> Response:
    try:
        flow = _build_google_flow()
        auth_url, state = flow.authorization_url(
            access_type="offline",
            include_granted_scopes="true",
            prompt="consent",
        )
        session_id = secrets.token_urlsafe(32)
        OAUTH_STATES[state] = {
            "session_id": session_id,
            "code_verifier": getattr(flow, "code_verifier", None),
        }
        return RedirectResponse(url=auth_url, status_code=302)
    except Exception as exc:
        logger.warning("OAuth login initialization failed: %s", exc.__class__.__name__)
        raise HTTPException(status_code=500, detail="Failed to initialize OAuth login")


@app.get("/auth/callback")
async def auth_callback(request: Request) -> Response:
    try:
        if request.query_params.get("error"):
            return _oauth_error_redirect("oauth_failed")

        code = request.query_params.get("code")
        state = request.query_params.get("state")
        if not code or not state:
            return _oauth_error_redirect("oauth_failed")

        saved = OAUTH_STATES.pop(state, None)
        if not saved:
            return _oauth_error_redirect("oauth_failed")

        flow = _build_google_flow()
        if saved.get("code_verifier"):
            flow.code_verifier = saved["code_verifier"]
        flow.fetch_token(code=code)
        creds = flow.credentials

        if not getattr(creds, "token", None):
            return _oauth_error_redirect("oauth_failed")

        userinfo_resp = requests.get(
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {creds.token}"},
            timeout=8,
        )
        if not userinfo_resp.ok:
            return _oauth_error_redirect("oauth_failed")

        userinfo = userinfo_resp.json()
        raw_email = userinfo.get("email") if isinstance(userinfo, dict) else None
        if (
            not isinstance(raw_email, str)
            or "@" not in raw_email.strip()
            or userinfo.get("email_verified") is False
        ):
            return _oauth_error_redirect("oauth_failed")

        user_email = normalize_user_email(raw_email)
        auth_code = create_auth_exchange_code(
            access_token=creds.token,
            user={
                "email": user_email,
                "name": str(userinfo.get("name") or ""),
                "picture": str(userinfo.get("picture") or ""),
            },
        )

        frontend = (_get_env("FRONTEND_URL") or "").strip().rstrip("/")
        redirect_to = f"{frontend}/dashboard?{urlencode({'auth_code': auth_code})}"
        return RedirectResponse(url=redirect_to, status_code=302)
    except Exception as exc:
        logger.warning("OAuth callback failed: %s", exc.__class__.__name__)
        return _oauth_error_redirect("oauth_failed")


@app.post("/auth/exchange")
async def auth_exchange(payload: AuthExchangeInput) -> JSONResponse:
    """Exchange a short-lived one-time auth_code for the OAuth access token and profile."""
    code = (payload.code or "").strip()
    if not code:
        raise HTTPException(status_code=400, detail="Authorization code is required")

    entry = redeem_auth_exchange_code(code)
    return JSONResponse(
        content={
            "access_token": entry["access_token"],
            "token_type": "Bearer",
            "user": entry["user"],
        },
        headers={
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
        },
    )


@app.get("/auth/status")
async def auth_status(current_user: AuthenticatedUser = Depends(get_current_user)) -> dict:
    """Verify the Bearer token and return the authenticated user's profile."""
    return {
        "loggedIn": True,
        "logged_in": True,
        "email": current_user.email,
        "name": current_user.name,
        "picture": current_user.picture,
    }


@app.post("/auth/logout")
async def auth_logout(
    request: Request,
    authorization: Optional[str] = Header(default=None),
) -> Response:
    """Evict the caller's Bearer token from cache and clear any legacy session cookie."""
    if authorization:
        try:
            token = extract_bearer_token(authorization)
            invalidate_cached_token(token)
        except HTTPException:
            pass
    session_id = request.cookies.get("session_id")
    if session_id:
        SESSIONS.pop(session_id, None)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("session_id")
    return resp


def _get_main_module() -> Any:
    return (
        sys.modules.get("main")
        or sys.modules.get("backend.main")
        or importlib.import_module("main")
    )


@app.post("/clear-user-data")
async def clear_user_data(
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    """Clear only the authenticated user's stored emails, processed IDs, and cached token."""
    user_email = current_user.email
    main_module = _get_main_module()

    cleared_emails = 0
    cleared_ids = 0

    with main_module.PROCESSED_ITEMS_LOCK:
        main_module.PROCESSED_ITEMS_BY_USER.pop(user_email, None)

    if getattr(main_module, "EMAILS_STORE", None) is not None:
        cleared_emails = main_module.EMAILS_STORE.clear_user(user_email)
    if getattr(main_module, "STORE", None) is not None:
        cleared_ids = main_module.STORE.clear_user(user_email)

    invalidate_cached_token(current_user.access_token)

    return JSONResponse(
        {
            "status": "success",
            "success": True,
            "message": "User data cleared",
            "email": user_email,
            "cleared_emails": cleared_emails,
            "cleared_ids": cleared_ids,
        }
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
