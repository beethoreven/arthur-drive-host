"""誰可以碰哪些檔案：擁有者、被分享的人、連結（公開、不公開）。

網頁入口的每一條路由都經過 Access.authorize（同一個函式）：
- 擁有者（設定裡的 Google 帳號）看得到、改得了全部，另外可以建資料夾、改名、移動。
- 被分享的人只能從「某一筆分享＋底下的相對路徑」定址，寫不出分享範圍以外的路徑，
  連上層資料夾的名字都看不到。權限往下繼承；同一個人有好幾筆分享涵蓋同一個位置時取最高的。
- 連結分兩種：公開（拿到連結就能看，不用登入，一定只能檢視、下載）與不公開（拿到連結、而且用任何 Google
  帳號登入才能看）。不公開的資料夾連結可以設成「編輯」（上傳、覆蓋、刪除），這時一定要有資料夾的上限，
  算法見 folder_quota.py。經由連結的人跟被分享的人一樣不能改名、移動、建資料夾。沒有連結的人登入了也看不到；
  被分享的人經由連結進來時，取分享與連結兩者較高的權限。
- 權限每個請求都現查資料庫：在阿舍雲管理收回分享、停用連結或停用整個人，下一個請求就被拒絕。

分享、連結與網址代號（items）記的是「路徑＋那個項目的身分（磁碟區序號＋檔案編號）」，每次用到時照 follow 找：
1. 那個位置上還是同一個：資料夾要編號一樣；單一檔案只要還是一個檔案就算，並把記下的編號更新成現在的。
   實測（NTFS）：暫存檔＋os.replace（阿舍雲自己的覆蓋也是）、暫存檔＋ReplaceFileW（Office 一類）、
   刪舊檔再改名，三種常見的存檔方式都會換掉檔案編號，嚴格比對的話對方每存一次檔分享就失效。
2. 不然用記下的編號找它現在在哪裡（identity.locate）：在檔案總管改名、搬到雲端資料夾裡別的地方，
   路徑跟著改（資料夾底下記的也一起改），並寫一筆紀錄。
3. 都找不到（刪掉、搬出雲端資料夾、丟進資源回收筒或阿舍雲的垃圾桶）：分享與連結停用，網址代號回「找不到」。
不會默默套到後來新建的同名資料夾上。限制：服務沒在跑時，同一個檔案先存檔又改名，記下的編號已經舊了，找不到；
兩個檔案互換名稱時，單一檔案的分享留在原本的名字上（存檔軟體也會「改名、寫新檔、刪舊檔」，所以位置上還是
檔案時一律當成同一個，不去追舊的編號）。
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import secrets
import sqlite3
import logging
import os
import stat
import threading
from collections.abc import Callable, Iterator, Sequence

from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import DataRoot, PathError, Resolved, is_link, join_path, path_key, split_path
from arthur_drive_host.db import Database, Events, link_code_hash, next_counter
from arthur_drive_host.identity import locate
from arthur_drive_host.protect import protect, unprotect
from arthur_drive_host.settings import Settings
from arthur_drive_host.storage import BadRequest, Forbidden, Listener, NotFound
from arthur_drive_host.timeutil import from_iso, to_iso, utcnow

log = logging.getLogger(__name__)

READ, WRITE, DELETE, MANAGE = "read", "write", "delete", "manage"
"""動作：讀（清單、預覽、下載）、寫（上傳新檔、覆蓋）、刪除、整理（建資料夾、改名、移動；可以編輯的人就能做，起點本身不能動）。"""

OWNER_SPACE = "drive"
OWNER_SPACE_NAME = "阿舍雲端硬碟"  # 擁有者那個起點的名稱（大家用的都是擁有者的雲端，不叫「我的」）
LINK_SPACE = "link"
SHARE_SPACE_PREFIX = "s"

MISSING, REPLACED, DELETED, MANUAL = "missing", "replaced", "deleted", "manual"
GONE_PREFIX = "deleted:"
"""網址代號（items）指的檔案經過阿舍雲刪掉時，item_id 前面加這個（後面留著原本的編號）：之後同一個位置上
放了另一份同名檔案，舊網址不會打開它；從垃圾桶救回的是原本那一份（編號對得上）時拿掉，舊網址又能用。
檔案平常是照位置認的（存檔軟體多半換成新的檔案、編號會變），只有刪除這件事要記下來（tells_check 2026-12-18）。"""
REASON_NAMES = {MISSING: "項目不見了", REPLACED: "換成了另一個項目", DELETED: "經過阿舍雲刪除"}


class NoAccess(Forbidden):
    """登入了，但沒有被授權（或分享已收回）。訊息刻意不透露那個位置存不存在。"""

    code = "no_access"


class ItemNotFound(NotFound):
    """網址代號打不開：不存在、不見了、在垃圾桶、沒有權限，一律同一句話，不透露是哪一種。"""

    code = "item_not_found"


ITEM_NOT_FOUND_MESSAGE = "找不到這個項目，或你目前登入的帳號沒有權限"


class ShareRoot(Forbidden):
    """分享或連結的起點本身不能刪除、改名或搬走（只能動它底下的東西）。"""

    code = "share_root"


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


def same_item_at(path: str, kind: str, recorded_id: str) -> bool:
    """磁碟上 path 那個東西是不是記下的那一個（種類＋編號都要對）。救回時用：救回只會把原本那一份搬回來，
    同一個位置上後來放的另一份同名檔案不算（tells_check 2026-12-18：舊的單檔分享會套到另一份內容上）。"""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if is_link(st):
        return False
    is_kind = stat.S_ISDIR(st.st_mode) if kind == "dir" else stat.S_ISREG(st.st_mode)
    return is_kind and f"{st.st_dev:x}-{st.st_ino:x}" == recorded_id


def follow(
    root: DataRoot, segments: Sequence[str], kind: str, recorded_id: str
) -> tuple[tuple[str, ...] | None, str | None, str | None]:
    """這一筆記的項目現在在哪裡。回傳 (位置, 現在的身分, None)，找不到回 (None, None, 原因)。"""
    segments = tuple(segments)
    if recorded_id.startswith(GONE_PREFIX):
        return None, None, MISSING  # 經過阿舍雲刪掉了（見 GONE_PREFIX）
    try:
        target: Resolved | None = root.resolve(segments)
    except PathError:
        target = None  # 例如路徑上換成了連結、或中間一段變成檔案
    if target is not None and target.exists:
        if kind == "file" and target.is_file:
            return segments, item_id(target), None
        if kind == "dir" and target.is_dir and item_id(target) == recorded_id:
            return segments, recorded_id, None
    found = locate(root, recorded_id)
    if found is not None and path_key(found) != path_key(segments) and _is_kind(root, found, kind):
        return found, recorded_id, None
    return None, None, (MISSING if target is None or not target.exists else REPLACED)


def _is_kind(root: DataRoot, segments: Sequence[str], kind: str) -> bool:
    try:
        target = root.resolve(segments)
    except PathError:
        return False
    return target.is_dir if kind == "dir" else target.is_file


TRACKED_TABLES = ("shares", "links", "items")
"""記著項目位置的資料表：改名、搬移時一起改。"""


@contextlib.contextmanager
def _write(db: Database) -> Iterator[sqlite3.Connection]:
    """寫入的交易；呼叫的人已經在交易裡時就併進那個交易。"""
    conn = db.connection()
    if conn.in_transaction:
        yield conn
        return
    with db.transaction() as conn:
        yield conn


def _still_there(root: DataRoot, segments: Sequence[str], kind: str, recorded_id: str) -> bool:
    """這一筆記的項目還在記下的位置上（資料夾要編號一樣；檔案只要還是一個檔案，經過阿舍雲刪掉的不算）。"""
    if recorded_id.startswith(GONE_PREFIX):
        return False
    try:
        target = root.resolve(segments)
    except PathError:
        return False
    if not target.exists:
        return False
    if kind == "file":
        return target.is_file
    return target.is_dir and item_id(target) == recorded_id


def _relocate(
    conn: sqlite3.Connection, events: Events, old: tuple[str, ...], new: tuple[str, ...], *, reason: str,
    clock: Callable[[], dt.datetime] = utcnow, root: DataRoot | None = None,
) -> None:
    """old（含底下）改到 new：三張表一起改。要在交易裡呼叫。分享與連結各記一筆（reason：explorer＝在檔案總管、
    aside：經過阿舍雲，經過阿舍雲的那一次本身已經有紀錄，這裡不另外記）。

    給了 root（照編號找到、事後才跟上的那種）時，底下各筆先看自己的項目是不是還在原位：在的就不搬（old 之後
    又建了同名的新資料夾，新資料夾裡的分享、連結、代號留在原地）。

    同一個人在新位置上已經有一筆分享（唯一的鍵是位置＋信箱）：那一筆已經停用的話，它指的項目早就不在那裡了，
    刪掉；還在使用中的（兩筆指到同一個位置），搬過來的這一筆停用。"""
    key = path_key(old)
    for table in TRACKED_TABLES:
        id_column = "code" if table == "items" else "id"
        rows = conn.execute(
            f"SELECT * FROM {table} WHERE path_key = ? OR substr(path_key, 1, ?) = ?",
            (key, len(key) + 1, key + "/"),
        ).fetchall()
        for row in rows:
            segments = split_path(row["path"])
            if root is not None and len(segments) > len(old) and _still_there(root, segments, row["kind"], row["item_id"]):
                continue  # 底下這一筆的項目還在原位（例如原位置又建了同名的新資料夾，這是新資料夾裡的）：不跟著搬
            moved = tuple(new) + segments[len(old) :]
            path, moved_key = join_path(moved), path_key(moved)
            if path == row["path"]:
                continue
            if table == "shares":
                blocker = conn.execute(
                    "SELECT id, disabled_at FROM shares WHERE path_key = ? AND email = ? AND id != ?",
                    (moved_key, row["email"], row["id"]),
                ).fetchone()
                if blocker is not None:
                    if blocker["disabled_at"] is not None:
                        conn.execute("DELETE FROM shares WHERE id = ?", (blocker["id"],))
                    elif row["disabled_at"] is None:
                        conn.execute(
                            "UPDATE shares SET disabled_at = ?, disabled_reason = ? WHERE id = ?",
                            (to_iso(clock()), REPLACED, row["id"]),
                        )
                        events.record("system", "share_disabled", row["path"], id=row["id"], reason=REPLACED)
                        continue
                    else:
                        continue
            conn.execute(
                f"UPDATE {table} SET path = ?, path_key = ? WHERE {id_column} = ?", (path, moved_key, row[id_column])
            )
            if table != "items" and reason == "explorer" and row["disabled_at"] is None:
                events.record("explorer", f"{table[:-1]}_followed", path, id=row["id"], **{"from": row["path"]})


def follow_explorer_change(
    db: Database, root: DataRoot, events: Events, action: str, old: tuple[str, ...], new: tuple[str, ...],
    *, clock: Callable[[], dt.datetime] = utcnow,
) -> None:
    """監看看到檔案總管的改名或搬移（old → new）：把三張表裡記在 old（含底下）的改到 new。

    監看只是提示，真正的依據是磁碟上現在的樣子：
    - 只改大小寫：照改（路徑的鍵一樣，只是記下的大小寫）。
    - 改名（同一個資料夾裡，系統給的是成對的改名事件）：old 已經沒有東西、new 有東西才改。存檔軟體的
      「原檔改名成暫存→寫新檔→刪暫存」整理時原位置又有檔案了，就不會跟去暫存檔。
    - 搬移（整理時從「同名的一刪一增」猜的）：記在 old 的那一筆的編號要跟 new 現在的一樣才改。
    其他情況留給用到時的 follow（用編號找）。"""
    if path_key(old) == path_key(new):
        if old != new:
            with _write(db) as conn:
                _relocate(conn, events, old, new, reason="aside", clock=clock)
        return
    try:
        if root.resolve(old).exists:
            return
        target = root.resolve(new)
    except PathError:
        return
    if not target.exists:
        return
    if action == "move":
        current = item_id(target)
        conn = db.connection()
        key = path_key(old)
        recorded = [
            row["item_id"]
            for table in TRACKED_TABLES
            for row in conn.execute(f"SELECT item_id FROM {table} WHERE path_key = ?", (key,)).fetchall()
        ]
        if current not in recorded:
            return
    with _write(db) as conn:
        _relocate(conn, events, old, new, reason="explorer", clock=clock)


def refresh_file_ids(db: Database, root: DataRoot, segments: tuple[str, ...]) -> None:
    """監看看到檔案存檔（modify／add）：記在這個位置、種類是檔案的網址代號，把編號更新成現在的。存檔軟體多半
    換成新的檔案，不更新的話之後在檔案總管搬到別的資料夾，就照編號找不到了。分享與連結由 verify_all 更新。"""
    try:
        target = root.resolve(segments)
    except PathError:
        return
    if not target.exists or not target.is_file:
        return
    db.connection().execute(
        "UPDATE items SET item_id = ? WHERE path_key = ? AND kind = 'file' AND item_id != ? AND item_id NOT LIKE ?",
        (item_id(target), path_key(segments), item_id(target), GONE_PREFIX + "%"),
    )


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
    group_id: int | None = None
    """同一個項目、同一個權限的分享是一組（一條網址），每個人仍是一列（個別收回、個別停用）。"""

    @property
    def segments(self) -> tuple[str, ...]:
        return split_path(self.path)

    @property
    def active(self) -> bool:
        return self.disabled_at is None

    @property
    def name(self) -> str:
        return self.segments[-1] if self.segments else "雲端硬碟"

    @property
    def space(self) -> str:
        """網頁用的空間編號：同一組的成員共用（#space=s<組的編號>）。"""
        return f"{SHARE_SPACE_PREFIX}{self.group_id if self.group_id is not None else self.id}"

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "group_id": self.group_id,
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
    code: str | None  # 解不開（例如在別台電腦還原了備份）時是 None：連結照樣能用，只是顯示不出網址
    path: str
    kind: str
    item_id: str
    created_at: str
    expires_at: str | None
    disabled_at: str | None
    disabled_reason: str | None
    last_opened_at: str | None
    role: str = rules.VIEWER
    quota_bytes: int | None = None
    access: str = rules.LINK_PUBLIC
    downgraded_at: str | None = None

    @property
    def segments(self) -> tuple[str, ...]:
        return split_path(self.path)

    @property
    def name(self) -> str:
        return self.segments[-1] if self.segments else "雲端硬碟"

    @property
    def editable(self) -> bool:
        return self.role == rules.EDITOR

    @property
    def signed_in(self) -> bool:
        """不公開：要用 Google 帳號登入才能經由這條連結看。"""
        return self.access == rules.LINK_SIGNED_IN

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
            "role": self.role,
            "quota_bytes": self.quota_bytes,
            "access": self.access,
            "downgraded_at": self.downgraded_at,
        }


