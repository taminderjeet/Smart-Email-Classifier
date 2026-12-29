from __future__ import annotations

import logging
import os
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List

from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse

# Import the core app and auth dependency from simple_main
from auth_utils import AuthenticatedUser, get_current_user  # type: ignore
from simple_main import app  # type: ignore
import simple_main  # Import module to access classifier dynamically

# Gmail helpers and user-scoped stores
from gmail_helpers import fetch_and_parse_new_emails  # type: ignore
from processed_store import ProcessedStore  # type: ignore
from processed_emails_store import ProcessedEmailsStore  # type: ignore
from gmail_client import get_message_plain, list_message_ids  # type: ignore


# -------------- Logging configuration --------------
root_logger = logging.getLogger()
if not root_logger.handlers:
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
    root_logger.addHandler(h)
root_logger.setLevel(logging.INFO)
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# Per-user in-memory cache of processed items (strictly partitioned by normalized user_email)
PROCESSED_ITEMS_BY_USER: Dict[str, List[Dict[str, Any]]] = {}
PROCESSED_ITEMS_LOCK = threading.Lock()

# User-scoped JSON stores for processed message IDs and classified email objects
DATA_DIR = Path(__file__).resolve().parent
STORE_PATH_ENV = os.getenv("PROCESSED_STORE_PATH")
STORE_PATH = Path(STORE_PATH_ENV) if STORE_PATH_ENV else (DATA_DIR / "processed_ids.json")
STORE = ProcessedStore(STORE_PATH)

EMAILS_STORE_PATH_ENV = os.getenv("PROCESSED_EMAILS_STORE_PATH")
EMAILS_STORE_PATH = Path(EMAILS_STORE_PATH_ENV) if EMAILS_STORE_PATH_ENV else (DATA_DIR / "processed_emails.json")
EMAILS_STORE = ProcessedEmailsStore(EMAILS_STORE_PATH)

logger.info("Processed IDs store: %s", STORE_PATH)
logger.info("Processed emails store: %s", EMAILS_STORE_PATH)


_DEFAULT_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/gmail.readonly",
]


def _append_user_cached_items(user_email: str, items: List[Dict[str, Any]]) -> None:
    if not items:
        return
    with PROCESSED_ITEMS_LOCK:
        bucket = PROCESSED_ITEMS_BY_USER.setdefault(user_email, [])
        by_id = {it.get("id"): idx for idx, it in enumerate(bucket) if it.get("id")}
        for it in items:
            mid = it.get("id")
            if mid and mid in by_id:
                bucket[by_id[mid]] = it
            else:
                if mid:
                    by_id[mid] = len(bucket)
                bucket.append(it)


def model_predict_fn(subject: str, body: str) -> List[str]:
    """Adapter: use the loaded transformers classifier to return top-2 labels."""
    if simple_main.classifier is None:
        logger.error("Classifier is None; cannot predict")
        raise RuntimeError("Model not loaded")
    res = simple_main.classifier.predict(subject, body, top_k=2)
    if not res.get("success"):
        raise RuntimeError(f"Model returned unsuccessful result: {res.get('error')}")
    top2 = res.get("top_2_categories") or res.get("top_categories", [])
    labels = [str(x) for x in (top2 or [])]
    if len(labels) < 2:
        raise RuntimeError("Model did not return two categories")
    return labels[:2]


