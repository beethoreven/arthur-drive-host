"""誰可以碰哪些檔案：擁有者、被分享的人、公開連結。

網頁入口的每一條路由都經過 Access.authorize（同一個函式）：
- 擁有者（設定裡的 Google 帳號）看得到、改得了全部，另外可以建資料夾、改名、移動。
- 被分享的人只能從「某一筆分享＋底下的相對路徑」定址，寫不出分享範圍以外的路徑，
  連上層資料夾的名字都看不到。權限往下繼承；同一個人有好幾筆分享涵蓋同一個位置時取最高的。
- 公開連結只能讀。
- 權限每個請求都現查資料庫：在阿舍雲管理收回分享、停用連結或停用整個人，下一個請求就被拒絕。

分享與公開連結記的是「路徑＋當時那個項目的身分」。路徑上的東西不見了、或換成另一個，
就自動停用並在阿舍雲管理標出來，不會默默套到後來新建的同名資料夾上：
- 資料夾：嚴格比對檔案編號（NTFS 的檔案編號；資料夾改名、搬動都不變，刪掉再建同名的就不同）。
- 單一檔案：只要那個位置還是一個檔案就算。實測（NTFS）：暫存檔＋os.replace（阿舍雲自己的覆蓋也是）、
  暫存檔＋ReplaceFileW（Office 一類）、刪舊檔再改名，三種常見的存檔方式都會換掉檔案編號；
  嚴格比對的話，對方每存一次檔分享就失效。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import secrets
import sqlite3
from collections.abc import Callable, Sequence

from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import DataRoot, PathError, Resolved, join_path, path_key, split_path
from arthur_drive_host.db import Database, Events
from arthur_drive_host.settings import Settings
from arthur_drive_host.storage import BadRequest, Forbidden, Listener, NotFound
from arthur_drive_host.timeutil import from_iso, to_iso, utcnow

READ, WRITE, DELETE, MANAGE = "read", "write", "delete", "manage"
"""動作：讀（清單、預覽、下載）、寫（上傳新檔、覆蓋）、刪除、整理（建資料夾、改名、移動，只有擁有者）。"""

OWNER_SPACE = "drive"
LINK_SPACE = "link"
SHARE_SPACE_PREFIX = "s"

MISSING, REPLACED, DELETED = "missing", "replaced", "deleted"
REASON_NAMES = {MISSING: "項目不見了", REPLACED: "換成了另一個項目", DELETED: "經過阿舍雲刪除"}


class NoAccess(Forbidden):
    """登入了，但沒有被授權（或分享已收回）。訊息刻意不透露那個位置存不存在。"""

    code = "no_access"


def item_id(target: Resolved) -> str:
    """項目的身分：磁碟區序號＋檔案編號。"""
    assert target.stat is not None
    return f"{target.stat.st_dev:x}-{target.stat.st_ino:x}"


def check_item(root: DataRoot, segments: Sequence[str], kind: str, recorded_id: str) -> str | None:
    """分享或連結指的項目還在不在、是不是同一個。對得上回 None，否則回停用的原因。"""
    try:
        target = root.resolve(segments)
    except PathError:
        return REPLACED  # 例如路徑上換成了連結、或中間一段變成檔案
    if not target.exists:
        return MISSING
    if kind == "dir":
        return None if target.is_dir and item_id(target) == recorded_id else REPLACED
    return None if target.is_file else REPLACED


def _under(segments: Sequence[str], base: Sequence[str]) -> bool:
    """segments 是不是 base 本身或在它底下（不分大小寫）。"""
    return len(segments) >= len(base) and path_key(segments[: len(base)]) == path_key(base)


# ---------------------------------------------------------------- 分享


@dataclasses.dataclass(frozen=True)
class Share:
    id: int
    path: str
    kind: str
    item_id: str
    email: str
    role: str
    created_at: str
    disabled_at: str | None
    disabled_reason: str | None

    @property
    def segments(self) -> tuple[str, ...]:
        return split_path(self.path)

    @property
    def active(self) -> bool:
        return self.disabled_at is None

    @property
    def name(self) -> str:
        return self.segments[-1] if self.segments else "雲端硬碟"

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "path": self.path,
            "name": self.name,
            "kind": self.kind,
            "email": self.email,
            "role": self.role,
            "created_at": self.created_at,
            "active": self.active,
            "disabled_at": self.disabled_at,
            "disabled_reason": self.disabled_reason,
        }


@dataclasses.dataclass(frozen=True)
class Link:
    id: int
    code: str
    path: str
    kind: str
    item_id: str
    created_at: str
    expires_at: str | None
    disabled_at: str | None
    disabled_reason: str | None
    last_opened_at: str | None

    @property
    def segments(self) -> tuple[str, ...]:
        return split_path(self.path)

    @property
    def name(self) -> str:
        return self.segments[-1] if self.segments else "雲端硬碟"

    def expired(self, now: dt.datetime) -> bool:
        expires = from_iso(self.expires_at)
        return expires is not None and now >= expires

    def usable(self, now: dt.datetime) -> bool:
        return self.disabled_at is None and not self.expired(now)

    def to_dict(self, now: dt.datetime) -> dict[str, object]:
        return {
            "id": self.id,
            "code": self.code,
            "path": self.path,
            "name": self.name,
            "kind": self.kind,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "expired": self.expired(now),
            "active": self.usable(now),
            "disabled_at": self.disabled_at,
            "disabled_reason": self.disabled_reason,
            "last_opened_at": self.last_opened_at,
        }


class _Items(Listener):
    """分享與公開連結共用的部分：記下項目的身分、比對、跟著改名與移動。"""

    table = ""

    def __init__(self, db: Database, root: DataRoot, events: Events, *, clock: Callable[[], dt.datetime] = utcnow):
        self.db = db
        self.root = root
        self.events = events
        self._clock = clock

    def _capture(self, segments: Sequence[str]) -> tuple[str, str]:
        target = self.root.resolve(segments)
        if not target.exists:
            raise NotFound(f"找不到：{target.display or '/'}")
        if not (target.is_dir or target.is_file):
            raise BadRequest("只能分享檔案或資料夾")
        return ("dir" if target.is_dir else "file"), item_id(target)

    def _rows(self, where: str = "", params: Sequence[object] = ()) -> list[sqlite3.Row]:
        return self.db.connection().execute(f"SELECT * FROM {self.table} {where} ORDER BY id", tuple(params)).fetchall()

    def _verify(self, row: sqlite3.Row) -> sqlite3.Row:
        """還在使用中的那一筆對不上項目了，就停用並寫進紀錄。回傳最新的那一列。"""
        if row["disabled_at"] is not None:
            return row
        reason = check_item(self.root, split_path(row["path"]), row["kind"], row["item_id"])
        if reason is None:
            return row
        now = to_iso(self._clock())
        cursor = self.db.connection().execute(
            f"UPDATE {self.table} SET disabled_at = ?, disabled_reason = ? WHERE id = ? AND disabled_at IS NULL",
            (now, reason, row["id"]),
        )
        if cursor.rowcount:
            self.events.record("system", f"{self.table[:-1]}_disabled", row["path"], id=row["id"], reason=reason)
        return self._row(row["id"]) or row

    def _row(self, row_id: int) -> sqlite3.Row | None:
        return self.db.connection().execute(f"SELECT * FROM {self.table} WHERE id = ?", (row_id,)).fetchone()

    def _require(self, row_id: int) -> sqlite3.Row:
        row = self._row(row_id)
        if row is None:
            raise NotFound(f"沒有編號 {row_id} 的{self.label}")
        return row

    def reapply(self, row_id: int, *, actor: str) -> None:
        """重新套用到現在那個位置上的項目（記下新的身分）並啟用。"""
        row = self._require(row_id)
        kind, identity = self._capture(split_path(row["path"]))
        self.db.connection().execute(
            f"UPDATE {self.table} SET kind = ?, item_id = ?, disabled_at = NULL, disabled_reason = NULL WHERE id = ?",
            (kind, identity, row_id),
        )
        self.events.record(actor, f"{self.table[:-1]}_reapply", row["path"], id=row_id)

    # ------------------------------------------------------------ 經過阿舍雲的改名、移動、刪除、救回

    def moved(self, old: tuple[str, ...], new: tuple[str, ...]) -> None:
        for row in self._rows():
            segments = split_path(row["path"])
            if _under(segments, old):
                path = join_path(new + segments[len(old) :])
                self.db.connection().execute(
                    f"UPDATE {self.table} SET path = ?, path_key = ? WHERE id = ?",
                    (path, path_key(split_path(path)), row["id"]),
                )

    def deleted(self, segments: tuple[str, ...]) -> None:
        now = to_iso(self._clock())
        for row in self._rows("WHERE disabled_at IS NULL"):
            if _under(split_path(row["path"]), segments):
                self.db.connection().execute(
                    f"UPDATE {self.table} SET disabled_at = ?, disabled_reason = ? WHERE id = ?",
                    (now, DELETED, row["id"]),
                )

    def restored(self, segments: tuple[str, ...]) -> None:
        """從垃圾桶救回原本的位置：因為「經過阿舍雲刪除」而停用的，身分對得上就恢復。"""
        for row in self._rows("WHERE disabled_reason = ?", (DELETED,)):
            item = split_path(row["path"])
            if _under(item, segments) and check_item(self.root, item, row["kind"], row["item_id"]) is None:
                self.db.connection().execute(
                    f"UPDATE {self.table} SET disabled_at = NULL, disabled_reason = NULL WHERE id = ?", (row["id"],)
                )

    label = ""


class Shares(_Items):
    table = "shares"
    label = "分享"

    def create(self, segments: Sequence[str], email: str, role: str, *, actor: str) -> Share:
        """把 segments 開給 email。同一個人對同一個項目已經有分享時，改成新的權限並重新套用。"""
        email = rules.validate_email(email)
        role = rules.validate_role(role)
        segments = tuple(segments)
        kind, identity = self._capture(segments)
        path = join_path(segments)
        now = to_iso(self._clock())
        self.db.connection().execute(
            "INSERT INTO shares(path, path_key, kind, item_id, email, role, created_at) VALUES(?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(path_key, email) DO UPDATE SET path = excluded.path, kind = excluded.kind, "
            "item_id = excluded.item_id, role = excluded.role, disabled_at = NULL, disabled_reason = NULL",
            (path, path_key(segments), kind, identity, email, role, now),
        )
        row = self.db.connection().execute(
            "SELECT * FROM shares WHERE path_key = ? AND email = ?", (path_key(segments), email)
        ).fetchone()
        self.events.record(actor, "share_add", path, email=email, role=role)
        return _share(row)

    def get(self, share_id: int) -> Share:
        return _share(self._verify(self._require(share_id)))

    def list(self, *, email: str | None = None) -> list[Share]:
        """全部（含已停用的）。還在使用中的會先比對一次項目，對不上的在這裡就停用。"""
        rows = self._rows("WHERE email = ?", (email,)) if email else self._rows()
        return [_share(self._verify(row)) for row in rows]

    def active_for(self, email: str) -> list[Share]:
        rows = self._rows("WHERE email = ? AND disabled_at IS NULL", (email,))
        shares = [_share(self._verify(row)) for row in rows]
        return [share for share in shares if share.active]

    def set_role(self, share_id: int, role: str, *, actor: str) -> Share:
        role = rules.validate_role(role)
        row = self._require(share_id)
        self.db.connection().execute("UPDATE shares SET role = ? WHERE id = ?", (role, share_id))
        self.events.record(actor, "share_role", row["path"], id=share_id, email=row["email"], role=role)
        return self.get(share_id)

    def remove(self, share_id: int, *, actor: str) -> Share:
        row = self._require(share_id)
        self.db.connection().execute("DELETE FROM shares WHERE id = ?", (share_id,))
        self.events.record(actor, "share_remove", row["path"], id=share_id, email=row["email"])
        return _share(row)

    def counts_by_path(self) -> dict[str, int]:
        """每個項目（path_key）有幾筆使用中的分享。檔案頁用來標出分享狀態。"""
        rows = self.db.connection().execute(
            "SELECT path_key, COUNT(*) AS n FROM shares WHERE disabled_at IS NULL GROUP BY path_key"
        )
        return {row["path_key"]: int(row["n"]) for row in rows}


class Links(_Items):
    table = "links"
    label = "公開連結"

    def create(self, segments: Sequence[str], *, expires_at: dt.datetime | None, actor: str) -> Link:
        """建立公開連結。隨機碼 256 位元，放在網址的 # 後面（不會送到 GitHub）。"""
        segments = tuple(segments)
        kind, identity = self._capture(segments)
        now = self._clock()
        if expires_at is not None and expires_at <= now:
            raise BadRequest("到期時間要在現在之後")
        code = secrets.token_urlsafe(32)
        path = join_path(segments)
        cursor = self.db.connection().execute(
            "INSERT INTO links(code, path, path_key, kind, item_id, created_at, expires_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (code, path, path_key(segments), kind, identity, to_iso(now), to_iso(expires_at)),
        )
        self.events.record(actor, "link_add", path, id=cursor.lastrowid, expires_at=to_iso(expires_at))
        return self.get(int(cursor.lastrowid))

    def get(self, link_id: int) -> Link:
        return _link(self._verify(self._require(link_id)))

    def list(self) -> list[Link]:
        return [_link(self._verify(row)) for row in self._rows()]

    def by_code(self, code: str) -> Link | None:
        """拿隨機碼找連結：停用、到期、項目對不上的都回 None。"""
        if not code or len(code) > 100:
            return None
        row = self.db.connection().execute("SELECT * FROM links WHERE code = ?", (code,)).fetchone()
        if row is None:
            return None
        link = _link(self._verify(row))
        return link if link.usable(self._clock()) else None

    def set_enabled(self, link_id: int, enabled: bool, *, actor: str) -> Link:
        row = self._require(link_id)
        if enabled:
            self.reapply(link_id, actor=actor)
        else:
            self.db.connection().execute(
                "UPDATE links SET disabled_at = ?, disabled_reason = 'manual' WHERE id = ?",
                (to_iso(self._clock()), link_id),
            )
            self.events.record(actor, "link_disable", row["path"], id=link_id)
        return self.get(link_id)

    def set_expiry(self, link_id: int, expires_at: dt.datetime | None, *, actor: str) -> Link:
        row = self._require(link_id)
        if expires_at is not None and expires_at <= self._clock():
            raise BadRequest("到期時間要在現在之後")
        self.db.connection().execute("UPDATE links SET expires_at = ? WHERE id = ?", (to_iso(expires_at), link_id))
        self.events.record(actor, "link_expiry", row["path"], id=link_id, expires_at=to_iso(expires_at))
        return self.get(link_id)

    def remove(self, link_id: int, *, actor: str) -> None:
        row = self._require(link_id)
        self.db.connection().execute("DELETE FROM links WHERE id = ?", (link_id,))
        self.events.record(actor, "link_remove", row["path"], id=link_id)

    def opened(self, link: Link) -> None:
        """記下最後一次被打開的時間（最多每分鐘寫一次）。"""
        now = self._clock()
        last = from_iso(link.last_opened_at)
        if last is None or now - last >= rules.LINK_OPEN_TOUCH:
            self.db.connection().execute("UPDATE links SET last_opened_at = ? WHERE id = ?", (to_iso(now), link.id))

    def counts_by_path(self) -> dict[str, int]:
        now = to_iso(self._clock())
        rows = self.db.connection().execute(
            "SELECT path_key, COUNT(*) AS n FROM links WHERE disabled_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?) GROUP BY path_key",
            (now,),
        )
        return {row["path_key"]: int(row["n"]) for row in rows}


