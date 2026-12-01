# -*- coding: utf-8 -*-
"""对外 MCP key 存储：key → 平台用户（"甲"方案：谁的 key 就是谁的权限）。

只存 key 的 SHA-256，明文只在生成那一刻返回一次。库放在 SECRET_DIR，
工具层的生产守卫禁止智能体读写该目录。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KEY_PREFIX = "zgk_"
_DISPLAY_PREFIX_LEN = 10


class KeyLimitError(ValueError):
    """当前用户有效 key 数已到上限。"""


def hash_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def looks_like_key(value: str) -> bool:
    return value.startswith(KEY_PREFIX) and 20 <= len(value) <= 128


@dataclass(frozen=True)
class KeyRecord:
    key_id: str
    key_prefix: str
    user_id: str
    username: str
    nick_name: str
    name: str
    created_at: float
    expires_at: float | None
    revoked_at: float | None
    revoked_by: str
    last_used_at: float | None
    use_count: int
    phone_enc: str = ""
    # 生效时间；None = 生成即生效。expires_at 为 None = 永久有效。
    not_before: float | None = None

    def status(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        if self.revoked_at is not None:
            return "revoked"
        if self.expires_at is not None and self.expires_at <= now:
            return "expired"
        if self.not_before is not None and now < self.not_before:
            return "pending"
        return "active"

    def is_active(self, now: float | None = None) -> bool:
        return self.status(now) == "active"

    def to_public(self) -> dict[str, Any]:
        return {
            "key_id": self.key_id,
            "key_prefix": self.key_prefix,
            "user_id": self.user_id,
            "username": self.username,
            "nick_name": self.nick_name,
            "name": self.name,
            "created_at": self.created_at,
            "not_before": self.not_before,
            "expires_at": self.expires_at,
            "permanent": self.expires_at is None,
            "revoked_at": self.revoked_at,
            "revoked_by": self.revoked_by,
            "last_used_at": self.last_used_at,
            "use_count": self.use_count,
            "status": self.status(),
        }


_COLUMNS = (
    "key_id, key_prefix, user_id, username, nick_name, name, created_at, "
    "expires_at, revoked_at, revoked_by, last_used_at, use_count, phone_enc, not_before"
)


def _record(row: sqlite3.Row) -> KeyRecord:
    return KeyRecord(
        key_id=row["key_id"],
        key_prefix=row["key_prefix"],
        user_id=row["user_id"],
        username=row["username"],
        nick_name=row["nick_name"] or "",
        name=row["name"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        revoked_at=row["revoked_at"],
        revoked_by=row["revoked_by"] or "",
        last_used_at=row["last_used_at"],
        use_count=int(row["use_count"] or 0),
        phone_enc=row["phone_enc"] or "",
        not_before=row["not_before"],
    )


class McpKeyStore:
    def __init__(self, path: Path | None = None) -> None:
        if path is None:
            from qwenpaw.constant import SECRET_DIR

            path = Path(SECRET_DIR) / "mcp_keys.db"
        self.path = path
        self._initialized = False
        self._lock = threading.Lock()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        with self._lock:
            if not self._initialized:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS mcp_keys (
                        key_id TEXT PRIMARY KEY,
                        key_hash TEXT NOT NULL UNIQUE,
                        key_prefix TEXT NOT NULL,
                        user_id TEXT NOT NULL,
                        username TEXT NOT NULL,
                        nick_name TEXT NOT NULL DEFAULT '',
                        phone_enc TEXT NOT NULL DEFAULT '',
                        name TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        expires_at REAL,
                        revoked_at REAL,
                        revoked_by TEXT NOT NULL DEFAULT '',
                        last_used_at REAL,
                        use_count INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE INDEX IF NOT EXISTS mcp_keys_user
                        ON mcp_keys(user_id);
                    CREATE TABLE IF NOT EXISTS mcp_key_audit (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts REAL NOT NULL,
                        key_id TEXT NOT NULL DEFAULT '',
                        user_id TEXT NOT NULL DEFAULT '',
                        username TEXT NOT NULL DEFAULT '',
                        event TEXT NOT NULL,
                        detail TEXT NOT NULL DEFAULT ''
                    );
                    CREATE INDEX IF NOT EXISTS mcp_key_audit_key
                        ON mcp_key_audit(key_id, ts);
                    CREATE INDEX IF NOT EXISTS mcp_key_audit_user
                        ON mcp_key_audit(user_id, ts);
                    """
                )
                columns = {row[1] for row in conn.execute("PRAGMA table_info(mcp_keys)")}
                if "not_before" not in columns:  # 早期库升级：加"生效时间"
                    conn.execute("ALTER TABLE mcp_keys ADD COLUMN not_before REAL")
                conn.commit()
                self._initialized = True
        try:
            self.path.chmod(0o600)
        except OSError:  # pragma: no cover - read-only FS in tests
            pass
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------ keys
    def create(
        self,
        *,
        user_id: str,
        username: str,
        nick_name: str = "",
        name: str,
        max_active: int,
        days: int | None = None,
        expires_at: float | None = None,
        not_before: float | None = None,
        permanent: bool = False,
        phone_enc: str = "",
        now: float | None = None,
    ) -> tuple[KeyRecord, str]:
        """有效期三选一：permanent（永久）/ expires_at（到期时刻）/ days（天数）。
        not_before 可选：到这个时刻才生效（"时间范围"的起点）。"""
        now = time.time() if now is None else now
        plaintext = KEY_PREFIX + secrets.token_urlsafe(32)
        key_id = "k_" + secrets.token_hex(8)
        if permanent:
            expires_at = None
        elif expires_at is None:
            if not days:
                raise ValueError("必须指定有效期：永久、到期时间或天数")
            expires_at = now + days * 86400
        if expires_at is not None and expires_at <= max(now, not_before or now):
            raise ValueError("到期时间必须晚于现在和生效时间")
        validity = (
            "永久" if expires_at is None
            else time.strftime("至 %Y-%m-%d %H:%M", time.localtime(expires_at))
        )
        if not_before:
            validity = time.strftime("%Y-%m-%d %H:%M 起", time.localtime(not_before)) + validity
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute(
                "SELECT COUNT(*) FROM mcp_keys WHERE user_id=? AND "
                "revoked_at IS NULL AND (expires_at IS NULL OR expires_at>?)",
                (user_id, now),
            ).fetchone()[0]
            if active >= max_active:
                raise KeyLimitError(
                    f"每人最多 {max_active} 把有效 key，请先吊销不用的 key"
                )
            conn.execute(
                "INSERT INTO mcp_keys (key_id, key_hash, key_prefix, user_id, "
                "username, nick_name, phone_enc, name, created_at, expires_at, "
                "not_before) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    key_id,
                    hash_key(plaintext),
                    plaintext[:_DISPLAY_PREFIX_LEN],
                    user_id,
                    username,
                    nick_name,
                    phone_enc,
                    name,
                    now,
                    expires_at,
                    not_before,
                ),
            )
            self._audit(conn, now, key_id, user_id, username, "create",
                        f"name={name}; 有效期={validity}")
        record = self.get(key_id)
        assert record is not None
        return record, plaintext

    def get(self, key_id: str) -> KeyRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM mcp_keys WHERE key_id=?", (key_id,)
            ).fetchone()
        return _record(row) if row else None

    def list_keys(self, user_id: str | None = None) -> list[KeyRecord]:
        with self._connect() as conn:
            if user_id is None:
                rows = conn.execute(
                    f"SELECT {_COLUMNS} FROM mcp_keys ORDER BY created_at DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {_COLUMNS} FROM mcp_keys WHERE user_id=? "
                    "ORDER BY created_at DESC",
                    (user_id,),
                ).fetchall()
        return [_record(row) for row in rows]

    def resolve(self, plaintext: str, now: float | None = None) -> KeyRecord | None:
        """明文 key → 有效记录；吊销、过期、不存在都返回 None。"""
        if not looks_like_key(plaintext):
            return None
        digest = hash_key(plaintext)
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS}, key_hash FROM mcp_keys WHERE key_hash=?",
                (digest,),
            ).fetchone()
        if row is None or not hmac.compare_digest(row["key_hash"], digest):
            return None
        record = _record(row)
        return record if record.is_active(now) else None

    def revoke(self, key_id: str, *, actor: str, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._connect() as conn:
            row = conn.execute(
                "SELECT user_id, username FROM mcp_keys WHERE key_id=? "
                "AND revoked_at IS NULL",
                (key_id,),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "UPDATE mcp_keys SET revoked_at=?, revoked_by=? WHERE key_id=?",
                (now, actor, key_id),
            )
            self._audit(conn, now, key_id, row["user_id"], row["username"],
                        "revoke", f"by={actor}")
        return True

    def touch(self, key_id: str, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute(
                "UPDATE mcp_keys SET last_used_at=?, use_count=use_count+1 "
                "WHERE key_id=?",
                (now, key_id),
            )

    # ----------------------------------------------------------------- audit
    @staticmethod
    def _audit(conn, ts, key_id, user_id, username, event, detail) -> None:
        conn.execute(
            "INSERT INTO mcp_key_audit (ts, key_id, user_id, username, event, "
            "detail) VALUES (?, ?, ?, ?, ?, ?)",
            (ts, key_id or "", user_id or "", username or "", event,
             (detail or "")[:500]),
        )

    def audit(
        self,
        event: str,
        *,
        key_id: str = "",
        user_id: str = "",
        username: str = "",
        detail: str = "",
        now: float | None = None,
    ) -> None:
        now = time.time() if now is None else now
        with self._connect() as conn:
            self._audit(conn, now, key_id, user_id, username, event, detail)
            conn.execute(
                "DELETE FROM mcp_key_audit WHERE ts < ?", (now - 180 * 86400,)
            )

    def list_audit(
        self, *, key_id: str | None = None, user_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if key_id is not None:
            clauses.append("key_id=?")
            params.append(key_id)
        if user_id is not None:
            clauses.append("user_id=?")
            params.append(user_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT ts, key_id, user_id, username, event, detail "
                f"FROM mcp_key_audit {where} ORDER BY ts DESC, id DESC LIMIT ?",
                (*params, max(1, min(limit, 500))),
            ).fetchall()
        return [dict(row) for row in rows]


_STORE: McpKeyStore | None = None


def get_key_store() -> McpKeyStore:
    global _STORE
    if _STORE is None:
        _STORE = McpKeyStore()
    return _STORE
