"""誰可以做什麼。

第一階段只有「程式」：每個程式一把金鑰、一個可讀寫的根資料夾（預設 apps/<名稱>），另外可以設它的根資料夾
最多用多少空間。允許從網際網路連的一定要設：金鑰常常跟著程式放到別的裝置上，被拿走時最多用掉這麼多。
金鑰只在建立時顯示一次；資料庫只存 SHA-256 與前 7 個字元（讓你認得是哪一把）。
停用或換掉金鑰後，下一個請求就被拒絕：每個請求都現查資料庫，不靠快取。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import re
import secrets
import sqlite3
import threading
from collections.abc import Callable, Sequence

from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import INTERNAL_DIR_NAME, PathError, join_path, split_path
from arthur_drive_host.db import Database
from arthur_drive_host.timeutil import to_iso, utcnow

APP_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,39}$")
KEY_PREFIX = "ad_"
KEY_HINT_LENGTH = 7
DEFAULT_APPS_DIR = "apps"
# 「最後上線時間」每個程式最多每分鐘寫一次資料庫，免得每個請求都寫。
TOUCH_INTERVAL = dt.timedelta(seconds=60)


class AppError(ValueError):
    """程式的設定不合規則，或找不到那個程式。"""


@dataclasses.dataclass(frozen=True)
class App:
    id: int
    name: str
    root: tuple[str, ...]
    key_hint: str
    created_at: str
    disabled_at: str | None
    last_seen_at: str | None
    last_client: str | None
    public_at: str | None = None
    quota_bytes: int | None = None
    """根資料夾的空間上限；None 是不設上限（只受整個雲端硬碟的上限限制）。"""

    @property
    def actor(self) -> str:
        """寫進活動紀錄的身分。"""
        return f"app:{self.name}"

    @property
    def enabled(self) -> bool:
        return self.disabled_at is None

    @property
    def public(self) -> bool:
        """允許從網際網路（公開入口）連；沒允許的只能走私人入口。"""
        return self.public_at is not None

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "root": join_path(self.root),
            "key_hint": self.key_hint,
            "created_at": self.created_at,
            "enabled": self.enabled,
            "disabled_at": self.disabled_at,
            "last_seen_at": self.last_seen_at,
            "last_client": self.last_client,
            "public": self.public,
            "public_at": self.public_at,
            "quota_bytes": self.quota_bytes,
        }


def scope(app: App, relative: Sequence[str]) -> tuple[str, ...]:
    """程式給的相對路徑 → 雲端資料夾裡的位置。

    相對路徑已經過 split_path 逐段檢查（沒有 ..、沒有磁碟代號），接在根資料夾後面，
    所以程式碰不到自己根資料夾以外的地方。
    """
    return app.root + tuple(relative)


def relative_to(app: App, segments: Sequence[str]) -> str:
    """雲端資料夾裡的位置 → 程式看到的相對路徑。"""
    return join_path(tuple(segments)[len(app.root) :])


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def validate_app_name(name: str) -> str:
    if not isinstance(name, str) or not APP_NAME_PATTERN.match(name):
        raise AppError("程式名稱要以英文字母或數字開頭，只用英文字母、數字、- 與 _，最多 40 個字元")
    return name


def parse_root(text: str) -> tuple[str, ...]:
    try:
        segments = split_path(text)
    except PathError as exc:
        raise AppError(f"根資料夾不合規則：{exc}") from None
    if segments and segments[0].casefold() == INTERNAL_DIR_NAME:
        raise AppError("根資料夾不能放在阿舍雲自己用的資料夾裡")
    return segments


class Apps:
    def __init__(self, db: Database, *, clock: Callable[[], dt.datetime] = utcnow) -> None:
        self.db = db
        self._clock = clock
        self._lock = threading.Lock()
        self._touched: dict[int, tuple[dt.datetime, str | None]] = {}

    def overlapping(self, segments: Sequence[str], *, exclude: str | None = None) -> list[App]:
        """根資料夾跟 segments 是同一個、在它裡面、或包住它的其他程式（看得到彼此的檔案）。"""
        mine = tuple(segment.casefold() for segment in segments)
        found = []
        for app in self.list():
            if exclude is not None and app.name.casefold() == exclude.casefold():
                continue
            theirs = tuple(segment.casefold() for segment in app.root)
            shorter = min(len(mine), len(theirs))
            if mine[:shorter] == theirs[:shorter]:
                found.append(app)
        return found

    def create(self, name: str, root: str | None = None) -> tuple[App, str]:
        """建立程式，回傳 (程式, 金鑰)。金鑰只有這一次拿得到。"""
        name = validate_app_name(name)
        segments = parse_root(root if root is not None else f"{DEFAULT_APPS_DIR}/{name}")
        key = _new_key()
        try:
            self.db.connection().execute(
                "INSERT INTO apps(name, root, key_hash, key_hint, created_at) VALUES(?, ?, ?, ?, ?)",
                (name, join_path(segments), hash_key(key), key[:KEY_HINT_LENGTH], to_iso(self._clock())),
            )
        except sqlite3.IntegrityError:
            raise AppError(f"已經有叫「{name}」的程式") from None
        return self.get(name), key

    def get(self, name: str) -> App:
        row = self.db.connection().execute("SELECT * FROM apps WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise AppError(f"沒有叫「{name}」的程式")
        return _app(row)

    def list(self) -> list[App]:
        rows = self.db.connection().execute("SELECT * FROM apps ORDER BY name COLLATE NOCASE")
        return [_app(row) for row in rows]

    def set_enabled(self, name: str, enabled: bool) -> App:
        app = self.get(name)
        self.db.connection().execute(
            "UPDATE apps SET disabled_at = ? WHERE id = ?",
            (None if enabled else to_iso(self._clock()), app.id),
        )
        return self.get(name)

    def set_public(self, name: str, public: bool, *, quota_bytes: object = None) -> App:
        """允許或不允許這個程式從網際網路（公開入口）連。私人入口不受影響。

        允許時一定要有空間上限：這次一起給（quota_bytes），或之前就設過。"""
        app = self.get(name)
        quota = app.quota_bytes
        if public and quota_bytes is not None:
            quota = _check_quota(quota_bytes)
        if public and quota is None:
            raise AppError(f"允許「{name}」從網際網路連之前，要先設它的空間上限")
        self.db.connection().execute(
            "UPDATE apps SET public_at = ?, quota_bytes = ? WHERE id = ?",
            (to_iso(self._clock()) if public else None, quota, app.id),
        )
        return self.get(name)

    def set_quota(self, name: str, quota_bytes: object) -> App:
        """設程式根資料夾的空間上限；None 是不設上限（允許從網際網路連的不能不設）。"""
        app = self.get(name)
        quota = None if quota_bytes is None else _check_quota(quota_bytes)
        if quota is None and app.public:
            raise AppError(f"「{name}」允許從網際網路連，一定要有空間上限")
        self.db.connection().execute("UPDATE apps SET quota_bytes = ? WHERE id = ?", (quota, app.id))
        return self.get(name)

    def rotate_key(self, name: str) -> tuple[App, str]:
        """換一把新金鑰；舊的立刻失效。"""
        app = self.get(name)
        key = _new_key()
        self.db.connection().execute(
            "UPDATE apps SET key_hash = ?, key_hint = ? WHERE id = ?",
            (hash_key(key), key[:KEY_HINT_LENGTH], app.id),
        )
        return self.get(name), key

    def remove(self, name: str) -> App:
        """刪掉程式的設定與金鑰。它存過的檔案不動。"""
        app = self.get(name)
        self.db.connection().execute("DELETE FROM apps WHERE id = ?", (app.id,))
        return app

    def authenticate(self, key: str | None) -> App | None:
        """金鑰對得上、而且沒有停用，就回傳那個程式；否則 None。"""
        if not key or not key.startswith(KEY_PREFIX) or len(key) > 200:
            return None
        row = self.db.connection().execute("SELECT * FROM apps WHERE key_hash = ?", (hash_key(key),)).fetchone()
        if row is None or row["disabled_at"] is not None:
            return None
        return _app(row)

    def touch(self, app: App, client: str | None) -> None:
        """記下程式最後上線的時間與它的用戶端版本（User-Agent）。"""
        now = self._clock()
        client = (client or "").strip()[:200] or None
        with self._lock:
            last = self._touched.get(app.id)
            if last is not None and now - last[0] < TOUCH_INTERVAL and last[1] == client:
                return
            self._touched[app.id] = (now, client)
        self.db.connection().execute(
            "UPDATE apps SET last_seen_at = ?, last_client = ? WHERE id = ?", (to_iso(now), client, app.id)
        )


def _check_quota(value: object) -> int:
    try:
        return rules.validate_link_quota(value)
    except ValueError as exc:
        raise AppError(str(exc)) from None


def _new_key() -> str:
    return KEY_PREFIX + secrets.token_urlsafe(32)


def _app(row: sqlite3.Row) -> App:
    return App(
        id=row["id"],
        name=row["name"],
        root=split_path(row["root"]),
        key_hint=row["key_hint"],
        created_at=row["created_at"],
        disabled_at=row["disabled_at"],
        last_seen_at=row["last_seen_at"],
        last_client=row["last_client"],
        public_at=row["public_at"],
        quota_bytes=row["quota_bytes"],
    )