class _Items(Listener):
    """分享與連結共用的部分：記下項目的身分、比對、跟著改名與移動。"""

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
        """還在使用中的那一筆照 follow 找項目：在原位就更新記下的編號（檔案存過檔）；在檔案總管改名、搬走了
        就跟著改路徑；找不到就停用並寫進紀錄。回傳最新的那一列。已經停用的不動（不自動救回來）。"""
        if row["disabled_at"] is not None:
            return row
        segments = split_path(row["path"])
        found, identity, reason = follow(self.root, segments, row["kind"], row["item_id"])
        if reason is None:
            assert found is not None
            if found == segments and identity == row["item_id"]:
                return row
            with _write(self.db) as conn:
                current = conn.execute(f"SELECT * FROM {self.table} WHERE id = ?", (row["id"],)).fetchone()
                if current is None or current["disabled_at"] is not None or current["path"] != row["path"]:
                    return current or row  # 別的執行緒已經處理過了
                if identity != row["item_id"]:
                    conn.execute(f"UPDATE {self.table} SET item_id = ? WHERE id = ?", (identity, row["id"]))
                if found != segments:
                    _relocate(conn, self.events, segments, found, reason="explorer", clock=self._clock, root=self.root)
            return self._row(row["id"]) or row
        now = to_iso(self._clock())
        cursor = self.db.connection().execute(
            f"UPDATE {self.table} SET disabled_at = ?, disabled_reason = ? WHERE id = ? AND disabled_at IS NULL",
            (now, reason, row["id"]),
        )
        if cursor.rowcount:
            self.events.record("system", f"{self.table[:-1]}_disabled", row["path"], id=row["id"], reason=reason)
        return self._row(row["id"]) or row

    def verify_all(self) -> None:
        """每一筆還在使用中的都照 follow 找一次（服務啟動時、檔案總管有改動時）。"""
        for row in self._rows("WHERE disabled_at IS NULL"):
            try:
                self._verify(row)
            except Exception:
                log.exception("比對%s %s 失敗", self.label, row["id"])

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
        """經過阿舍雲的改名、移動（紀錄由那一次自己記）。三張表一起改；分享與連結都會被通知，第二次就沒有要改的了。"""
        with _write(self.db) as conn:
            _relocate(conn, self.events, tuple(old), tuple(new), reason="aside", clock=self._clock)

    def deleted(self, segments: tuple[str, ...]) -> None:
        now = to_iso(self._clock())
        for row in self._rows("WHERE disabled_at IS NULL"):
            if _under(split_path(row["path"]), segments):
                self.db.connection().execute(
                    f"UPDATE {self.table} SET disabled_at = ?, disabled_reason = ? WHERE id = ?",
                    (now, DELETED, row["id"]),
                )

    def uploaded(self, segments: tuple[str, ...], size: int) -> None:
        """經過阿舍雲上傳了新的版本：覆蓋的檔案換了編號，使用中的檔案分享、連結記下新的編號。
        不更新的話，之後經過阿舍雲刪掉再救回，記的還是舊編號，就對不上而不恢復。"""
        try:
            target = self.root.resolve(segments)
        except PathError:
            return
        if not target.is_file:
            return
        self.db.connection().execute(
            f"UPDATE {self.table} SET item_id = ? WHERE path_key = ? AND kind = 'file' AND disabled_at IS NULL AND item_id != ?",
            (item_id(target), path_key(segments), item_id(target)),
        )

    def would_restore(self, segments: Sequence[str], source: str | None = None) -> int:
        """把垃圾桶裡的 source（磁碟上的位置）救回到 segments 時，會跟著恢復幾筆：因為「經過阿舍雲刪除」而停用、
        在 segments 底下、而且 source 裡對應的那一個就是它記下的項目（跟 restored 的判斷一樣，詢問的筆數才會對）。
        source 是 None 時只看位置（舊的呼叫方式）。"""
        segments = tuple(segments)
        count = 0
        for row in self._rows("WHERE disabled_reason = ?", (DELETED,)):
            item = split_path(row["path"])
            if not _under(item, segments):
                continue
            if source is not None and not same_item_at(
                os.path.join(source, *item[len(segments):]), row["kind"], row["item_id"]
            ):
                continue
            count += 1
        return count

    def keep_closed(self, segments: Sequence[str], *, actor: str) -> int:
        """救回時不要恢復：把 segments 底下「刪除而停用」的改成手動停用（之後要用再到阿舍雲管理重新啟用）。"""
        segments = tuple(segments)
        changed = 0
        for row in self._rows("WHERE disabled_reason = ?", (DELETED,)):
            if _under(split_path(row["path"]), segments):
                self.db.connection().execute(
                    f"UPDATE {self.table} SET disabled_reason = ? WHERE id = ?", (MANUAL, row["id"])
                )
                self.events.record(actor, f"{self.table[:-1]}_kept_closed", row["path"], id=row["id"])
                changed += 1
        return changed

    def restored(self, segments: tuple[str, ...]) -> None:
        """從垃圾桶救回原本的位置：因為「經過阿舍雲刪除」而停用的，身分對得上就恢復（檔案也要編號一樣：
        刪掉之後在同一個位置放了另一份同名檔案、再刪掉救回的，是另一份內容，不恢復）。"""
        for row in self._rows("WHERE disabled_reason = ?", (DELETED,)):
            item = split_path(row["path"])
            if not _under(item, segments):
                continue
            try:
                resolved = self.root.resolve(item)
            except PathError:
                continue
            if same_item_at(resolved.path, row["kind"], row["item_id"]):
                self.db.connection().execute(
                    f"UPDATE {self.table} SET disabled_at = NULL, disabled_reason = NULL WHERE id = ?", (row["id"],)
                )

    label = ""


