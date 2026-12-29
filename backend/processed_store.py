"""User-scoped JSON store for tracking processed Gmail message IDs.

On-disk schema (v2):
{
  "schema_version": 2,
  "users": {
    "user_a@gmail.com": ["msg_id_1", "msg_id_2"],
    "user_b@gmail.com": ["msg_id_3"]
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
from typing import Any, Dict, Iterable, List, Set

logger = logging.getLogger(__name__)


def _normalize_email(user_email: str) -> str:
    normalized = (user_email or "").strip().lower()
    if not normalized or "@" not in normalized:
        raise ValueError("Valid user_email is required for store access")
    return normalized


class ProcessedStore:
    """Thread-safe, user-scoped JSON store for processed Gmail message IDs."""

    SCHEMA_VERSION = 2

    def __init__(self, ids_path: str | os.PathLike[str] = "processed_ids.json") -> None:
        self.path = Path(ids_path).resolve()
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            if not self.path.exists():
                self._atomic_write(self._empty_store())
            else:
                # Validate existing file on startup without crashing or leaking legacy IDs
                self._read_store()

    # --------------- Public API ---------------
    def has_id(self, user_email: str, message_id: str) -> bool:
        email = _normalize_email(user_email)
        mid = str(message_id or "").strip()
        if not mid:
            return False
        with self._lock:
            return mid in self._get_user_ids_set(email)

    def has(self, user_email: str, message_id: str) -> bool:
        return self.has_id(user_email, message_id)

    def add(self, user_email: str, message_id: str) -> None:
        email = _normalize_email(user_email)
        mid = str(message_id or "").strip()
        if not mid:
            return
        with self._lock:
            store = self._read_store()
            users = store["users"]
            user_ids = set(str(x) for x in users.get(email, []) if x)
            if mid not in user_ids:
                user_ids.add(mid)
                users[email] = sorted(user_ids)
                self._atomic_write(store)

    def add_processed(self, user_email: str, message_id: str) -> None:
        self.add(user_email, message_id)

    def add_ids(self, user_email: str, list_ids: Iterable[str]) -> None:
        email = _normalize_email(user_email)
        with self._lock:
            store = self._read_store()
            users = store["users"]
            user_ids = set(str(x) for x in users.get(email, []) if x)
            before = len(user_ids)
            user_ids.update(str(x).strip() for x in list_ids if x and str(x).strip())
            if len(user_ids) != before or email not in users:
                users[email] = sorted(user_ids)
                self._atomic_write(store)

    def add_many(self, user_email: str, list_ids: Iterable[str]) -> None:
        self.add_ids(user_email, list_ids)

    def get_all(self, user_email: str) -> List[str]:
        email = _normalize_email(user_email)
        with self._lock:
            return sorted(self._get_user_ids_set(email))

    def clear_user(self, user_email: str) -> int:
        """Delete all processed IDs for the given user and persist immediately."""
        email = _normalize_email(user_email)
        with self._lock:
            store = self._read_store()
            users = store["users"]
            existing = users.pop(email, [])
            self._atomic_write(store)
            return len(existing) if isinstance(existing, list) else 0

    # --------------- Internals ---------------
    @classmethod
    def _empty_store(cls) -> Dict[str, Any]:
        return {"schema_version": cls.SCHEMA_VERSION, "users": {}}

    def _get_user_ids_set(self, normalized_email: str) -> Set[str]:
        store = self._read_store()
        raw = store["users"].get(normalized_email, [])
        if not isinstance(raw, list):
            return set()
        return {str(x) for x in raw if x}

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

        clean_users: Dict[str, List[str]] = {}
        for k, v in data["users"].items():
            if isinstance(k, str) and "@" in k and isinstance(v, list):
                norm_k = k.strip().lower()
                existing = set(clean_users.get(norm_k, []))
                existing.update(str(item) for item in v if item)
                clean_users[norm_k] = sorted(existing)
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
