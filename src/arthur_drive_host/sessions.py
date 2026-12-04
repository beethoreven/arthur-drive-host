"""網頁的登入憑證。

Google 的憑證（ID token）大約一小時就過期，拿它當每個請求的通行證，使用者會在
工作中途被登出。所以 Google 的憑證只在登入當下驗一次，之後改用這裡發的登入憑證：
不透明的隨機字串，資料庫只存 SHA-256；閒置 90 天才過期，每用一次重新起算；
不論用得多勤，發出 180 天後一定過期。

權限不靠登入憑證：每個請求都另外現查分享與人員是否停用，收回權限下一個請求就生效。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import secrets
import sqlite3
from collections.abc import Callable

from arthur_drive_host.core import rules
from arthur_drive_host.db import Database
from arthur_drive_host.timeutil import from_iso, to_iso, utcnow

TOKEN_PREFIX = "ads_"


@dataclasses.dataclass(frozen=True)
class Session:
    id: int
    email: str
    created_at: str
    last_used_at: str
    client: str | None

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Sessions:
    def __init__(self, db: Database, *, clock: Callable[[], dt.datetime] = utcnow) -> None:
        self.db = db
        self._clock = clock

    def create(self, email: str, client: str | None) -> tuple[Session, str]:
        """發一個新的登入憑證。回傳 (登入憑證的紀錄, 憑證本身)；憑證本身只有這一次拿得到。"""
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        now = to_iso(self._clock())
        cursor = self.db.connection().execute(
            "INSERT INTO sessions(token_hash, email, created_at, last_used_at, client) VALUES(?, ?, ?, ?, ?)",
            (_hash(token), email, now, now, (client or "").strip()[:200] or None),
        )
        return self._get(int(cursor.lastrowid)), token

    def authenticate(self, token: str | None) -> Session | None:
        """登入憑證有效就回傳它的紀錄；過期的順便刪掉。最後使用時間最多每小時寫一次。"""
        if not token or not token.startswith(TOKEN_PREFIX) or len(token) > 200:
            return None
        conn = self.db.connection()
        row = conn.execute("SELECT * FROM sessions WHERE token_hash = ?", (_hash(token),)).fetchone()
        if row is None:
            return None
        now = self._clock()
        last = from_iso(row["last_used_at"]) or now
        created = from_iso(row["created_at"]) or now
        if now - last >= rules.SESSION_IDLE_EXPIRY or now - created >= rules.SESSION_MAX_AGE:
            conn.execute("DELETE FROM sessions WHERE id = ?", (row["id"],))
            return None
        if now - last >= rules.SESSION_TOUCH_INTERVAL:
            conn.execute("UPDATE sessions SET last_used_at = ? WHERE id = ?", (to_iso(now), row["id"]))
            row = conn.execute("SELECT * FROM sessions WHERE id = ?", (row["id"],)).fetchone()
        return _session(row)

    def list(self, email: str | None = None) -> list[Session]:
        conn = self.db.connection()
        if email:
            rows = conn.execute("SELECT * FROM sessions WHERE email = ? ORDER BY last_used_at DESC", (email,))
        else:
            rows = conn.execute("SELECT * FROM sessions ORDER BY email, last_used_at DESC")
        return [_session(row) for row in rows]

    def revoke(self, session_id: int) -> bool:
        cursor = self.db.connection().execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        return cursor.rowcount > 0

    def revoke_token(self, token: str) -> bool:
        cursor = self.db.connection().execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))
        return cursor.rowcount > 0

    def revoke_all(self, email: str) -> int:
        cursor = self.db.connection().execute("DELETE FROM sessions WHERE email = ?", (email,))
        return cursor.rowcount

    def active(self, session_id: int) -> bool:
        """這個登入憑證還在（沒被登出、收回、過期刪掉）。"""
        row = self.db.connection().execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return row is not None

    def purge_expired(self) -> int:
        now = self._clock()
        cursor = self.db.connection().execute(
            "DELETE FROM sessions WHERE last_used_at < ? OR created_at < ?",
            (to_iso(now - rules.SESSION_IDLE_EXPIRY), to_iso(now - rules.SESSION_MAX_AGE)),
        )
        return cursor.rowcount

    def _get(self, session_id: int) -> Session:
        row = self.db.connection().execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return _session(row)


def _session(row: sqlite3.Row) -> Session:
    return Session(
        id=row["id"],
        email=row["email"],
        created_at=row["created_at"],
        last_used_at=row["last_used_at"],
        client=row["client"],
    )