class Shares(_Items):
    table = "shares"
    label = "分享"

    def _group_for(self, conn, key: str, role: str, identity: str, email: str) -> int:
        """這個項目、這個權限的那一組（同一個項目身分）；還沒有就開一組新的。"""
        row = conn.execute(
            "SELECT group_id FROM shares WHERE path_key = ? AND role = ? AND item_id = ? AND email != ? "
            "AND group_id IS NOT NULL ORDER BY disabled_at IS NOT NULL, id LIMIT 1",
            (key, role, identity, email),
        ).fetchone()
        return int(row["group_id"]) if row is not None else next_counter(conn, "share_group_id")

    @staticmethod
    def _drop_empty_quotas(conn) -> None:
        """一組沒有任何成員了（最後一個人被移除或改到別的權限），它的空間上限也刪掉，不留沒有對象的設定。
        之後再分享同一個項目會是新的一組、不設上限（要設再到阿舍雲管理設）。"""
        conn.execute(
            "DELETE FROM share_quotas WHERE group_id NOT IN (SELECT group_id FROM shares WHERE group_id IS NOT NULL)"
        )

    def create(self, segments: Sequence[str], email: str, role: str, *, actor: str) -> Share:
        """把 segments 開給 email，加進「這個項目、這個權限」那一組（沒有就開新的一組）。
        同一個人對同一個項目已經有分享時，改成新的權限（移到那個權限的組）並重新套用。"""
        email = rules.validate_email(email)
        role = rules.validate_role(role)
        segments = tuple(segments)
        kind, identity = self._capture(segments)
        path = join_path(segments)
        now = to_iso(self._clock())
        with self.db.transaction() as conn:
            group_id = self._group_for(conn, path_key(segments), role, identity, email)
            conn.execute(
                "INSERT INTO shares(path, path_key, kind, item_id, email, role, created_at, group_id) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(path_key, email) DO UPDATE SET path = excluded.path, kind = excluded.kind, "
                "item_id = excluded.item_id, role = excluded.role, group_id = excluded.group_id, "
                "disabled_at = NULL, disabled_reason = NULL",
                (path, path_key(segments), kind, identity, email, role, now, group_id),
            )
            self._drop_empty_quotas(conn)
        row = self.db.connection().execute(
            "SELECT * FROM shares WHERE path_key = ? AND email = ?", (path_key(segments), email)
        ).fetchone()
        self.events.record(actor, "share_add", path, email=email, role=role)
        return _share(row)

    def plan_many(self, segments: Sequence[str], text: str, role: str) -> dict[str, list]:
        """一次加好幾個人之前先算好會怎樣（不寫入）。text 是用半形逗號分隔的信箱，前後的空白與換行都接受。

        回傳：added（會加入）、moved（已經在同一個項目另一個權限裡，會改成這個權限：{email, from_role, to_role}）、
        invalid（格式不對，不加）、duplicates（這次重複寫的，略過）、already（已經在這一筆裡，略過）。
        """
        role = rules.validate_role(role)
        segments = tuple(segments)
        key = path_key(segments)
        plan: dict[str, list] = {"added": [], "moved": [], "invalid": [], "duplicates": [], "already": []}
        seen: set[str] = set()
        existing = {row["email"]: row for row in self._rows("WHERE path_key = ?", (key,))}
        for token in (part.strip() for part in str(text or "").split(",")):
            if not token:
                continue  # 例如結尾多一個逗號
            try:
                email = rules.validate_email(token)
            except ValueError:
                plan["invalid"].append(token)
                continue
            if email in seen:
                plan["duplicates"].append(email)
                continue
            seen.add(email)
            row = existing.get(email)
            if row is None:
                plan["added"].append(email)
            elif row["role"] == role:
                plan["already"].append(email)
            else:
                plan["moved"].append({"email": email, "from_role": row["role"], "to_role": role})
        return plan

    def create_many(self, segments: Sequence[str], text: str, role: str, *, actor: str) -> dict[str, object]:
        """一次把好幾個人加進「這個項目、這個權限」那一筆：先全部檢查、算好，再在同一個交易裡寫入
        （活動紀錄每個人一筆，也在同一個交易裡）。任何一步失敗就整批都不寫。"""
        segments = tuple(segments)
        plan = self.plan_many(segments, text, role)
        role = rules.validate_role(role)
        targets = plan["added"] + [move["email"] for move in plan["moved"]]
        group_id = None
        if targets:
            kind, identity = self._capture(segments)
            path = join_path(segments)
            now = to_iso(self._clock())
            moved_from = {move["email"]: move["from_role"] for move in plan["moved"]}
            with self.db.transaction() as conn:
                group_id = self._group_for(conn, path_key(segments), role, identity, "")
                for email in targets:
                    conn.execute(
                        "INSERT INTO shares(path, path_key, kind, item_id, email, role, created_at, group_id) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(path_key, email) DO UPDATE SET path = excluded.path, kind = excluded.kind, "
                        "item_id = excluded.item_id, role = excluded.role, group_id = excluded.group_id, "
                        "disabled_at = NULL, disabled_reason = NULL",
                        (path, path_key(segments), kind, identity, email, role, now, group_id),
                    )
                    if email in moved_from:
                        self.events.record(actor, "share_role", path, email=email, role=role, from_role=moved_from[email])
                    else:
                        self.events.record(actor, "share_add", path, email=email, role=role)
                self._drop_empty_quotas(conn)
        return {**plan, "group_id": group_id}

    def active_group_id(self, segments: Sequence[str], role: str) -> int | None:
        """這個項目、這個權限現在使用中的那一組（先比對項目，對不上的停用）；沒有就是 None。"""
        for row in self._rows("WHERE path_key = ? AND role = ?", (path_key(tuple(segments)), role)):
            row = self._verify(row)
            if row["disabled_at"] is None and row["group_id"] is not None:
                return int(row["group_id"])
        return None

    def get(self, share_id: int) -> Share:
        return _share(self._verify(self._require(share_id)))

    # ------------------------------------------------------------ 空間上限（照組記，沒有就是不設上限）

    def quota(self, group_id: int | None) -> int | None:
        if group_id is None:
            return None
        row = self.db.connection().execute("SELECT quota_bytes FROM share_quotas WHERE group_id = ?", (group_id,)).fetchone()
        return int(row["quota_bytes"]) if row is not None else None

    def quotas(self) -> dict[int, int]:
        rows = self.db.connection().execute("SELECT group_id, quota_bytes FROM share_quotas").fetchall()
        return {int(row["group_id"]): int(row["quota_bytes"]) for row in rows}

    def set_quota(self, group_id: int, quota_bytes: object, *, actor: str) -> int | None:
        """設一組分享的空間上限；None 是不設上限。只有可以編輯的分享能設（只能檢視的人放不進東西）。"""
        rows = self._rows("WHERE group_id = ?", (group_id,))
        if not rows:
            raise NotFound(f"沒有編號 {group_id} 的分享")
        if quota_bytes is None:
            self.db.connection().execute("DELETE FROM share_quotas WHERE group_id = ?", (group_id,))
        else:
            if rows[0]["role"] != rules.EDITOR:
                raise BadRequest("只能檢視的分享不用設空間上限")
            try:
                quota = rules.validate_link_quota(quota_bytes)
            except ValueError as exc:
                raise BadRequest(str(exc)) from None
            self.db.connection().execute(
                "INSERT INTO share_quotas(group_id, quota_bytes) VALUES(?, ?) "
                "ON CONFLICT(group_id) DO UPDATE SET quota_bytes = excluded.quota_bytes",
                (group_id, quota),
            )
        self.events.record(actor, "share_quota", rows[0]["path"], group_id=group_id, quota_bytes=quota_bytes)
        return self.quota(group_id)

    def list(self, *, email: str | None = None) -> list[Share]:
        """全部（含已停用的）。還在使用中的會先比對一次項目，對不上的在這裡就停用。"""
        where, params = ("WHERE email = ?", (email,)) if email else ("", ())
        for row in self._rows(where, params):
            self._verify(row)
        # 重新讀：比對時跟著改名走的，可能把新位置上早就停用的舊列刪掉了。
        return [_share(row) for row in self._rows(where, params)]

    def active_for(self, email: str) -> list[Share]:
        for row in self._rows("WHERE email = ? AND disabled_at IS NULL", (email,)):
            self._verify(row)
        return [_share(row) for row in self._rows("WHERE email = ? AND disabled_at IS NULL", (email,))]

    def set_role(self, share_id: int, role: str, *, actor: str) -> Share:
        """改一個人的權限＝從原本那一組移到新權限的那一組。"""
        role = rules.validate_role(role)
        row = self._require(share_id)
        with self.db.transaction() as conn:
            group_id = self._group_for(conn, row["path_key"], role, row["item_id"], row["email"])
            conn.execute("UPDATE shares SET role = ?, group_id = ? WHERE id = ?", (role, group_id, share_id))
            self._drop_empty_quotas(conn)
        self.events.record(actor, "share_role", row["path"], id=share_id, email=row["email"], role=role)
        return self.get(share_id)

    def remove(self, share_id: int, *, actor: str) -> Share:
        row = self._require(share_id)
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM shares WHERE id = ?", (share_id,))
            self._drop_empty_quotas(conn)
        self.events.record(actor, "share_remove", row["path"], id=share_id, email=row["email"])
        return _share(row)

    def reapply(self, row_id: int, *, actor: str) -> None:
        """重新套用整組（同一組指的是同一個項目，身分一起更新）。"""
        row = self._require(row_id)
        members = [row["id"]]
        if row["group_id"] is not None:
            members = [r["id"] for r in self._rows("WHERE group_id = ?", (row["group_id"],))]
        for member in members:
            super().reapply(member, actor=actor)

    def group(self, group_id: int) -> list[Share]:
        """一組的成員（含已停用的），照加入的順序。"""
        return [_share(self._verify(row)) for row in self._rows("WHERE group_id = ?", (group_id,))]

    def emails_by_path(self) -> dict[str, list[str]]:
        """每個項目（path_key）使用中的分享給了誰。檔案頁的分享狀態顯示名字用。"""
        found: dict[str, list[str]] = {}
        for row in self.db.connection().execute(
            "SELECT path_key, email FROM shares WHERE disabled_at IS NULL ORDER BY id"
        ):
            found.setdefault(row["path_key"], []).append(row["email"])
        return found

    def counts_by_path(self) -> dict[str, int]:
        """每個項目（path_key）有幾筆使用中的分享。檔案頁用來標出分享狀態。"""
        rows = self.db.connection().execute(
            "SELECT path_key, COUNT(*) AS n FROM shares WHERE disabled_at IS NULL GROUP BY path_key"
        )
        return {row["path_key"]: int(row["n"]) for row in rows}