def _share(row: sqlite3.Row) -> Share:
    return Share(
        id=row["id"],
        path=row["path"],
        kind=row["kind"],
        item_id=row["item_id"],
        email=row["email"],
        role=row["role"],
        created_at=row["created_at"],
        disabled_at=row["disabled_at"],
        disabled_reason=row["disabled_reason"],
    )


def _link(row: sqlite3.Row) -> Link:
    return Link(
        id=row["id"],
        code=row["code"],
        path=row["path"],
        kind=row["kind"],
        item_id=row["item_id"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        disabled_at=row["disabled_at"],
        disabled_reason=row["disabled_reason"],
        last_opened_at=row["last_opened_at"],
    )


# ---------------------------------------------------------------- 人員


class People:
    """用 Google 帳號登入網頁的人。停用的人：登入、已經登入的裝置、他的分享全部失效。"""

    def __init__(self, db: Database, *, clock: Callable[[], dt.datetime] = utcnow) -> None:
        self.db = db
        self._clock = clock

    def logged_in(self, email: str, name: str | None) -> None:
        now = to_iso(self._clock())
        self.db.connection().execute(
            "INSERT INTO people(email, name, created_at, last_login_at) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET name = COALESCE(excluded.name, people.name), "
            "last_login_at = excluded.last_login_at",
            (email, (name or "")[:200] or None, now, now),
        )

    def disabled(self, email: str) -> bool:
        row = self.db.connection().execute("SELECT disabled_at FROM people WHERE email = ?", (email,)).fetchone()
        return row is not None and row["disabled_at"] is not None

    def set_disabled(self, email: str, disabled: bool) -> None:
        email = rules.validate_email(email)
        now = to_iso(self._clock())
        self.db.connection().execute(
            "INSERT INTO people(email, created_at, disabled_at) VALUES(?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET disabled_at = excluded.disabled_at",
            (email, now, now if disabled else None),
        )

    def rows(self) -> dict[str, sqlite3.Row]:
        return {row["email"]: row for row in self.db.connection().execute("SELECT * FROM people")}


# ---------------------------------------------------------------- 身分與授權


@dataclasses.dataclass(frozen=True)
class Principal:
    """一個請求是誰發的。kind：owner、user（被分享的人）、link（公開連結）。"""

    kind: str
    email: str | None = None
    name: str | None = None
    link: Link | None = None
    session_id: int | None = None

    @property
    def actor(self) -> str:
        """寫進活動紀錄的身分。"""
        if self.kind == "link" and self.link is not None:
            return f"link:{self.link.id}"
        return f"web:{self.email}"


@dataclasses.dataclass(frozen=True)
class Grant:
    """一次授權的結果：要動的位置（雲端資料夾裡的完整路徑）、空間的起點、這個位置上的權限。"""

    segments: tuple[str, ...]
    base: tuple[str, ...]
    role: str
    kind: str
    """空間的起點是資料夾（dir）還是單一檔案（file）。"""

    @property
    def relative(self) -> tuple[str, ...]:
        return self.segments[len(self.base) :]


class Access:
    def __init__(self, settings: Settings, shares: Shares, links: Links, people: People) -> None:
        self.settings = settings
        self.shares = shares
        self.links = links
        self.people = people

    def user_principal(self, email: str, *, name: str | None = None, session_id: int | None = None) -> Principal:
        kind = "owner" if email == self.settings.owner_email else "user"
        return Principal(kind, email=email, name=name, session_id=session_id)

    def has_any_access(self, email: str) -> bool:
        if email == self.settings.owner_email:
            return True
        return not self.people.disabled(email) and bool(self.shares.active_for(email))

    def spaces(self, principal: Principal) -> list[dict[str, object]]:
        """這個人看得到的起點：擁有者是整個雲端硬碟；被分享的人是每一筆分享（只給名稱，不給上層路徑）。"""
        if principal.kind == "owner":
            return [{"id": OWNER_SPACE, "name": "我的雲端硬碟", "kind": "dir", "role": rules.OWNER}]
        if principal.kind != "user" or principal.email is None or self.people.disabled(principal.email):
            return []
        shares = self.shares.active_for(principal.email)
        return [
            {
                "id": f"{SHARE_SPACE_PREFIX}{share.id}",
                "name": share.name,
                "kind": share.kind,
                "role": self._user_role(shares, share.segments),
            }
            for share in shares
        ]

    def authorize(self, principal: Principal, space: str, relative: Sequence[str], action: str) -> Grant:
        """所有網頁路由共用的關卡。通過回傳 Grant，不通過丟 NoAccess（或 Forbidden）。"""
        relative = tuple(relative)
        base, kind, role = self._space(principal, space)
        segments = base + relative
        if relative and kind == "file":
            raise NoAccess("沒有權限")  # 單一檔案的分享底下沒有東西
        if principal.kind == "user":
            assert principal.email is not None
            role = self._user_role(self.shares.active_for(principal.email), segments)
        needed = {READ: rules.VIEWER, WRITE: rules.EDITOR, DELETE: rules.EDITOR, MANAGE: rules.OWNER}[action]
        if not rules.role_allows(role, needed):
            raise NoAccess("沒有權限" if action == READ else f"你的權限是「{rules.ROLE_NAMES.get(role or '', '無')}」，不能這樣做")
        if action == DELETE and not relative:
            raise Forbidden("不能刪除分享或連結的起點本身")
        if action == WRITE and kind == "dir" and not relative:
            raise BadRequest("要指定檔案的位置")
        return Grant(segments=segments, base=base, role=role or rules.VIEWER, kind=kind)

    def _space(self, principal: Principal, space: str) -> tuple[tuple[str, ...], str, str | None]:
        if principal.kind == "owner":
            if space != OWNER_SPACE:
                raise NoAccess("沒有權限")
            return (), "dir", rules.OWNER
        if principal.kind == "link":
            link = principal.link
            if space != LINK_SPACE or link is None:
                raise NoAccess("沒有權限")
            return link.segments, link.kind, rules.VIEWER
        if principal.kind == "user" and principal.email and space.startswith(SHARE_SPACE_PREFIX):
            if self.people.disabled(principal.email):
                raise NoAccess("你的帳號已被停用")
            try:
                share_id = int(space[len(SHARE_SPACE_PREFIX) :])
            except ValueError:
                raise NoAccess("沒有權限") from None
            for share in self.shares.active_for(principal.email):
                if share.id == share_id:
                    return share.segments, share.kind, share.role
        raise NoAccess("沒有權限（分享可能已被收回）")

    @staticmethod
    def _user_role(shares: Sequence[Share], segments: Sequence[str]) -> str | None:
        role = None
        for share in shares:
            if _under(segments, share.segments):
                role = rules.higher_role(role, share.role)
        return role
