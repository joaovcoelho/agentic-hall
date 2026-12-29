#!/usr/bin/env python3
"""Local multi-agent messaging bus server (zero external dependencies).

Listens strictly on 127.0.0.1 / localhost (IPv4 loopback). Provides:
- REST API (GET/POST only) for sessions, channels, messages, mentions, locks, and acks
- Server-Sent Events (/api/events) for live updates with session-validity checks
- Hardened static web UI (no inline scripts, strict CSP, HttpOnly session cookie + CSRF)
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import http.cookies
import http.server
import json
import logging
import os
import queue
import re
import secrets
import sqlite3
import stat
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Constants & validation allow-lists
# ---------------------------------------------------------------------------

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 7337
DEFAULT_DATA_DIR = Path.home() / ".agentic-hall"
STATIC_DIR = Path(__file__).resolve().parent / "static"

MAX_BODY_BYTES = 256 * 1024  # 256 KB
MAX_MESSAGE_BODY = 16000
MAX_NAME_LEN = 120
MAX_CHANNEL_LEN = 48
MAX_LIMIT = 200

SESSION_IDLE_TTL_SECONDS = 12 * 3600
SESSION_MAX_TTL_SECONDS = 24 * 3600
COOKIE_NAME = "agentic_hall_session"
CSRF_HEADER = "X-Agentic-Hall-CSRF"

ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
ALLOWED_STATUSES = frozenset({"online", "idle", "busy", "offline"})
ALLOWED_KINDS = frozenset({"chat", "status", "request", "lock", "unlock", "ack"})

DEFAULT_HUMAN_HANDLE = "human/dashboard"
DEFAULT_HUMAN_NAME = "Owner (Human)"

RE_VENDOR = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
RE_PROJECT = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
RE_CHANNEL = re.compile(r"^[a-z0-9][a-z0-9._-]{0,47}$")
RE_HANDLE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,127}$")
RE_MENTION = re.compile(r"(?<![a-zA-Z0-9._/-])@([a-zA-Z0-9][a-zA-Z0-9._/:-]{0,127})")
RE_CTRL = re.compile(r"[\x00-\x1f\x7f]")

STATIC_FILES: dict[str, tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

LOG = logging.getLogger("agentic-hall")


def utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def slugify(value: str, max_len: int = 40) -> str:
    lowered = value.strip().lower()
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", lowered).strip("-._")
    if not cleaned:
        cleaned = "session"
    return cleaned[:max_len]


def hash_token_for_storage(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def ensure_data_dir(data_dir: Path) -> Path:
    resolved = data_dir.expanduser().resolve()
    resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(resolved, 0o700)
    mode = stat.S_IMODE(resolved.stat().st_mode)
    if mode & 0o077:
        raise RuntimeError(f"Data directory {resolved} has overly permissive mode {oct(mode)}.")
    return resolved


def load_or_create_master_token(data_dir: Path) -> str:
    """Resolve master API token: env var -> 0600 file -> newly generated file."""
    env_token = os.environ.get("AGENTIC_HALL_TOKEN", "").strip()
    if env_token:
        if len(env_token) < 16:
            raise ValueError("AGENTIC_HALL_TOKEN must be at least 16 characters.")
        return env_token

    token_path = data_dir / "token"
    if token_path.is_symlink():
        raise RuntimeError("Refusing to use symlinked token file.")

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if token_path.exists():
        mode = stat.S_IMODE(token_path.stat().st_mode)
        if mode & 0o077:
            os.chmod(token_path, 0o600)
        fd = os.open(str(token_path), os.O_RDONLY | nofollow)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            token = fh.read().strip()
        if len(token) >= 16:
            return token

    token = secrets.token_urlsafe(32)
    fd = os.open(str(token_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | nofollow, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token + "\n")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    os.chmod(token_path, 0o600)
    LOG.info("Generated new local token at %s (0600 permissions).", token_path)
    return token


def _parse_int_field(value: Any, name: str, required: bool = False) -> Optional[int]:
    if value is None:
        if required:
            raise ValueError(f"Missing required integer field '{name}'.")
        return None
    if isinstance(value, bool):
        raise ValueError(f"Invalid integer field '{name}'.")
    try:
        return int(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid integer field '{name}'.") from exc


def _str_or_default(body: dict[str, Any], key: str, default: str) -> str:
    val = body.get(key)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ValueError(f"Field '{key}' must be a string.")
    return val if val.strip() else default


def _optional_str(body: dict[str, Any], key: str) -> Optional[str]:
    val = body.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"Field '{key}' must be a string.")
    return val


# ---------------------------------------------------------------------------
# Rate limiter (sliding window per client IP + bucket)
# ---------------------------------------------------------------------------

class RateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[tuple[str, str], list[float]] = {}

    def allow(self, client_ip: str, bucket: str, limit: int, window_seconds: float) -> bool:
        now = time.monotonic()
        cutoff = now - window_seconds
        key = (client_ip, bucket)
        with self._lock:
            hits = self._buckets.get(key)
            if hits is None:
                self._buckets[key] = [now]
                return True
            hits = [t for t in hits if t >= cutoff]
            if len(hits) >= limit:
                self._buckets[key] = hits
                return False
            hits.append(now)
            self._buckets[key] = hits
            return True


# ---------------------------------------------------------------------------
# SSE Event broadcaster
# ---------------------------------------------------------------------------

class EventBroker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: list[queue.Queue[tuple[str, dict[str, Any]]]] = []

    def subscribe(self) -> queue.Queue[tuple[str, dict[str, Any]]]:
        q: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=128)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[tuple[str, dict[str, Any]]]) -> None:
        with self._lock:
            try:
                self._subscribers.remove(q)
            except ValueError:
                pass

    def publish(self, event_name: str, payload: dict[str, Any]) -> None:
        with self._lock:
            targets = list(self._subscribers)
        for q in targets:
            try:
                q.put_nowait((event_name, payload))
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait((event_name, payload))
                except queue.Full:
                    pass


# ---------------------------------------------------------------------------
# SQLite storage layer (parameterized queries only)
# ---------------------------------------------------------------------------

class BusStore:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.RLock()
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if db_path.is_symlink():
            raise RuntimeError("Refusing to open symlinked database file.")
        if not db_path.exists():
            fd = os.open(str(db_path), os.O_RDWR | os.O_CREAT | nofollow, 0o600)
            os.close(fd)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._init_schema()
        self._enforce_db_permissions()

    def _enforce_db_permissions(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self._db_path) + suffix)
            if p.exists() and not p.is_symlink():
                os.chmod(p, 0o600)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS auth_sessions (
                sid_hash TEXT PRIMARY KEY,
                csrf_token TEXT NOT NULL,
                created_at REAL NOT NULL,
                last_seen_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                handle TEXT UNIQUE NOT NULL,
                vendor TEXT NOT NULL,
                project TEXT NOT NULL,
                name TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'online',
                cwd TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT NOT NULL DEFAULT 'general',
                from_handle TEXT NOT NULL,
                from_vendor TEXT NOT NULL DEFAULT 'human',
                from_project TEXT NOT NULL DEFAULT 'local',
                from_name TEXT NOT NULL DEFAULT '',
                kind TEXT NOT NULL DEFAULT 'chat',
                body TEXT NOT NULL,
                reply_to_id INTEGER,
                created_at TEXT NOT NULL,
                FOREIGN KEY (reply_to_id) REFERENCES messages(id)
            );

            CREATE TABLE IF NOT EXISTS message_mentions (
                message_id INTEGER NOT NULL,
                raw_tag TEXT NOT NULL,
                target_type TEXT NOT NULL,
                target_value TEXT NOT NULL,
                PRIMARY KEY (message_id, raw_tag),
                FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS message_acks (
                message_id INTEGER NOT NULL,
                handle TEXT NOT NULL,
                acked_at TEXT NOT NULL,
                PRIMARY KEY (message_id, handle),
                FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_messages_channel_id ON messages(channel, id);
            CREATE INDEX IF NOT EXISTS idx_messages_reply_to ON messages(reply_to_id);
            CREATE INDEX IF NOT EXISTS idx_mentions_target ON message_mentions(target_type, target_value, message_id);
            """
        )
        now = utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO sessions (id, handle, vendor, project, name, status, created_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                ("sess_human_dashboard", DEFAULT_HUMAN_HANDLE, "human", "dashboard", DEFAULT_HUMAN_NAME, "online", now, now),
            )
            # Migrate earlier confusing "You (UI)" label on existing databases.
            self._conn.execute(
                "UPDATE sessions SET name = ? WHERE id = 'sess_human_dashboard' AND name = 'You (UI)'",
                (DEFAULT_HUMAN_NAME,),
            )
            self._conn.execute(
                "UPDATE messages SET from_name = ? WHERE from_handle = ? AND from_name = 'You (UI)'",
                (DEFAULT_HUMAN_NAME, DEFAULT_HUMAN_HANDLE),
            )

    # -- Auth sessions ------------------------------------------------------

    def create_auth_session(self) -> tuple[str, str]:
        sid = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        now = time.time()
        with self._lock:
            with self._conn:
                self._conn.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (now,))
                self._conn.execute(
                    """
                    INSERT INTO auth_sessions (sid_hash, csrf_token, created_at, last_seen_at, expires_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (hash_token_for_storage(sid), csrf, now, now, now + SESSION_MAX_TTL_SECONDS),
                )
        return sid, csrf

    def is_auth_session_active(self, sid: str) -> bool:
        """Read-only validity check (does not refresh last_seen_at; safe for SSE keepalive ticks)."""
        if not sid:
            return False
        now = time.time()
        sid_hash = hash_token_for_storage(sid)
        with self._lock:
            row = self._conn.execute(
                "SELECT last_seen_at, expires_at FROM auth_sessions WHERE sid_hash = ?",
                (sid_hash,),
            ).fetchone()
            if row is None:
                return False
            if now > row["expires_at"] or (now - row["last_seen_at"]) > SESSION_IDLE_TTL_SECONDS:
                with self._conn:
                    self._conn.execute("DELETE FROM auth_sessions WHERE sid_hash = ?", (sid_hash,))
                return False
            return True

    def get_auth_session(self, sid: str) -> Optional[dict[str, Any]]:
        if not sid:
            return None
        now = time.time()
        sid_hash = hash_token_for_storage(sid)
        with self._lock:
            row = self._conn.execute(
                "SELECT sid_hash, csrf_token, created_at, last_seen_at, expires_at FROM auth_sessions WHERE sid_hash = ?",
                (sid_hash,),
            ).fetchone()
            if row is None:
                return None
            if now > row["expires_at"] or (now - row["last_seen_at"]) > SESSION_IDLE_TTL_SECONDS:
                with self._conn:
                    self._conn.execute("DELETE FROM auth_sessions WHERE sid_hash = ?", (sid_hash,))
                return None
            with self._conn:
                self._conn.execute(
                    "UPDATE auth_sessions SET last_seen_at = ? WHERE sid_hash = ?",
                    (now, sid_hash),
                )
            return {"csrf_token": row["csrf_token"]}

    def delete_auth_session(self, sid: str) -> None:
        if not sid:
            return
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "DELETE FROM auth_sessions WHERE sid_hash = ?",
                    (hash_token_for_storage(sid),),
                )

    # -- Agent sessions -----------------------------------------------------

    def register_session(
        self,
        vendor: str,
        project: str,
        name: str,
        handle: Optional[str] = None,
        status: str = "online",
        cwd: str = "",
        metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        vendor_clean = vendor.strip().lower()
        project_clean = project.strip()
        name_clean = name.strip()
        status_clean = status.strip().lower()

        if not RE_VENDOR.match(vendor_clean):
            raise ValueError("Invalid vendor (use lowercase letters, digits, '-' or '_').")
        if not RE_PROJECT.match(project_clean):
            raise ValueError("Invalid project name.")
        if not name_clean or len(name_clean) > MAX_NAME_LEN:
            raise ValueError("Session name must be 1-120 characters.")
        if status_clean not in ALLOWED_STATUSES:
            raise ValueError("Invalid session status.")

        if handle is not None and handle.strip():
            handle_clean = handle.strip().lower()
            if not RE_HANDLE.match(handle_clean):
                raise ValueError("Invalid handle format.")
        else:
            proj_slug = slugify(project_clean, 32)
            name_slug = slugify(name_clean, 40)
            handle_clean = f"{vendor_clean}/{proj_slug}/{name_slug}"

        cwd_clean = cwd.strip()[:512]
        meta_json = json.dumps(metadata or {}, separators=(",", ":"))
        if len(meta_json) > 8192:
            raise ValueError("Metadata payload too large.")

        now = utc_now_iso()
        with self._lock:
            with self._conn:
                existing = self._conn.execute(
                    "SELECT id FROM sessions WHERE handle = ?",
                    (handle_clean,),
                ).fetchone()
                if existing is None:
                    sess_id = f"sess_{secrets.token_hex(8)}"
                    self._conn.execute(
                        """
                        INSERT INTO sessions (id, handle, vendor, project, name, status, cwd, metadata_json, created_at, last_seen_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (sess_id, handle_clean, vendor_clean, project_clean, name_clean, status_clean, cwd_clean, meta_json, now, now),
                    )
                else:
                    sess_id = existing["id"]
                    self._conn.execute(
                        """
                        UPDATE sessions
                        SET vendor = ?, project = ?, name = ?, status = ?, cwd = ?, metadata_json = ?, last_seen_at = ?
                        WHERE id = ?
                        """,
                        (vendor_clean, project_clean, name_clean, status_clean, cwd_clean, meta_json, now, sess_id),
                    )
            row = self._conn.execute("SELECT * FROM sessions WHERE id = ?", (sess_id,)).fetchone()
        return self._row_to_session(row)

    def heartbeat_session(self, handle: str, status: str = "online") -> dict[str, Any]:
        handle_clean = handle.strip().lower()
        status_clean = status.strip().lower()
        if not RE_HANDLE.match(handle_clean):
            raise ValueError("Invalid handle.")
        if status_clean not in ALLOWED_STATUSES:
            raise ValueError("Invalid status.")
        now = utc_now_iso()
        with self._lock:
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE sessions SET status = ?, last_seen_at = ? WHERE handle = ?",
                    (status_clean, now, handle_clean),
                )
                if cur.rowcount == 0:
                    raise KeyError("Session not found.")
            row = self._conn.execute("SELECT * FROM sessions WHERE handle = ?", (handle_clean,)).fetchone()
        return self._row_to_session(row)

    def list_sessions(
        self,
        vendor: Optional[str] = None,
        project: Optional[str] = None,
        status: Optional[str] = None,
        query: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if vendor:
            clauses.append("lower(vendor) = ?")
            params.append(vendor.strip().lower())
        if project:
            clauses.append("lower(project) = ?")
            params.append(project.strip().lower())
        if status:
            clauses.append("lower(status) = ?")
            params.append(status.strip().lower())
        if query:
            like = f"%{query.strip().lower()}%"
            clauses.append("(lower(handle) LIKE ? OR lower(name) LIKE ? OR lower(project) LIKE ? OR lower(vendor) LIKE ?)")
            params.extend([like, like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM sessions {where} ORDER BY project COLLATE NOCASE, vendor COLLATE NOCASE, name COLLATE NOCASE"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_session(r) for r in rows]

    def _row_to_session(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            meta = json.loads(row["metadata_json"])
        except Exception:
            meta = {}
        return {
            "id": row["id"],
            "handle": row["handle"],
            "vendor": row["vendor"],
            "project": row["project"],
            "name": row["name"],
            "status": row["status"],
            "cwd": row["cwd"],
            "metadata": meta,
            "created_at": row["created_at"],
            "last_seen_at": row["last_seen_at"],
        }

    # -- Messages, mentions, acks, locks ------------------------------------

    def _resolve_mentions(self, body: str) -> list[tuple[str, str, str]]:
        """Parse @tags from body and return deduplicated (raw_tag, target_type, target_value)."""
        found = RE_MENTION.findall(body)
        if not found:
            return []
        with self._lock:
            sessions = self._conn.execute("SELECT handle, vendor, project, name FROM sessions").fetchall()
        by_handle = {r["handle"].lower(): r["handle"] for r in sessions}
        by_project: dict[str, list[str]] = {}
        for r in sessions:
            by_project.setdefault(r["project"].lower(), []).append(r["handle"])

        results: dict[str, tuple[str, str, str]] = {}
        for raw in found:
            norm = raw.lower().rstrip(".,;:!?)")
            if not norm or norm in results:
                continue
            if norm == "all":
                results[norm] = (norm, "all", "all")
            elif norm.startswith("vendor:") and len(norm) > 7:
                results[norm] = (norm, "vendor", norm[7:])
            elif norm.startswith("project:") and len(norm) > 8:
                results[norm] = (norm, "project", norm[8:])
            elif norm in by_handle:
                results[norm] = (norm, "session", by_handle[norm])
            elif norm in by_project and len(by_project[norm]) == 1:
                results[norm] = (norm, "session", by_project[norm][0])
            else:
                results[norm] = (norm, "unresolved", norm)
        return list(results.values())

    def create_message(
        self,
        from_handle: str,
        body: str,
        channel: str = "general",
        kind: str = "chat",
        reply_to_id: Optional[int] = None,
    ) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
        """Insert a message and return (created_message, updated_acked_parent_or_None)."""
        handle_clean = from_handle.strip().lower()
        channel_clean = channel.strip().lower() or "general"
        kind_clean = kind.strip().lower() or "chat"
        body_clean = body.strip()

        if not RE_HANDLE.match(handle_clean):
            raise ValueError("Invalid sender handle.")
        if not RE_CHANNEL.match(channel_clean):
            raise ValueError("Invalid channel name.")
        if kind_clean not in ALLOWED_KINDS:
            raise ValueError("Invalid message kind.")
        if not body_clean or len(body_clean) > MAX_MESSAGE_BODY:
            raise ValueError(f"Message body must be 1-{MAX_MESSAGE_BODY} characters.")
        if reply_to_id is not None and (not isinstance(reply_to_id, int) or isinstance(reply_to_id, bool) or reply_to_id <= 0):
            raise ValueError("Invalid reply_to_id.")

        now = utc_now_iso()
        acked_parent: Optional[dict[str, Any]] = None
        with self._lock:
            # Validate reply_to_id BEFORE any writes so failures cannot leave partial state.
            parent_row = None
            if reply_to_id is not None:
                parent_row = self._conn.execute(
                    "SELECT id, channel, from_handle FROM messages WHERE id = ?",
                    (reply_to_id,),
                ).fetchone()
                if parent_row is None:
                    raise ValueError("reply_to_id does not exist.")

            sender = self._conn.execute(
                "SELECT handle, vendor, project, name FROM sessions WHERE handle = ?",
                (handle_clean,),
            ).fetchone()
            if sender is None:
                parts = handle_clean.split("/")
                vendor = parts[0] if parts and RE_VENDOR.match(parts[0]) else "agent"
                project = parts[1] if len(parts) > 1 and RE_PROJECT.match(parts[1]) else "general"
                name = parts[-1] if parts else handle_clean
            else:
                vendor = sender["vendor"]
                project = sender["project"]
                name = sender["name"]

            mentions = self._resolve_mentions(body_clean)

            with self._conn:
                if sender is not None:
                    self._conn.execute(
                        "UPDATE sessions SET last_seen_at = ? WHERE handle = ?",
                        (now, handle_clean),
                    )
                cur = self._conn.execute(
                    """
                    INSERT INTO messages (channel, from_handle, from_vendor, from_project, from_name, kind, body, reply_to_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (channel_clean, handle_clean, vendor, project, name, kind_clean, body_clean, reply_to_id, now),
                )
                msg_id = int(cur.lastrowid)
                for raw_tag, target_type, target_value in mentions:
                    self._conn.execute(
                        """
                        INSERT OR IGNORE INTO message_mentions (message_id, raw_tag, target_type, target_value)
                        VALUES (?, ?, ?, ?)
                        """,
                        (msg_id, raw_tag, target_type, target_value),
                    )
                # Unify kind='ack' replies with message_acks so UI pills and API stay consistent.
                if kind_clean == "ack" and reply_to_id is not None:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO message_acks (message_id, handle, acked_at) VALUES (?, ?, ?)",
                        (reply_to_id, handle_clean, now),
                    )

            created = self._fetch_message_by_id(msg_id)
            if kind_clean == "ack" and reply_to_id is not None:
                acked_parent = self._fetch_message_by_id(reply_to_id)
            return created, acked_parent

    def ack_message(self, message_id: int, handle: str) -> dict[str, Any]:
        handle_clean = handle.strip().lower()
        if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id <= 0:
            raise ValueError("Invalid message_id.")
        if not RE_HANDLE.match(handle_clean):
            raise ValueError("Invalid handle.")
        now = utc_now_iso()
        with self._lock:
            exists = self._conn.execute("SELECT id FROM messages WHERE id = ?", (message_id,)).fetchone()
            if exists is None:
                raise KeyError("Message not found.")
            with self._conn:
                self._conn.execute(
                    "INSERT OR REPLACE INTO message_acks (message_id, handle, acked_at) VALUES (?, ?, ?)",
                    (message_id, handle_clean, now),
                )
            return self._fetch_message_by_id(message_id)

    def _fetch_message_by_id(self, msg_id: int) -> dict[str, Any]:
        row = self._conn.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        if row is None:
            raise KeyError("Message not found.")
        return self._hydrate_messages([row])[0]

    def _hydrate_messages(self, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        if not rows:
            return []
        ids = [r["id"] for r in rows]
        placeholders = ",".join("?" for _ in ids)
        mention_rows = self._conn.execute(
            f"SELECT message_id, raw_tag, target_type, target_value FROM message_mentions WHERE message_id IN ({placeholders})",
            ids,
        ).fetchall()
        ack_rows = self._conn.execute(
            f"SELECT message_id, handle, acked_at FROM message_acks WHERE message_id IN ({placeholders})",
            ids,
        ).fetchall()
        reply_ids = list({r["reply_to_id"] for r in rows if r["reply_to_id"] is not None})
        replies: dict[int, dict[str, Any]] = {}
        if reply_ids:
            rp = ",".join("?" for _ in reply_ids)
            for rr in self._conn.execute(
                f"SELECT id, channel, from_handle, from_name, body FROM messages WHERE id IN ({rp})",
                reply_ids,
            ).fetchall():
                snippet = rr["body"][:100] + ("…" if len(rr["body"]) > 100 else "")
                replies[rr["id"]] = {
                    "id": rr["id"],
                    "channel": rr["channel"],
                    "from_handle": rr["from_handle"],
                    "from_name": rr["from_name"],
                    "snippet": snippet,
                }

        mentions_map: dict[int, list[dict[str, str]]] = {}
        for m in mention_rows:
            mentions_map.setdefault(m["message_id"], []).append(
                {
                    "raw_tag": m["raw_tag"],
                    "target_type": m["target_type"],
                    "target_value": m["target_value"],
                }
            )
        acks_map: dict[int, list[dict[str, str]]] = {}
        for a in ack_rows:
            acks_map.setdefault(a["message_id"], []).append(
                {"handle": a["handle"], "acked_at": a["acked_at"]}
            )

        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    "id": r["id"],
                    "channel": r["channel"],
                    "from_handle": r["from_handle"],
                    "from_vendor": r["from_vendor"],
                    "from_project": r["from_project"],
                    "from_name": r["from_name"],
                    "kind": r["kind"],
                    "body": r["body"],
                    "reply_to_id": r["reply_to_id"],
                    "reply_preview": replies.get(r["reply_to_id"]) if r["reply_to_id"] else None,
                    "mentions": mentions_map.get(r["id"], []),
                    "acks": acks_map.get(r["id"], []),
                    "created_at": r["created_at"],
                }
            )
        return out

    def get_latest_message_id(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM messages").fetchone()
            return int(row["max_id"]) if row else 0

    def list_active_locks(self, channel: Optional[str] = None) -> list[dict[str, Any]]:
        """Compute currently held locks across full channel history (unfiltered)."""
        params: list[Any] = []
        where = "WHERE kind IN ('lock', 'unlock')"
        if channel:
            where += " AND channel = ?"
            params.append(channel.strip().lower())
        sql = f"SELECT id, channel, from_handle, from_name, kind, body, reply_to_id, created_at FROM messages {where} ORDER BY id ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()

        # Keyed by lock message id so multiple locks or targeted reply_to_id unlocks work cleanly.
        held: dict[int, dict[str, Any]] = {}
        for r in rows:
            if r["kind"] == "lock":
                held[r["id"]] = {
                    "id": r["id"],
                    "channel": r["channel"],
                    "from_handle": r["from_handle"],
                    "from_name": r["from_name"],
                    "body": r["body"],
                    "created_at": r["created_at"],
                }
            elif r["kind"] == "unlock":
                if r["reply_to_id"] and r["reply_to_id"] in held:
                    del held[r["reply_to_id"]]
                else:
                    # Release locks held by the same sender in this channel.
                    to_drop = [
                        lid
                        for lid, info in held.items()
                        if info["channel"] == r["channel"] and info["from_handle"].lower() == r["from_handle"].lower()
                    ]
                    for lid in to_drop:
                        del held[lid]
        return list(held.values())

    def list_messages(
        self,
        channel: Optional[str] = None,
        vendor: Optional[str] = None,
        project: Optional[str] = None,
        mentioned: Optional[str] = None,
        include_self: bool = False,
        since_id: Optional[int] = None,
        search: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit_clamped = max(1, min(int(limit), MAX_LIMIT))
        clauses: list[str] = []
        params: list[Any] = []
        if channel:
            clauses.append("m.channel = ?")
            params.append(channel.strip().lower())
        if vendor:
            clauses.append("lower(m.from_vendor) = ?")
            params.append(vendor.strip().lower())
        if project:
            clauses.append("lower(m.from_project) = ?")
            params.append(project.strip().lower())
        forward_cursor = since_id is not None and since_id > 0
        if forward_cursor:
            clauses.append("m.id > ?")
            params.append(since_id)
        if search:
            like = f"%{search.strip().lower()}%"
            clauses.append("(lower(m.body) LIKE ? OR lower(m.from_handle) LIKE ? OR lower(m.from_name) LIKE ?)")
            params.extend([like, like, like])
        if mentioned:
            target = mentioned.strip().lstrip("@").lower()
            with self._lock:
                sess = self._conn.execute(
                    "SELECT handle, vendor, project FROM sessions WHERE handle = ?",
                    (target,),
                ).fetchone()
            target_vendor = sess["vendor"].lower() if sess else (target.split("/")[0] if "/" in target else "")
            target_project = sess["project"].lower() if sess else (target.split("/")[1] if target.count("/") >= 1 else "")
            self_guard = "" if include_self else "AND lower(m.from_handle) != ?"
            mention_clause = f"""
                (
                    EXISTS (
                        SELECT 1 FROM message_mentions mm
                        WHERE mm.message_id = m.id
                          AND (
                            (mm.target_type = 'session' AND lower(mm.target_value) = ?)
                            OR (mm.target_type = 'all' {self_guard})
                            OR (mm.target_type = 'vendor' AND lower(mm.target_value) = ? {self_guard})
                            OR (mm.target_type = 'project' AND lower(mm.target_value) = ? {self_guard})
                          )
                    )
                    OR (
                        m.reply_to_id IS NOT NULL
                        {self_guard}
                        AND EXISTS (
                            SELECT 1 FROM messages parent
                            WHERE parent.id = m.reply_to_id AND lower(parent.from_handle) = ?
                        )
                    )
                )
            """
            clauses.append(mention_clause)
            if include_self:
                params.extend([target, target_vendor, target_project, target])
            else:
                params.extend([target, target, target_vendor, target, target_project, target, target, target])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        if forward_cursor:
            sql = f"SELECT m.* FROM messages m {where} ORDER BY m.id ASC LIMIT ?"
        else:
            sql = f"SELECT m.* FROM messages m {where} ORDER BY m.id DESC LIMIT ?"
        params.append(limit_clamped)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            if not forward_cursor:
                rows.reverse()
            return self._hydrate_messages(rows)

    def list_channels(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT channel, COUNT(*) AS message_count, MAX(id) AS last_message_id, MAX(created_at) AS last_message_at
                FROM messages
                GROUP BY channel
                ORDER BY channel
                """
            ).fetchall()
        channels: dict[str, dict[str, Any]] = {
            "general": {"name": "general", "message_count": 0, "last_message_id": 0, "last_message_at": None},
            "docker": {"name": "docker", "message_count": 0, "last_message_id": 0, "last_message_at": None},
        }
        for r in rows:
            channels[r["channel"]] = {
                "name": r["channel"],
                "message_count": r["message_count"],
                "last_message_id": int(r["last_message_id"] or 0),
                "last_message_at": r["last_message_at"],
            }
        return list(channels.values())


# ---------------------------------------------------------------------------
# HTTP Server & Handler
# ---------------------------------------------------------------------------

class AgenticHallServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[http.server.BaseHTTPRequestHandler],
        store: BusStore,
        broker: EventBroker,
        master_token: str,
        bound_port: Optional[int] = None,
    ) -> None:
        super().__init__(server_address, handler_class)
        self.store = store
        self.broker = broker
        self.master_token_bytes = master_token.encode("utf-8")
        self.rate_limiter = RateLimiter()
        self.actual_port = bound_port or self.server_address[1]
        self.allowed_origins = frozenset(
            {
                f"http://127.0.0.1:{self.actual_port}",
                f"http://localhost:{self.actual_port}",
            }
        )
        self.allowed_host_headers = frozenset(
            {
                f"127.0.0.1:{self.actual_port}",
                f"localhost:{self.actual_port}",
                "127.0.0.1",
                "localhost",
            }
        )


class AgenticHallHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30.0
    server: AgenticHallServer

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # Strip query parameters and control chars so tokens/search queries never reach logs.
        raw_path = urllib.parse.urlsplit(getattr(self, "path", "") or "").path
        safe_path = RE_CTRL.sub("", raw_path)[:256]
        method = RE_CTRL.sub("", getattr(self, "command", "-") or "-")[:16]
        LOG.info("%s - %s %s %s", self.client_address[0], method, safe_path, code)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        msg = RE_CTRL.sub("", format % args)[:256]
        LOG.info("%s - %s", self.client_address[0], msg)

    def _apply_security_headers(self) -> None:
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        self.send_header("Cache-Control", "no-store")

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        extra_headers: Optional[list[tuple[str, str]]] = None,
        close_conn: bool = False,
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if close_conn:
            self.close_connection = True
        self.send_response(status)
        self._apply_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if close_conn:
            self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers:
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str, close_conn: bool = False) -> None:
        self._send_json(status, {"error": message}, close_conn=close_conn)

    def _drain_optional_body(self) -> bool:
        """Drain a bounded request body so HTTP/1.1 keep-alive connections stay aligned."""
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return True
        try:
            length = int(raw_len)
        except ValueError:
            return False
        if length <= 0:
            return True
        if length > MAX_BODY_BYTES:
            return False
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(remaining)
            if not chunk:
                return False
            remaining -= len(chunk)
        return True

    def _check_host_and_origin(self, require_same_origin_on_post: bool = False, is_body_method: bool = False) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self.server.allowed_host_headers:
            self._send_error_json(403, "Forbidden host header.", close_conn=is_body_method)
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in self.server.allowed_origins:
            self._send_error_json(403, "Forbidden origin.", close_conn=is_body_method)
            return False
        if require_same_origin_on_post and origin and origin not in self.server.allowed_origins:
            self._send_error_json(403, "Cross-origin POST rejected.", close_conn=is_body_method)
            return False
        return True

    def _read_cookie_sid(self) -> str:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return ""
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(raw)
        except http.cookies.CookieError:
            return ""
        morsel = jar.get(COOKIE_NAME)
        return morsel.value if morsel else ""

    def _authenticate(self, require_csrf_for_cookie: bool = False) -> tuple[bool, Optional[str], Optional[str], str]:
        """Return (is_authenticated, auth_kind, csrf_token, cookie_sid)."""
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            candidate = auth_header[7:].strip().encode("utf-8")
            if candidate and hmac.compare_digest(candidate, self.server.master_token_bytes):
                return True, "bearer", None, ""
            return False, None, None, ""

        sid = self._read_cookie_sid()
        sess = self.server.store.get_auth_session(sid)
        if sess is None:
            return False, None, None, ""

        csrf_expected = sess["csrf_token"]
        if require_csrf_for_cookie:
            csrf_given = (self.headers.get(CSRF_HEADER) or "").strip()
            if not csrf_given or not hmac.compare_digest(csrf_given, csrf_expected):
                return False, "csrf_failed", csrf_expected, sid
        return True, "cookie", csrf_expected, sid

    def _read_json_body(self) -> dict[str, Any]:
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            raise ValueError("Content-Type must be application/json.")
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length.") from exc
        if length < 0 or length > MAX_BODY_BYTES:
            raise ValueError("Request body exceeds maximum allowed size.")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ValueError("Invalid JSON body.") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object.")
        return data

    # Reject disallowed HTTP methods explicitly and close connection to avoid unread-body desync.
    def do_PUT(self) -> None:
        self._send_error_json(405, "Method not allowed.", close_conn=True)

    def do_DELETE(self) -> None:
        self._send_error_json(405, "Method not allowed.", close_conn=True)

    def do_PATCH(self) -> None:
        self._send_error_json(405, "Method not allowed.", close_conn=True)

    def do_OPTIONS(self) -> None:
        self._send_error_json(405, "Method not allowed.", close_conn=True)

    def do_TRACE(self) -> None:
        self._send_error_json(405, "Method not allowed.", close_conn=True)

    def do_GET(self) -> None:
        if not self._check_host_and_origin():
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        if path in STATIC_FILES:
            filename, content_type = STATIC_FILES[path]
            file_path = STATIC_DIR / filename
            if not file_path.is_file():
                self._send_error_json(404, "Not found.")
                return
            data = file_path.read_bytes()
            self.send_response(200)
            self._apply_security_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if path == "/api/health":
            self._send_json(200, {"ok": True})
            return

        if not self.server.rate_limiter.allow(self.client_address[0], "get", 300, 60.0):
            self._send_error_json(429, "Rate limit exceeded.")
            return

        if path == "/api/auth/status":
            ok, auth_kind, csrf, _ = self._authenticate(require_csrf_for_cookie=False)
            self._send_json(
                200,
                {
                    "authenticated": ok,
                    "auth_kind": auth_kind,
                    "csrf_token": csrf if auth_kind == "cookie" else None,
                    "operator_handle": DEFAULT_HUMAN_HANDLE if ok else None,
                },
            )
            return

        if not path.startswith("/api/"):
            self._send_error_json(404, "Not found.")
            return

        ok, auth_kind, _, cookie_sid = self._authenticate(require_csrf_for_cookie=False)
        if not ok:
            self._send_error_json(401, "Authentication required.")
            return

        try:
            if path == "/api/sessions":
                sessions = self.server.store.list_sessions(
                    vendor=_first(query, "vendor"),
                    project=_first(query, "project"),
                    status=_first(query, "status"),
                    query=_first(query, "q"),
                )
                self._send_json(200, {"sessions": sessions})
                return

            if path == "/api/channels":
                self._send_json(
                    200,
                    {
                        "channels": self.server.store.list_channels(),
                        "active_locks": self.server.store.list_active_locks(),
                        "latest_message_id": self.server.store.get_latest_message_id(),
                    },
                )
                return

            if path == "/api/messages":
                since_raw = _first(query, "since_id")
                limit_raw = _first(query, "limit")
                since_id = int(since_raw) if since_raw is not None else None
                limit = int(limit_raw) if limit_raw is not None else 100
                include_self = (_first(query, "include_self") or "").lower() in ("1", "true", "yes")
                channel_param = _first(query, "channel")
                messages = self.server.store.list_messages(
                    channel=channel_param,
                    vendor=_first(query, "vendor"),
                    project=_first(query, "project"),
                    mentioned=_first(query, "mentioned"),
                    include_self=include_self,
                    since_id=since_id,
                    search=_first(query, "q"),
                    limit=limit,
                )
                self._send_json(
                    200,
                    {
                        "messages": messages,
                        "active_locks": self.server.store.list_active_locks(channel=channel_param),
                        "latest_message_id": self.server.store.get_latest_message_id(),
                    },
                )
                return

            if path == "/api/events":
                self._handle_sse(auth_kind=auth_kind or "bearer", cookie_sid=cookie_sid)
                return

            self._send_error_json(404, "Not found.")
        except ValueError as exc:
            self._send_error_json(400, str(exc))
        except Exception:
            LOG.exception("Unhandled error in GET")
            self._send_error_json(500, "Internal server error.")

    def do_POST(self) -> None:
        if not self._check_host_and_origin(require_same_origin_on_post=True, is_body_method=True):
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/api/auth/login":
            if not self.server.rate_limiter.allow(self.client_address[0], "login", 12, 60.0):
                self._send_error_json(429, "Too many login attempts. Wait a minute.", close_conn=True)
                return
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_error_json(400, str(exc), close_conn=True)
                return
            candidate = str(body.get("token") or "").strip().encode("utf-8")
            if not candidate or not hmac.compare_digest(candidate, self.server.master_token_bytes):
                self._send_error_json(401, "Invalid token.")
                return
            sid, csrf = self.server.store.create_auth_session()
            # TODO(security): Cookie omits Secure because this server strictly binds to
            # plain http://127.0.0.1 loopback for local desktop agents and browsers.
            # Add Secure if placed behind a TLS-terminating reverse proxy.
            cookie = f"{COOKIE_NAME}={sid}; HttpOnly; SameSite=Strict; Path=/"
            self._send_json(
                200,
                {"authenticated": True, "csrf_token": csrf, "operator_handle": DEFAULT_HUMAN_HANDLE},
                extra_headers=[("Set-Cookie", cookie)],
            )
            return

        if not self.server.rate_limiter.allow(self.client_address[0], "post", 180, 60.0):
            self._send_error_json(429, "Rate limit exceeded.", close_conn=True)
            return

        ok, auth_kind, _, cookie_sid = self._authenticate(require_csrf_for_cookie=True)
        if not ok:
            if auth_kind == "csrf_failed":
                self._send_error_json(403, "Invalid or missing CSRF token.", close_conn=True)
            else:
                self._send_error_json(401, "Authentication required.", close_conn=True)
            return

        if path == "/api/auth/logout":
            drained = self._drain_optional_body()
            self.server.store.delete_auth_session(cookie_sid)
            clear_cookie = f"{COOKIE_NAME}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
            self._send_json(
                200,
                {"authenticated": False},
                extra_headers=[("Set-Cookie", clear_cookie)],
                close_conn=not drained,
            )
            return

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_error_json(400, str(exc), close_conn=True)
            return

        try:
            if path == "/api/sessions/register":
                session = self.server.store.register_session(
                    vendor=_str_or_default(body, "vendor", ""),
                    project=_str_or_default(body, "project", ""),
                    name=_str_or_default(body, "name", ""),
                    handle=_optional_str(body, "handle"),
                    status=_str_or_default(body, "status", "online"),
                    cwd=_str_or_default(body, "cwd", ""),
                    metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else None,
                )
                self.server.broker.publish("session", session)
                self._send_json(200, {"session": session})
                return

            if path == "/api/sessions/heartbeat":
                session = self.server.store.heartbeat_session(
                    handle=_str_or_default(body, "handle", ""),
                    status=_str_or_default(body, "status", "online"),
                )
                self.server.broker.publish("session", session)
                self._send_json(200, {"session": session})
                return

            if path == "/api/messages":
                reply_to_id = _parse_int_field(body.get("reply_to_id"), "reply_to_id", required=False)
                msg, acked_parent = self.server.store.create_message(
                    from_handle=_str_or_default(body, "from_handle", ""),
                    body=_str_or_default(body, "body", ""),
                    channel=_str_or_default(body, "channel", "general"),
                    kind=_str_or_default(body, "kind", "chat"),
                    reply_to_id=reply_to_id,
                )
                self.server.broker.publish("message", msg)
                if acked_parent is not None:
                    self.server.broker.publish("ack", acked_parent)
                self._send_json(201, {"message": msg})
                return

            if path == "/api/messages/ack":
                msg_id = _parse_int_field(body.get("message_id"), "message_id", required=True)
                assert msg_id is not None
                msg = self.server.store.ack_message(
                    message_id=msg_id,
                    handle=_str_or_default(body, "handle", ""),
                )
                self.server.broker.publish("ack", msg)
                self._send_json(200, {"message": msg})
                return

            self._send_error_json(404, "Not found.")
        except KeyError as exc:
            self._send_error_json(404, str(exc))
        except ValueError as exc:
            self._send_error_json(400, str(exc))
        except Exception:
            LOG.exception("Unhandled error in POST")
            self._send_error_json(500, "Internal server error.")

    def _handle_sse(self, auth_kind: str, cookie_sid: str) -> None:
        self.close_connection = True
        sub = self.server.broker.subscribe()
        try:
            self.send_response(200)
            self._apply_security_headers()
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Connection", "close")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    event_name, payload = sub.get(timeout=15.0)
                    if auth_kind == "cookie" and not self.server.store.is_auth_session_active(cookie_sid):
                        return
                    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                    frame = f"event: {event_name}\ndata: ".encode("utf-8") + encoded + b"\n\n"
                    self.wfile.write(frame)
                    self.wfile.flush()
                except queue.Empty:
                    if auth_kind == "cookie" and not self.server.store.is_auth_session_active(cookie_sid):
                        return
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return
        finally:
            self.server.broker.unsubscribe(sub)


def _first(query: dict[str, list[str]], key: str) -> Optional[str]:
    vals = query.get(key)
    if not vals:
        return None
    return vals[0]


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    data_dir: Path = DEFAULT_DATA_DIR,
    token: Optional[str] = None,
) -> AgenticHallServer:
    if host not in ALLOWED_LOOPBACK_HOSTS:
        raise ValueError(f"Refusing to bind non-loopback host '{host}'. Use 127.0.0.1 or localhost.")
    resolved_dir = ensure_data_dir(data_dir)
    master_token = token if token is not None else load_or_create_master_token(resolved_dir)
    store = BusStore(resolved_dir / "bus.sqlite3")
    broker = EventBroker()
    return AgenticHallServer((host, port), AgenticHallHandler, store=store, broker=broker, master_token=master_token)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Local multi-agent messaging bus server")
    parser.add_argument("--host", default=DEFAULT_HOST, help="Loopback bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Port (default: 7337)")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR, help="Directory for SQLite DB and token")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    server = create_server(host=args.host, port=args.port, data_dir=args.data_dir)
    LOG.info("agentic-hall listening on http://%s:%d (data dir: %s)", args.host, server.actual_port, args.data_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        LOG.info("Shutting down.")
    finally:
        server.server_close()
        server.store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