class Links(_Items):
    table = "links"
    label = "連結"

    def create(
        self,
        segments: Sequence[str],
        *,
        expires_at: dt.datetime | None,
        actor: str,
        role: str = rules.VIEWER,
        quota_bytes: int | None = None,
        access: str = rules.LINK_PUBLIC,
    ) -> Link:
        """建立連結（公開或不公開）。隨機碼 256 位元，放在網址的 # 後面（不會送到 GitHub）。"""
        segments = tuple(segments)
        kind, identity = self._capture(segments)
        access, role, quota_bytes = _link_permission(kind, access, role, quota_bytes)
        now = self._clock()
        if expires_at is not None and expires_at <= now:
            raise BadRequest("到期時間要在現在之後")
        code = secrets.token_urlsafe(32)
        path = join_path(segments)
        # 資料庫裡只有雜湊（查詢用）與加密過的隨機碼（阿舍雲管理顯示網址用）：資料庫或備份被複製走也不能直接用。
        with self.db.transaction() as conn:
            # 編號不重複使用（刪掉最新的一條再建，也不會拿到同一個編號）：活動紀錄用 link:<編號> 記拿到連結的人做的事，
            # 重複的話兩條連結的紀錄會混在一起。資料表本身沒有 AUTOINCREMENT（舊的資料庫改不了），用計數器記用過的最大編號。
            row = conn.execute(
                "SELECT MAX(COALESCE((SELECT value FROM counters WHERE name = 'link_id'), 0), "
                "COALESCE((SELECT MAX(id) FROM links), 0)) + 1"
            ).fetchone()
            link_id = int(row[0])
            conn.execute(
                "INSERT INTO links(id, code, code_secret, path, path_key, kind, item_id, created_at, expires_at, role, "
                "quota_bytes, access) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    link_id, link_code_hash(code), protect(code), path, path_key(segments), kind, identity,
                    to_iso(now), to_iso(expires_at), role, quota_bytes, access,
                ),
            )
            conn.execute(
                "INSERT INTO counters(name, value) VALUES('link_id', ?) "
                "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                (link_id,),
            )
        self.events.record(
            actor, "link_add", path, id=link_id, expires_at=to_iso(expires_at), role=role, quota_bytes=quota_bytes,
            access=access,
        )
        return self.get(link_id)

    def get(self, link_id: int) -> Link:
        return _link(self._verify(self._require(link_id)))

    def list(self) -> list[Link]:
        return [_link(self._verify(row)) for row in self._rows()]

    def by_code(self, code: str) -> Link | None:
        """拿隨機碼找連結：停用、到期、項目對不上的都回 None。"""
        if not rules.looks_issued(code):
            return None  # 格式不對的一定查不到：不碰資料庫
        row = self.db.connection().execute("SELECT * FROM links WHERE code = ?", (link_code_hash(code),)).fetchone()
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

    def update(
        self,
        link_id: int,
        *,
        permission: tuple[str, int | None] | None = None,
        expiry: tuple[dt.datetime | None] | None = None,
        access: str | None = None,
        actor: str,
    ) -> Link:
        """改公開／不公開、權限與（或）到期時間。全部先檢查完才寫，寫在同一個交易裡：不會只改到一半。

        expiry 包成一個元素的 tuple，(None,) 是「不會到期」，None 是不改。改成公開時權限一定要是檢視
        （同時給 permission，或本來就是檢視）。
        """
        row = self._require(link_id)
        changing = permission is not None or access is not None
        if changing:
            role, quota_bytes = permission if permission is not None else (row["role"], row["quota_bytes"])
            access, role, quota_bytes = _link_permission(row["kind"], access or row["access"], role, quota_bytes)
        if expiry is not None and expiry[0] is not None and expiry[0] <= self._clock():
            raise BadRequest("到期時間要在現在之後")
        with self.db.transaction() as conn:
            if changing:
                # 擁有者自己改過權限（不論改成什麼）：升級時降級的提示已經看過、處理過了，標記清掉，
                # 連結頁不再一直提示（tells_check 2026-12-18）。
                conn.execute(
                    "UPDATE links SET role = ?, quota_bytes = ?, access = ?, downgraded_at = NULL WHERE id = ?",
                    (role, quota_bytes, access, link_id),
                )
            if expiry is not None:
                conn.execute("UPDATE links SET expires_at = ? WHERE id = ?", (to_iso(expiry[0]), link_id))
        if changing:
            self.events.record(
                actor, "link_permission", row["path"], id=link_id, role=role, quota_bytes=quota_bytes, access=access
            )
        if expiry is not None:
            self.events.record(actor, "link_expiry", row["path"], id=link_id, expires_at=to_iso(expiry[0]))
        return self.get(link_id)

    def editable_covering(self, segments: Sequence[str]) -> list[Link]:
        """涵蓋這個位置（就是它或它的上層）、現在能用的可以編輯的連結。資料夾的上限要每一條都守住。"""
        segments = tuple(segments)
        now = self._clock()
        rows = self.db.connection().execute(
            "SELECT * FROM links WHERE role = ? AND disabled_at IS NULL", (rules.EDITOR,)
        ).fetchall()
        found = []
        for row in rows:
            if not _under(segments, split_path(row["path"])):
                continue
            link = _link(self._verify(row))
            if link.usable(now) and link.quota_bytes is not None:
                found.append(link)
        return found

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

    def counts_by_path(self, *, access: str | None = None) -> dict[str, int]:
        """每個項目（path_key）有幾條能用的連結；給 access 只算那一種（公開或不公開）。"""
        now = to_iso(self._clock())
        extra = " AND access = ?" if access else ""
        rows = self.db.connection().execute(
            "SELECT path_key, COUNT(*) AS n FROM links WHERE disabled_at IS NULL "
            f"AND (expires_at IS NULL OR expires_at > ?){extra} GROUP BY path_key",
            (now, access) if access else (now,),
        )
        return {row["path_key"]: int(row["n"]) for row in rows}