@app.post("/fetch-emails")
async def fetch_emails(
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> JSONResponse:
    """Trigger Gmail fetch for the verified user and classify with the AI model."""
    user_email = current_user.email
    session_tokens = {
        "access_token": current_user.access_token,
        "scopes": list(_DEFAULT_SCOPES),
    }

    class _UserStoreAdapter(set):
        def __contains__(self, x):
            return STORE.has_id(user_email, x)

        def add(self, x):
            STORE.add(user_email, x)

    store_adapter = _UserStoreAdapter()
    items = fetch_and_parse_new_emails(session_tokens, store_adapter, model_predict_fn)

    if items:
        _append_user_cached_items(user_email, items)
        EMAILS_STORE.upsert_many(user_email, items)

    return JSONResponse(items)


@app.get("/emails")
async def get_emails(
    refresh: bool = False,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> List[Dict[str, Any]]:
    """Return stored classified emails scoped strictly to the verified user.

    Pass `?refresh=true` to also fetch and classify new Gmail messages before returning.
    """
    user_email = current_user.email

    if refresh:
        session_tokens = {
            "access_token": current_user.access_token,
            "scopes": list(_DEFAULT_SCOPES),
        }

        class _UserStoreAdapter(set):
            def __contains__(self, x):
                return STORE.has_id(user_email, x)

            def add(self, x):
                STORE.add(user_email, x)

        store_adapter = _UserStoreAdapter()
        try:
            new_items = fetch_and_parse_new_emails(
                session_tokens,
                store_adapter,
                model_predict_fn,
                q=None,
                max_results=30,
            )
            if new_items:
                _append_user_cached_items(user_email, new_items)
                EMAILS_STORE.upsert_many(user_email, new_items)
        except Exception as exc:
            logger.warning("/emails refresh failed for %s: %s", user_email, exc.__class__.__name__)
            raise HTTPException(status_code=502, detail="Failed to fetch emails from Gmail")

    try:
        return EMAILS_STORE.get_all(user_email)
    except Exception:
        with PROCESSED_ITEMS_LOCK:
            return list(PROCESSED_ITEMS_BY_USER.get(user_email, []))


@app.post("/fetch-and-classify")
async def fetch_and_classify(
    max_results: int = 30,
    q: str | None = None,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    """Fetch recent Gmail messages and classify only the new ones for the verified user."""
    user_email = current_user.email
    token = current_user.access_token

    try:
        from google.oauth2.credentials import Credentials  # type: ignore
        from googleapiclient.discovery import build  # type: ignore

        creds = Credentials(token=token)
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    except Exception as exc:
        logger.warning("/fetch-and-classify: failed to build Gmail service: %s", exc.__class__.__name__)
        raise HTTPException(status_code=401, detail="Failed to build Gmail service")

    try:
        search_limit = min(500, max(50, int(max_results) * 10))
        ids = list_message_ids(service, user_id="me", q=q, max_results=search_limit)
    except Exception as exc:
        logger.warning("/fetch-and-classify: failed to list messages: %s", exc.__class__.__name__)
        raise HTTPException(status_code=401, detail="Failed to list Gmail messages")

    ids_new_all = [mid for mid in ids if mid and not STORE.has_id(user_email, mid)]
    ids_new = ids_new_all[:max_results]
    est_ms = len(ids_new) * 500
    logger.info(
        "/fetch-and-classify: user=%s scanned=%d, new_found=%d, batching=%d, est ~%d ms",
        user_email,
        len(ids),
        len(ids_new_all),
        len(ids_new),
        est_ms,
    )

    new_results: List[Dict[str, Any]] = []
    messages_data: List[Dict[str, Any]] = []
    for mid in ids_new:
        if not mid:
            continue
        try:
            info = get_message_plain(service, mid)
            messages_data.append(info)
        except Exception as exc:
            logger.warning("Failed to fetch message %s: %s", mid, exc.__class__.__name__)
            continue

    if not messages_data:
        return {"new_count": 0, "processed": [], "estimated_ms": 0}

    new_ids_to_record: List[str] = []
    try:
        logger.info("/fetch-and-classify: Batch classifying %d messages...", len(messages_data))
        emails_for_batch = [{"subject": m.get("subject") or "", "body": m.get("body") or ""} for m in messages_data]

        if simple_main.classifier is None:
            raise RuntimeError("Model not loaded")

        batch_results = simple_main.classifier.predict_batch(emails_for_batch, top_k=2, batch_size=2)

        for info, result in zip(messages_data, batch_results):
            if not result.get("success"):
                logger.warning("Model failed for message %s: %s", info.get("id"), result.get("error"))
                continue

            cats = result.get("top_2_categories") or result.get("top_categories", [])
            cats = [str(c) for c in cats][:2]
            if len(cats) < 2:
                logger.warning("Model returned < 2 categories for message %s", info.get("id"))
                continue

            mid = info.get("id")
            item = {
                "id": mid,
                "threadId": info.get("threadId"),
                "date": info.get("date"),
                "sender": info.get("from"),
                "subject": info.get("subject") or "",
                "body": info.get("body") or "",
                "categories": cats,
                "processed_at": datetime.utcnow().isoformat() + "Z",
            }
            new_results.append(item)
            if mid:
                new_ids_to_record.append(mid)

        logger.info(
            "/fetch-and-classify: Successfully classified %d/%d messages",
            len(new_results),
            len(messages_data),
        )
    except Exception as exc:
        logger.exception("Batch classification error: %s", exc)
        logger.info("Falling back to single-message classification...")
        for info in messages_data:
            try:
                subject = info.get("subject") or ""
                body = info.get("body") or ""
                cats = model_predict_fn(subject, body)
                if not isinstance(cats, list) or len(cats) != 2:
                    continue
                mid = info.get("id")
                item = {
                    "id": mid,
                    "threadId": info.get("threadId"),
                    "date": info.get("date"),
                    "sender": info.get("from"),
                    "subject": subject,
                    "body": body,
                    "categories": cats,
                    "processed_at": datetime.utcnow().isoformat() + "Z",
                }
                new_results.append(item)
                if mid:
                    new_ids_to_record.append(mid)
            except Exception as exc2:
                logger.exception("Single classification error for message %s: %s", info.get("id"), exc2)
                continue

    if new_ids_to_record:
        STORE.add_ids(user_email, new_ids_to_record)
    if new_results:
        EMAILS_STORE.upsert_many(user_email, new_results)
        _append_user_cached_items(user_email, new_results)

    return {"new_count": len(new_results), "processed": new_results, "estimated_ms": est_ms}


@app.post("/reclassify/{message_id}")
async def reclassify_message(
    message_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
) -> Dict[str, Any]:
    """Re-classify a single Gmail message by id for the verified user."""
    user_email = current_user.email
    token = current_user.access_token

    try:
        from google.oauth2.credentials import Credentials  # type: ignore
        from googleapiclient.discovery import build  # type: ignore

        creds = Credentials(token=token)
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    except Exception as exc:
        logger.warning("/reclassify: failed to build Gmail service: %s", exc.__class__.__name__)
        raise HTTPException(status_code=401, detail="Failed to build Gmail service")

    try:
        info = get_message_plain(service, message_id)
        subject = info.get("subject") or ""
        body = info.get("body") or ""
        cats = model_predict_fn(subject, body)
        if not isinstance(cats, list) or len(cats) != 2:
            raise RuntimeError("Model did not return exactly two labels")
        item = {
            "id": info.get("id"),
            "threadId": info.get("threadId"),
            "date": info.get("date"),
            "sender": info.get("from"),
            "subject": subject,
            "body": body,
            "categories": cats,
            "processed_at": datetime.utcnow().isoformat() + "Z",
        }
        EMAILS_STORE.upsert_many(user_email, [item])
        _append_user_cached_items(user_email, [item])
        STORE.add(user_email, message_id)
        return item
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("/reclassify: failed to reclassify %s: %s", message_id, exc)
        raise HTTPException(status_code=500, detail=f"Failed to reclassify: {exc}")
