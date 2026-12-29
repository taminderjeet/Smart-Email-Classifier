"""User-scoped JSON store for classified Gmail emails.

On-disk schema (v2):
{
  "schema_version": 2,
  "users": {
    "user_a@gmail.com": [
      {
        "id": "18c123",
        "threadId": "1789ab",
        "date": "2025-10-16",
        "sender": "Alice <alice@example.com>",
        "subject": "Hello",
        "body": "...",
        "categories": ["announcements", "deadlines"],
        "processed_at": "2025-10-17T09:15:10Z"
      }
    ]
  }
}
"""
from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)


def _normalize_email(user_email: str) -> str:
    normalized = (user_email or "").strip().lower()
    if not normalized or "@" not in normalized:
        raise ValueError("Valid user_email is required for store access")
    return normalized


class ProcessedEmailsStore:
    """Thread-safe, user-scoped JSON store for classified email payloads."""

    SCHEMA_VERSION = 2

    def __init__(self, path: str | os.PathLike[str] = "processed_emails.json") -> None:
        self.path = Path(path).resolve()
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if not self.path.exists():
                self._atomic_write(self._empty_store())
            else:
                # Validate existing file on startup without crashing or leaking legacy emails
                self._read_store()

    # ------------ Public API ------------
    def get_all(self, user_email: str) -> List[Dict[str, Any]]:
        email = _normalize_email(user_email)
        with self._lock:
            store = self._read_store()
            items = store["users"].get(email, [])
            return [dict(item) for item in items]

    def get_emails(self, user_email: str) -> List[Dict[str, Any]]:
        return self.get_all(user_email)

    def get_by_id(self, user_email: str, email_id: str) -> Optional[Dict[str, Any]]:
        email = _normalize_email(user_email)
        target_id = str(email_id or "").strip()
        if not target_id:
            return None
        with self._lock:
            store = self._read_store()
            for item in store["users"].get(email, []):
                if str(item.get("id") or "").strip() == target_id:
                    return dict(item)
            return None

    def get(self, user_email: str, message_id: str) -> Optional[Dict[str, Any]]:
        return self.get_by_id(user_email, message_id)

    def add_email(self, user_email: str, item: Dict[str, Any]) -> None:
        self.upsert_many(user_email, [item])

    def upsert(self, user_email: str, item: Dict[str, Any]) -> None:
        self.upsert_many(user_email, [item])

    def save_emails(self, user_email: str, items: Iterable[Dict[str, Any]]) -> None:
        self.upsert_many(user_email, items)

    def upsert_many(self, user_email: str, items: Iterable[Dict[str, Any]]) -> None:
        email = _normalize_email(user_email)
        with self._lock:
            store = self._read_store()
            existing_list = store["users"].get(email, [])
            by_id: Dict[str, Dict[str, Any]] = {}
            for existing in existing_list:
                mid = str(existing.get("id") or "").strip()
                if mid:
                    by_id[mid] = dict(existing)

            for item in items:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or "").strip()
                if mid:
                    by_id[mid] = dict(item)

            store["users"][email] = list(by_id.values())
            self._atomic_write(store)

    def overwrite_all(self, user_email: str, items: Iterable[Dict[str, Any]]) -> None:
        email = _normalize_email(user_email)
        with self._lock:
            store = self._read_store()
            by_id: Dict[str, Dict[str, Any]] = {}
            for item in items:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("id") or "").strip()
                if mid:
                    by_id[mid] = dict(item)
            store["users"][email] = list(by_id.values())
            self._atomic_write(store)

    def clear_user(self, user_email: str) -> int:
        """Delete all stored emails for the given user and persist immediately."""
        email = _normalize_email(user_email)
        with self._lock:
            store = self._read_store()
            existing = store["users"].pop(email, [])
            self._atomic_write(store)
            return len(existing) if isinstance(existing, list) else 0

    # ------------ Internals ------------
    @classmethod
    def _empty_store(cls) -> Dict[str, Any]:
        return {"schema_version": cls.SCHEMA_VERSION, "users": {}}

    def _read_store(self) -> Dict[str, Any]:
        if not self.path.exists():
            return self._empty_store()
        try:
            with self.path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            logger.warning("Failed to read %s (%s); initializing clean user-scoped store", self.path.name, exc.__class__.__name__)
            return self._empty_store()

        if (
            not isinstance(data, dict)
            or data.get("schema_version") != self.SCHEMA_VERSION
            or not isinstance(data.get("users"), dict)
        ):
            logger.warning("Detected legacy unscoped store format; initializing clean user-scoped store")
            return self._empty_store()

        clean_users: Dict[str, List[Dict[str, Any]]] = {}
        for k, v in data["users"].items():
            if isinstance(k, str) and "@" in k and isinstance(v, list):
                norm_k = k.strip().lower()
                bucket = clean_users.setdefault(norm_k, [])
                for item in v:
                    if isinstance(item, dict):
                        bucket.append(item)
        return {"schema_version": self.SCHEMA_VERSION, "users": clean_users}

    def _atomic_write(self, data: Dict[str, Any]) -> None:
        tmp_dir = str(self.path.parent)
        tmp_name: str | None = None
        try:
            with NamedTemporaryFile(
                "w",
                encoding="utf-8",
                delete=False,
                dir=tmp_dir,
                prefix=self.path.stem + ".",
                suffix=".tmp",
            ) as tf:
                tmp_name = tf.name
                json.dump(data, tf, ensure_ascii=False, indent=2)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_name, self.path)
            tmp_name = None
        finally:
            if tmp_name and os.path.exists(tmp_name):
                try:
                    os.remove(tmp_name)
                except OSError:
                    pass