ITEM_CODE_LENGTH = 22
"""網址代號：16 位元組的隨機碼（base64url，22 個字）。"""


def looks_like_item_code(code: object) -> bool:
    text = str(code or "")
    return len(text) == ITEM_CODE_LENGTH and all(c.isascii() and (c.isalnum() or c in "-_") for c in text)


class Items(Listener):
    """網址代號：每個資料夾或檔案一個，網址是 #item=<代號>，誰複製都一樣；打開時照每個人自己的權限算。

    代號不是秘密（還要登入、而且有權限才打得開），明文存、不重用。不記「誰」，也不停用：每次用到時照 follow
    找項目，找不到（刪掉、在垃圾桶、搬出雲端資料夾）就回「找不到」；從垃圾桶救回原位後同一個代號又能用。
    """

    def __init__(self, db: Database, root: DataRoot, events: Events, *, clock: Callable[[], dt.datetime] = utcnow):
        self.db = db
        self.root = root
        self.events = events
        self._clock = clock
        self._lock = threading.Lock()  # 同一個位置不要同時建出兩個代號

    def code_for(self, segments: Sequence[str]) -> str:
        """這個位置上那個項目的代號；還沒有就建一個。位置上沒有東西丟 NotFound。"""
        segments = tuple(segments)
        key = path_key(segments)
        with self._lock:
            rows = self.db.connection().execute(
                "SELECT * FROM items WHERE path_key = ? ORDER BY created_at, code", (key,)
            ).fetchall()
            target = self.root.resolve(segments)
            for row in rows:
                # 只比這個位置上現在的東西，不用編號去找搬走的舊列（舊列可能很多，每次打開清單都會跑）。
                if _still_there(self.root, segments, row["kind"], row["item_id"]):
                    if row["kind"] == "file" and target.exists and item_id(target) != row["item_id"]:
                        self.db.connection().execute(
                            "UPDATE items SET item_id = ? WHERE code = ?", (item_id(target), row["code"])
                        )
                    return row["code"]
            if not target.exists or not (target.is_dir or target.is_file):
                raise NotFound(f"找不到：{target.display or '/'}")
            code = secrets.token_urlsafe(16)
            self.db.connection().execute(
                "INSERT INTO items(code, path, path_key, kind, item_id, created_at) VALUES(?, ?, ?, ?, ?, ?)",
                (code, join_path(segments), key, "dir" if target.is_dir else "file", item_id(target),
                 to_iso(self._clock())),
            )
            return code

    # ------------------------------------------------------------ 經過阿舍雲的上傳、刪除、救回（改名、搬移由 _relocate 一起改）

    def _under_rows(self, segments: tuple[str, ...]) -> list[sqlite3.Row]:
        key = path_key(segments)
        return self.db.connection().execute(
            "SELECT * FROM items WHERE kind = 'file' AND (path_key = ? OR substr(path_key, 1, ?) = ?)",
            (key, len(key) + 1, key + "/"),
        ).fetchall()

    def uploaded(self, segments: tuple[str, ...], size: int) -> None:
        """上傳了新版本：檔案換了編號，記下新的（之後刪掉再救回才對得上）。"""
        refresh_file_ids(self.db, self.root, segments)

    def deleted(self, segments: tuple[str, ...]) -> None:
        """經過阿舍雲刪掉：底下的檔案代號記成「刪掉了」（見 GONE_PREFIX）。資料夾本來就比對編號，不用記。"""
        for row in self._under_rows(segments):
            if not row["item_id"].startswith(GONE_PREFIX):
                self.db.connection().execute(
                    "UPDATE items SET item_id = ? WHERE code = ?", (GONE_PREFIX + row["item_id"], row["code"])
                )

    def restored(self, segments: tuple[str, ...]) -> None:
        """從垃圾桶救回：救回來的就是當初那一份（編號對得上）的檔案代號，恢復能用。"""
        for row in self._under_rows(segments):
            if not row["item_id"].startswith(GONE_PREFIX):
                continue
            original = row["item_id"][len(GONE_PREFIX):]
            try:
                resolved = self.root.resolve(split_path(row["path"]))
            except PathError:
                continue
            if same_item_at(resolved.path, "file", original):
                self.db.connection().execute("UPDATE items SET item_id = ? WHERE code = ?", (original, row["code"]))

    def find(self, code: str) -> tuple[tuple[str, ...], str] | None:
        """代號指的項目現在在哪裡：(位置, 種類)。代號格式不對、沒有這個代號、項目不見了，都回 None。"""
        if not looks_like_item_code(code):
            return None  # 格式不對的一定查不到：不碰資料庫
        row = self.db.connection().execute("SELECT * FROM items WHERE code = ?", (code,)).fetchone()
        if row is None:
            return None
        found = self._follow(row)
        return (found, row["kind"]) if found is not None else None

    def _follow(self, row: sqlite3.Row) -> tuple[str, ...] | None:
        """照 follow 找；位置或編號變了就記下來（資料夾的話底下記的一起改）。"""
        segments = split_path(row["path"])
        found, identity, reason = follow(self.root, segments, row["kind"], row["item_id"])
        if reason is not None or found is None:
            return None
        if found != segments or identity != row["item_id"]:
            with _write(self.db) as conn:
                if identity != row["item_id"]:
                    conn.execute("UPDATE items SET item_id = ? WHERE code = ?", (identity, row["code"]))
                if found != segments:
                    current = conn.execute("SELECT path FROM items WHERE code = ?", (row["code"],)).fetchone()
                    if current is not None and current["path"] == row["path"]:
                        _relocate(conn, self.events, segments, found, reason="explorer", clock=self._clock,
                                  root=self.root)
        return found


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
        group_id=row["group_id"],
    )


def _link(row: sqlite3.Row) -> Link:
    return Link(
        id=row["id"],
        code=unprotect(row["code_secret"]),
        path=row["path"],
        kind=row["kind"],
        item_id=row["item_id"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        disabled_at=row["disabled_at"],
        disabled_reason=row["disabled_reason"],
        last_opened_at=row["last_opened_at"],
        role=row["role"],
        quota_bytes=row["quota_bytes"],
        access=row["access"],
        downgraded_at=row["downgraded_at"],
    )


def _link_permission(kind: str, access: object, role: object, quota_bytes: object) -> tuple[str, str, int | None]:
    """連結的公開／不公開與權限：公開一定只能檢視；檢視不帶上限；編輯只給不公開的資料夾，而且一定要有上限。"""
    if access not in rules.LINK_ACCESSES:
        raise BadRequest(f"連結要是 public（公開）或 signed_in（不公開，要登入）：{access!r}")
    role = rules.validate_role(role)
    if role == rules.VIEWER:
        return str(access), role, None
    if access == rules.LINK_PUBLIC:
        raise BadRequest("公開的連結（不用登入）只能檢視；要讓別人放東西進來，請改成不公開（要登入）")
    if kind != "dir":
        raise BadRequest("只有資料夾的連結可以設成編輯")
    if quota_bytes is None:
        raise BadRequest("可以編輯的連結一定要設資料夾的上限")
    return str(access), role, rules.validate_link_quota(quota_bytes)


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

    def bind_identity(self, email: str, subject: str) -> bool:
        """第一次登入時記下 Google 帳號的身分編號（sub），之後要對得上才放行。

        身分與權限都照電子郵件，但同一個電子郵件可能換了人：Google 帳號被刪除後重建、公司網域換手時，
        新的持有人會拿到同一個地址。sub 不會重複使用，對不上就是另一個帳號。真的是同一個人
        （例如自己刪了帳號再建）時，擁有者在阿舍雲管理的人員頁重設。
        """
        if not subject:
            return True
        conn = self.db.connection()
        conn.execute(
            "INSERT OR IGNORE INTO identities(email, google_sub, first_seen_at) VALUES(?, ?, ?)",
            (email, subject, to_iso(self._clock())),
        )
        row = conn.execute("SELECT google_sub FROM identities WHERE email = ?", (email,)).fetchone()
        return row is not None and row["google_sub"] == subject

    def forget_identity(self, email: str) -> bool:
        cursor = self.db.connection().execute("DELETE FROM identities WHERE email = ?", (email,))
        return cursor.rowcount > 0

    def set_display_name(self, email: str, name: str | None) -> str | None:
        """擁有者替這個人設的名字（清空＝不設，改顯示 Google 給的名字或信箱）。"""
        email = rules.validate_email(email)
        text = (name or "").strip()[:100] or None
        self.db.connection().execute(
            "INSERT INTO people(email, created_at, display_name) VALUES(?, ?, ?) "
            "ON CONFLICT(email) DO UPDATE SET display_name = excluded.display_name",
            (email, to_iso(self._clock()), text),
        )
        return text

    def names(self) -> dict[str, str]:
        """信箱 → 顯示的名字：擁有者設的名字 > Google 登入時拿到的名字 > （沒有就不列，呼叫的人用信箱）。"""
        found = {}
        for row in self.db.connection().execute("SELECT email, name, display_name FROM people"):
            label = (row["display_name"] or "").strip() or (row["name"] or "").strip()
            if label:
                found[row["email"]] = label
        return found

    def label(self, email: str, names: dict[str, str] | None = None) -> str:
        return (names if names is not None else self.names()).get(email, email)

    def bound_emails(self) -> set[str]:
        return {row["email"] for row in self.db.connection().execute("SELECT email FROM identities")}


# ---------------------------------------------------------------- 身分與授權


@dataclasses.dataclass(frozen=True)
class Principal:
    """一個請求是誰發的。kind：owner、user（被分享的人）、link（經由連結）。

    經由不公開連結的請求，kind 是 link，另外帶登入的人的 email 與 session_id；owner 標出那個人是不是擁有者。
    """

    kind: str
    email: str | None = None
    name: str | None = None
    link: Link | None = None
    session_id: int | None = None
    owner: bool = False

    @property
    def is_owner(self) -> bool:
        return self.kind == "owner" or self.owner

    @property
    def actor(self) -> str:
        """寫進活動紀錄的身分。經由不公開連結的是 link:<編號>:<信箱>。"""
        if self.kind == "link" and self.link is not None:
            return f"link:{self.link.id}:{self.email}" if self.email else f"link:{self.link.id}"
        return f"web:{self.email}"


@dataclasses.dataclass(frozen=True)
class Grant:
    """一次授權的結果：要動的位置（雲端資料夾裡的完整路徑）、空間的起點、這個位置上的權限。"""

    segments: tuple[str, ...]
    base: tuple[str, ...]
    role: str
    kind: str
    """空間的起點是資料夾（dir）還是單一檔案（file）。"""
    via_link: bool = False
    """權限來自連結本身（不是擁有者、也不是更高的分享）：可以編輯的連結要守資料夾的上限。"""

    @property
    def relative(self) -> tuple[str, ...]:
        return self.segments[len(self.base) :]


class Access:
    def __init__(
        self, settings: Settings, shares: Shares, links: Links, people: People, *, items: Items | None = None
    ) -> None:
        self.settings = settings
        self.shares = shares
        self.links = links
        self.people = people
        self.items = items

    def user_principal(self, email: str, *, name: str | None = None, session_id: int | None = None) -> Principal:
        kind = "owner" if email == self.settings.owner_email else "user"
        return Principal(kind, email=email, name=name, session_id=session_id)

    def link_principal(self, link: Link, *, email: str | None = None, session_id: int | None = None) -> Principal:
        """經由連結的請求。不公開的連結要帶登入的人（email）。"""
        owner = email is not None and email == self.settings.owner_email
        return Principal("link", email=email, link=link, session_id=session_id, owner=owner)

    def has_any_access(self, email: str) -> bool:
        if email == self.settings.owner_email:
            return True
        return not self.people.disabled(email) and bool(self.shares.active_for(email))

    def spaces(self, principal: Principal) -> list[dict[str, object]]:
        """這個人看得到的起點：擁有者是整個雲端硬碟；被分享的人是每一筆分享（只給名稱，不給上層路徑）。"""
        if principal.kind == "owner":
            return [{"id": OWNER_SPACE, "name": OWNER_SPACE_NAME, "kind": "dir", "role": rules.OWNER}]
        if principal.kind != "user" or principal.email is None or self.people.disabled(principal.email):
            return []
        shares = self.shares.active_for(principal.email)
        return [
            {
                "id": share.space,
                "name": share.name,
                "kind": share.kind,
                "role": self._user_role(shares, share.segments),
            }
            for share in shares
        ]

    def place(self, principal: Principal, segments: Sequence[str]) -> dict[str, object]:
        """雲端硬碟裡的一個位置，對這個人要從哪個空間進去：{space, path, role}。

        擁有者從整個雲端硬碟進去。被分享的人挑涵蓋這個位置的分享裡最上層的那一筆（路徑列最長，也不會超出他
        看得到的範圍），權限照舊取所有涵蓋的分享裡最高的。看不到就丟 ItemNotFound（跟不存在同一句話）。"""
        segments = tuple(segments)
        if principal.kind == "owner":
            return {"space": OWNER_SPACE, "path": join_path(segments), "role": rules.OWNER}
        if principal.kind == "user" and principal.email and not self.people.disabled(principal.email):
            shares = self.shares.active_for(principal.email)
            covering = [share for share in shares if _under(segments, share.segments)]
            if covering:
                top = min(covering, key=lambda share: (len(share.segments), share.id))
                return {
                    "space": top.space,
                    "path": join_path(segments[len(top.segments) :]),
                    "role": self._user_role(shares, segments),
                }
        raise ItemNotFound(ITEM_NOT_FOUND_MESSAGE)

    def open_item(self, principal: Principal, code: str) -> dict[str, object]:
        """網址代號（#item=）換成這個人要怎麼打開：{space, path, kind, role}。"""
        found = self.items.find(code) if self.items is not None else None
        if found is None:
            raise ItemNotFound(ITEM_NOT_FOUND_MESSAGE)
        segments, kind = found
        return {**self.place(principal, segments), "kind": kind}

    def authorize(self, principal: Principal, space: str, relative: Sequence[str], action: str) -> Grant:
        """所有網頁路由共用的關卡。通過回傳 Grant，不通過丟 NoAccess（或 Forbidden）。"""
        relative = tuple(relative)
        base, kind, role = self._space(principal, space)
        segments = base + relative
        if relative and kind == "file":
            raise NoAccess("沒有權限")  # 單一檔案的分享底下沒有東西
        via_link = False
        if principal.kind == "user":
            assert principal.email is not None
            role = self._user_role(self.shares.active_for(principal.email), segments)
        elif principal.kind == "link":
            via_link = True
            if principal.owner:
                role, via_link = rules.OWNER, False
            elif principal.email and not self.people.disabled(principal.email):
                # 被分享的人經由連結進來：取分享與連結兩者較高的權限。
                shared = self._user_role(self.shares.active_for(principal.email), segments)
                if shared is not None and rules.ROLE_RANK[shared] > rules.ROLE_RANK[role or rules.VIEWER]:
                    role, via_link = shared, False
        # 可以編輯的人在分享的範圍裡什麼檔案操作都能做（上傳、新增資料夾、改名、搬移、刪除）；
        # 分享與連結的管理、垃圾桶只有擁有者能做，那些不經過這裡（在阿舍雲管理）。
        needed = {READ: rules.VIEWER, WRITE: rules.EDITOR, DELETE: rules.EDITOR, MANAGE: rules.EDITOR}[action]
        if not rules.role_allows(role, needed):
            raise NoAccess("沒有權限" if action == READ else f"你的權限是「{rules.ROLE_NAMES.get(role or '', '無')}」，不能這樣做")
        if action == DELETE:
            self.guard_share_root(principal, segments, "不能刪除分享或連結的起點本身")
        if action == WRITE and kind == "dir" and not relative:
            raise BadRequest("要指定檔案的位置")
        return Grant(segments=segments, base=base, role=role or rules.VIEWER, kind=kind, via_link=via_link)

    def guard_share_root(self, principal: Principal, segments: Sequence[str], message: str) -> None:
        """刪除、改名、搬走前檢查：目標不能是這個人拿到的任何一筆分享或連結的起點。

        分享互相重疊時（例如同時被分享「家」與底下的「照片」），從「家」進去能編輯，
        但「照片」是另一筆分享的起點，動了它那筆分享就斷了，所以只有擁有者能動。
        """
        segments = tuple(segments)
        if principal.kind == "owner" or (principal.kind == "link" and principal.owner):
            return
        roots: list[tuple[str, ...]] = []
        if principal.kind == "link" and principal.link is not None:
            roots.append(tuple(principal.link.segments))
        if principal.email and not self.people.disabled(principal.email):
            roots.extend(tuple(share.segments) for share in self.shares.active_for(principal.email))
        # NTFS 不分大小寫：換個大小寫寫同一個起點也要擋（tells_check 2026-12-18）。
        if path_key(segments) in {path_key(root) for root in roots}:
            raise ShareRoot(message)

    def _space(self, principal: Principal, space: str) -> tuple[tuple[str, ...], str, str | None]:
        if principal.kind == "owner":
            if space != OWNER_SPACE:
                raise NoAccess("沒有權限")
            return (), "dir", rules.OWNER
        if principal.kind == "link":
            link = principal.link
            if space != LINK_SPACE or link is None:
                raise NoAccess("沒有權限")
            if link.signed_in and not principal.email:
                raise NoAccess("這個連結要登入才能看")
            if principal.email and self.people.disabled(principal.email):
                raise NoAccess("你的帳號已被停用")
            # 公開連結一定只能檢視：建立與修改時就擋了（_link_permission），這裡再擋一次，
            # 資料庫裡的值不論怎麼來的（舊資料、從備份還原、手動改），公開連結都不會變成可以寫入。
            return link.segments, link.kind, link.role if link.signed_in else rules.VIEWER
        if principal.kind == "user" and principal.email and space.startswith(SHARE_SPACE_PREFIX):
            if self.people.disabled(principal.email):
                raise NoAccess("你的帳號已被停用")
            for share in self.shares.active_for(principal.email):
                if share.space == space:
                    return share.segments, share.kind, share.role
        raise NoAccess("沒有權限（分享可能已被收回）")

    @staticmethod
    def _user_role(shares: Sequence[Share], segments: Sequence[str]) -> str | None:
        role = None
        for share in shares:
            if _under(segments, share.segments):
                role = rules.higher_role(role, share.role)
        return role
