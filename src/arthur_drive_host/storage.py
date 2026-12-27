"""檔案的存放：上傳、下載、刪除、建資料夾、改名、移動、垃圾桶與用量。

「資料夾就是雲端」：服務每次都直接讀磁碟，沒有另外的索引；你用檔案總管
放進去、改名、搬動、刪除，阿舍雲上立刻就是那個樣子。

經過阿舍雲的寫入有三個保證：
- 正式位置只會出現完整的檔案。上傳先寫進 .arthur-drive\\tmp，核對大小與
  SHA-256 之後才原子改名過去。
- 覆蓋與刪除先進垃圾桶（.arthur-drive\\trash\\<編號>\\<原本的名稱>），預設不自動清
  （可以在阿舍雲管理裡設保留天數）。直接用檔案總管刪的走 Windows 的資源回收筒；
  服務從那裡複製一份進垃圾桶（keep_copy，見 recycle.py），救回一律從垃圾桶。
- 空間上限在讀取上傳內容之前就檢查。用量包含垃圾桶，每個檔案與資料夾至少算
  rules.ITEM_MIN_BYTES（所以個數也受上限限制）；直接用檔案總管放進來的檔案不擋
  （也擋不住），超過上限只會讓之後經過阿舍雲的上傳被拒絕。

經過阿舍雲的改名、移動、刪除、救回會通知 listeners（分享與連結跟著
移動、停用或恢復）；直接用檔案總管做的，分享下次被用到時才發現對不上而停用。
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import hashlib
import logging
import os
import re
import secrets
import shutil
import stat
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from typing import BinaryIO

from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import (
    INTERNAL_DIR_NAME,
    DataRoot,
    PathError,
    Resolved,
    check_segment,
    extended,
    is_link,
    join_path,
    path_key,
    split_path,
)
from arthur_drive_host.db import Database, Events
from arthur_drive_host.explorer import OwnWrites
from arthur_drive_host.filetypes import type_name
from arthur_drive_host.settings import Settings
from arthur_drive_host.timeutil import from_timestamp_ns, to_iso, utcnow

log = logging.getLogger(__name__)

CHUNK = 1024 * 1024
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
# 垃圾桶的紀錄與資料夾對不起來時，這麼久以前的才處理（見 reconcile_trash）。
RECONCILE_GRACE = dt.timedelta(minutes=10)

if os.name == "nt":
    from arthur_drive_host.winapi import mark_from_internet as _mark_from_internet
    from arthur_drive_host.winapi import open_shared_read as _open_shared
    from arthur_drive_host.winapi import replace_posix as _replace_posix
    from arthur_drive_host.winapi import set_hidden as _set_hidden
else:  # 測試用；正式的服務只跑在 Windows 上

    def _open_shared(path: str) -> BinaryIO:
        return open(path, "rb")

    def _replace_posix(source: str, destination: str) -> None:
        os.replace(source, destination)

    def _set_hidden(path: str) -> None:
        return None

    def _mark_from_internet(path: str) -> None:
        return None


def _replace_file(source: str, destination: str) -> None:
    """os.replace；目標檔正被讀取（例如下載中）而被拒時，改用 POSIX 語意的改名再試一次。"""
    try:
        os.replace(source, destination)
    except PermissionError:
        _replace_posix(source, destination)


PURGING_PREFIX = ".purging-"
"""永久刪除垃圾桶裡的一項之前，先把它改成這個開頭的名稱。刪到一半失敗時看得出來，不能救回。"""


# ---------------------------------------------------------------- 錯誤


class StorageError(Exception):
    """可以照實告訴呼叫端的錯誤。status 與 code 對應到 API 的回應。

    訊息要提到位置時寫 {where}，位置用 where 給（雲端資料夾裡的完整位置）。完整的位置會透露分享的上層
    資料夾叫什麼，所以各入口用 message_from 換成從對方的起點看過去的位置。"""

    status = 500
    code = "internal"
    default_retry_after: int | None = None

    def __init__(
        self, message: str, *, retry_after: int | None = None, where: Sequence[str] | None = None, **extra: object
    ) -> None:
        self._template = message
        self._where = None if where is None else tuple(where)
        self.message = self.message_from(())
        super().__init__(self.message)
        self.retry_after = retry_after if retry_after is not None else self.default_retry_after
        self.extra = extra

    def message_from(self, base: Sequence[str]) -> str:
        """從 base 這個資料夾看過去的說明。不在它底下的只寫名稱。"""
        if self._where is None:
            return self._template
        inside = path_key(self._where[: len(base)]) == path_key(base)
        shown = self._where[len(base) :] if inside else self._where[-1:]
        return self._template.replace("{where}", join_path(shown) or "/")


class BadRequest(StorageError):
    status, code = 400, "bad_request"


class LengthRequired(StorageError):
    """請求的內容沒有事先說長度（Transfer-Encoding: chunked）。"""

    status, code = 411, "length_required"


class Incomplete(StorageError):
    status, code = 400, "incomplete"


class Forbidden(StorageError):
    status, code = 403, "forbidden"


class BlockedType(StorageError):
    """這種檔案只有擁有者能放（見 rules.BLOCKED_FOR_OTHERS_EXTENSIONS）。"""

    status, code = 415, "blocked_type"


class NotFound(StorageError):
    status, code = 404, "not_found"


class Conflict(StorageError):
    status, code = 409, "conflict"


class ChecksumMismatch(StorageError):
    status, code = 422, "checksum_mismatch"


class Busy(StorageError):
    status, code = 503, "busy"
    default_retry_after = 30


class QuotaExceeded(StorageError):
    status, code = 507, "quota_exceeded"


class FolderFull(StorageError):
    """可以編輯的連結：那個資料夾（含從那裡刪掉、還在垃圾桶裡的）用到了連結的上限。"""

    status, code = 507, "folder_full"


class DiskFull(StorageError):
    status, code = 507, "disk_full"


class TooLarge(StorageError):
    status, code = 413, "too_large"


class Exists(StorageError):
    """位置上已經有東西，而呼叫端沒說要覆蓋。"""

    status, code = 409, "exists"


class Listener:
    """經過阿舍雲的改名、移動、刪除、救回之後被呼叫（分享與連結用）。預設什麼都不做。"""

    def moved(self, old: tuple[str, ...], new: tuple[str, ...]) -> None:
        return None

    def deleted(self, segments: tuple[str, ...]) -> None:
        return None

    def restored(self, segments: tuple[str, ...]) -> None:
        return None

    def uploaded(self, segments: tuple[str, ...], size: int) -> None:
        """經過阿舍雲的上傳存好了（內容跟原本一樣、沒有變動的不算）。"""
        return None

    def grew(self, segments: tuple[str, ...], cost: int) -> None:
        """經過阿舍雲放了東西在這個位置（檔案，或一起建的好幾層資料夾），用量多了 cost（見 rules.item_cost）。"""
        return None

    def created(self, segments: tuple[str, ...]) -> None:
        """經過阿舍雲建了一個新資料夾（本來就有的不算）。"""
        return None

    def trash_purged(self) -> None:
        """垃圾桶裡的項目被永久刪掉（清掉一項、清空、過期）。"""
        return None


# ---------------------------------------------------------------- 工具


def iso_from_ns(value: int) -> str:
    return to_iso(from_timestamp_ns(value)) or ""


def hash_file(path: str) -> str:
    digest = hashlib.sha256()
    with _open_shared(path) as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def tree_stats(path: str, *, skip: frozenset[str] = frozenset()) -> tuple[int, int, int]:
    """資料夾（或單一檔案）的（總大小、檔案數、算進用量多少）。不跟隨連結；skip 是要略過的資料夾
    （normcase 後的完整路徑）。

    算進用量的是每個項目各自的 rules.item_cost 加起來，包括 path 本身與裡面的每一個資料夾。"""
    try:
        st = os.lstat(path)
    except OSError:
        return 0, 0, 0
    if is_link(st):
        return 0, 0, 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size, 1, rules.item_cost(st.st_size)
    total = files = 0
    cost = rules.item_cost()
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                for entry in iterator:
                    try:
                        entry_stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_link(entry_stat):
                        continue
                    if stat.S_ISDIR(entry_stat.st_mode):
                        if os.path.normcase(entry.path) not in skip:
                            cost += rules.item_cost()
                            stack.append(entry.path)
                    else:
                        total += entry_stat.st_size
                        files += 1
                        cost += rules.item_cost(entry_stat.st_size)
        except OSError as exc:
            log.warning("計算用量時讀不到 %s：%s", current, exc)
    return total, files, cost


def tree_contents_cost(path: str, *, skip: frozenset[str] = frozenset()) -> int:
    """資料夾裡的東西算進用量多少（不含這個資料夾本身）；不是資料夾就是 0。"""
    return max(0, tree_stats(path, skip=skip)[2] - rules.item_cost()) if os.path.isdir(path) else 0


def trash_cost(row) -> int:
    """垃圾桶的一筆紀錄算進用量多少。舊版寫的沒有記，照大小算（維護時重新掃描會校正）。"""
    return int(row["cost"]) if row["cost"] is not None else rules.item_cost(int(row["size"]))


def _remove_quietly(path: str) -> None:
    with contextlib.suppress(OSError):
        os.remove(path)


def _rmdir_quietly(path: str) -> None:
    with contextlib.suppress(OSError):
        os.rmdir(path)


def _clear_readonly_and_retry(function: Callable[[str], object], path: str, _exc: BaseException) -> None:
    os.chmod(path, stat.S_IWRITE)
    function(path)


class PathLocks:
    """同一個位置的寫入一次一個。

    只在「提交」那一小段持有：搬檔、改名、寫資料庫。接收上傳內容的整段期間
    不持有，不然一條慢吞吞的連線會擋住同一個位置的所有操作。
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, list] = {}

    @contextlib.contextmanager
    def hold(self, key: str) -> Iterator[None]:
        with self._guard:
            entry = self._locks.setdefault(key, [threading.Lock(), 0])
            entry[1] += 1
        entry[0].acquire()
        try:
            yield
        finally:
            entry[0].release()
            with self._guard:
                entry[1] -= 1
                if entry[1] == 0:
                    del self._locks[key]


# ---------------------------------------------------------------- 上傳


class Upload:
    """一次上傳。內容先寫進暫存檔，commit() 核對無誤才搬到正式位置。

    當成 context manager 用：區塊內發生任何錯誤（包括用戶端斷線），暫存檔
    會被刪掉，預留的空間也會還回去。
    """

    def __init__(
        self,
        storage: Storage,
        segments: tuple[str, ...],
        size: int,
        sha256: str | None,
        actor: str,
        tmp_path: str,
        *,
        make_parents: bool = True,
        overwrite: bool = True,
        cost: int = 0,
        from_internet: bool = False,
    ) -> None:
        self.storage = storage
        self.segments = segments
        self.size = size
        self.cost = cost  # 開始時預留了多少（見 Storage.cost），結束時照樣放掉
        self.sha256 = sha256
        self.actor = actor
        self.tmp_path = tmp_path
        self.make_parents = make_parents
        self.overwrite = overwrite
        self.from_internet = from_internet
        self.received = 0
        # 確定內容會變動（不是 unchanged）、存進正式位置之前呼叫，丟例外就不存（見 Storage._commit）。
        self.before_store: Callable[[], object] | None = None
        self._hasher = hashlib.sha256()
        self._file = open(tmp_path, "xb")
        self._done = False
        self._released = False

    def write(self, data: bytes) -> None:
        if self.received + len(data) > self.size:
            raise Incomplete("收到的資料比宣告的大小還多")
        self._file.write(data)
        self._hasher.update(data)
        self.received += len(data)

    def commit(self) -> dict[str, object]:
        if self._done:
            raise RuntimeError("這次上傳已經結束了")
        try:
            self._file.flush()
            os.fsync(self._file.fileno())
        finally:
            self._file.close()
        if self.received != self.size:
            raise Incomplete(f"上傳不完整：宣告 {self.size} bytes，只收到 {self.received} bytes")
        digest = self._hasher.hexdigest()
        if self.sha256 is not None and digest != self.sha256:
            raise ChecksumMismatch("收到的內容跟宣告的 SHA-256 不符，沒有存入")
        result = self.storage._commit(self, digest)
        self._done = True
        return result

    def abort(self) -> None:
        if self._done:
            return
        self._done = True
        with contextlib.suppress(OSError):
            self._file.close()
        _remove_quietly(self.tmp_path)
        self._release()

    def _release(self) -> None:
        if not self._released:
            self._released = True
            self.storage._release(self)

    def __enter__(self) -> Upload:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._done:
            self.abort()


@dataclasses.dataclass
class _Prepared:
    """已經收齊的檔案，給 Storage._commit 用（欄位跟 Upload 提交時用到的一樣）。"""

    segments: tuple[str, ...]
    size: int
    actor: str
    tmp_path: str
    make_parents: bool
    overwrite: bool
    release: Callable[[], None]
    from_internet: bool = False
    _released: bool = False
    before_store: Callable[[], object] | None = None

    def _release(self) -> None:
        if not self._released:
            self._released = True
            self.release()


# ---------------------------------------------------------------- 存放


class Storage:
    def __init__(
        self,
        root: DataRoot,
        db: Database,
        settings: Settings,
        events: Events,
        *,
        disk_free: Callable[[str], int] | None = None,
        clock: Callable[[], dt.datetime] = utcnow,
    ) -> None:
        self.root = root
        self.db = db
        self.settings = settings
        self.events = events
        self._disk_free = disk_free or (lambda path: shutil.disk_usage(path).free)
        self._clock = clock
        self._space_lock = threading.Lock()
        self._scan_lock = threading.Lock()
        # 掃描期間經手的增減：掃完覆蓋計數時加回去，不會被掃描結果蓋掉。
        self._scan_delta: int | None = None
        self._reserved = 0
        self._scratch = 0
        """服務自己的暫存（網頁的打包下載）預留的硬碟空間：只算硬碟剩下的空間，不算進雲端硬碟的空間上限。"""
        self._active_tmp: set[str] = set()
        self._locks = PathLocks()
        self.listeners: list[Listener] = []
        self._mark_problem_logged = False
        self.own_writes = OwnWrites()
        """動手改雲端資料夾之前先登記：監看檔案總管的改動時，服務自己做的不重複記（見 explorer.py）。"""

    # ------------------------------------------------------------ 啟動與維護

    def prepare(self) -> None:
        """服務啟動時呼叫一次：這時還沒有任何上傳在進行，暫存區裡的都是上次留下的。"""
        _set_hidden(self.root.internal)
        removed = self.cleanup_tmp()
        if removed:
            log.info("清掉上次留下的 %d 個暫存檔", removed)
        self.reconcile_trash(grace=dt.timedelta(0))

    def run_maintenance(self) -> dict[str, int]:
        removed_tmp = self.cleanup_tmp()
        self.reconcile_trash()
        purged = self.trash_purge_expired()
        cutoff = to_iso(self._clock() - rules.EVENT_RETENTION) or ""
        events_purged = self.events.purge_before(cutoff) + self.events.purge_excess(rules.EVENT_MAX_ROWS)
        used = self.scan_usage()
        summary = {
            "tmp_removed": removed_tmp,
            "trash_purged": purged,
            "events_purged": events_purged,
            "usage_bytes": used,
        }
        log.info("維護完成：%s", summary)
        return summary

    def cleanup_tmp(self) -> int:
        """刪掉沒有在用的暫存檔。先列出檔案、再看哪些在用，之後才新建的暫存檔不會被誤刪。"""
        try:
            names = os.listdir(self.root.tmp_dir)
        except OSError as exc:
            log.warning("讀不到暫存區：%s", exc)
            return 0
        with self._space_lock:
            active = set(self._active_tmp)
        removed = 0
        archives = os.path.join(self.root.tmp_dir, "archives")
        if "archives" in names:
            # 打包下載的資料夾本身留著，裡面沒在用的（做好太久、服務上次留下的）才刪。
            names = [name for name in names if name != "archives"]
            with contextlib.suppress(OSError):
                names += [os.path.join("archives", name) for name in os.listdir(archives)]
        for name in names:
            path = os.path.join(self.root.tmp_dir, name)
            if path in active:
                continue
            try:
                if os.path.isdir(path):
                    shutil.rmtree(extended(path), onexc=_clear_readonly_and_retry)
                else:
                    os.remove(path)
                removed += 1
            except FileNotFoundError:
                continue
            except OSError as exc:
                log.warning("刪不掉暫存檔 %s：%s", path, exc)
        return removed

    # ------------------------------------------------------------ 讀取

    def resolve(self, segments: Sequence[str]) -> Resolved:
        return self.root.resolve(segments)

    def describe(self, target: Resolved) -> dict[str, object]:
        if not target.exists:
            raise NotFound("找不到：{where}", where=target.segments)
        entry: dict[str, object] = {
            "name": target.segments[-1] if target.segments else "",
            "path": target.display,
            "type": "dir" if target.is_dir else "file",
            "type_name": type_name(target.segments[-1] if target.segments else "", is_dir=target.is_dir),
            "mtime": iso_from_ns(target.mtime_ns),
        }
        if target.is_file:
            entry["size"] = target.size
        return entry

    def list_dir(self, target: Resolved) -> list[dict[str, object]]:
        if not target.exists:
            raise NotFound("找不到：{where}", where=target.segments)
        if not target.is_dir:
            raise Conflict("這是檔案，不是資料夾")
        entries: list[dict[str, object]] = []
        try:
            iterator = os.scandir(target.path)
        except FileNotFoundError:
            raise NotFound("找不到：{where}", where=target.segments) from None
        except PermissionError:
            raise Forbidden("沒有權限讀取這個資料夾") from None
        with iterator:
            for entry in iterator:
                if not target.segments and entry.name.casefold() == INTERNAL_DIR_NAME:
                    continue
                try:
                    check_segment(entry.name)
                    st = entry.stat(follow_symlinks=False)
                except (PathError, OSError):
                    # 阿舍雲定址不到的名稱（例如結尾是句點）不列出來
                    continue
                if is_link(st):
                    continue
                if stat.S_ISDIR(st.st_mode):
                    entries.append(
                        {
                            "name": entry.name,
                            "type": "dir",
                            "type_name": type_name(entry.name, is_dir=True),
                            "mtime": iso_from_ns(st.st_mtime_ns),
                        }
                    )
                elif stat.S_ISREG(st.st_mode):
                    entries.append(
                        {
                            "name": entry.name,
                            "type": "file",
                            "type_name": type_name(entry.name),
                            "size": st.st_size,
                            "mtime": iso_from_ns(st.st_mtime_ns),
                        }
                    )
        entries.sort(key=lambda item: (item["type"] != "dir", str(item["name"]).casefold()))
        return entries

    def stats(self, target: Resolved, *, budget_s: float = 60.0) -> dict[str, object]:
        """資料夾（或檔案）的總大小、所有層的資料夾數（不含自己）與檔案數。

        跟 list_dir 用同一套規則，數字才會跟畫面上點進去看到的對得上：略過捷徑（連結）、
        阿舍雲定址不到的名稱、根目錄的內部資料夾，只算一般檔案。
        掃超過 budget_s 秒就停，truncated 為真，數字是「至少」（畫面上要寫「至少…」）。
        """
        if not target.exists:
            raise NotFound("找不到：{where}", where=target.segments)
        if not target.is_dir:
            return {"size": target.size, "folders": 0, "files": 1, "truncated": False}
        size = folders = files = 0
        stack = [(target.path, bool(target.segments))]
        deadline = time.monotonic() + budget_s
        while stack:
            if time.monotonic() > deadline:
                log.info("資料夾資訊超過 %.0f 秒，先回目前的數字：%s", budget_s, target.display or "/")
                return {"size": size, "folders": folders, "files": files, "truncated": True}
            current, nested = stack.pop()
            try:
                iterator = os.scandir(current)
            except OSError as exc:
                if current == target.path:
                    raise Forbidden("沒有權限讀取這個資料夾") from exc
                log.warning("計算資料夾資訊時讀不到 %s：%s", current, exc)
                continue
            with iterator:
                for entry in iterator:
                    if not nested and entry.name.casefold() == INTERNAL_DIR_NAME:
                        continue
                    try:
                        check_segment(entry.name)
                        st = entry.stat(follow_symlinks=False)
                    except (PathError, OSError):
                        continue
                    if is_link(st):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        folders += 1
                        stack.append((entry.path, True))
                    elif stat.S_ISREG(st.st_mode):
                        size += st.st_size
                        files += 1
        return {"size": size, "folders": folders, "files": files, "truncated": False}

    def search(self, target: Resolved, query: str, *, limit: int = 200, budget_s: float = 10.0) -> dict[str, object]:
        """在 target 底下（所有層）找名稱含有 query 的資料夾與檔案。

        比對跟網頁的過濾一樣：NFC 正規化後不分大小寫的「含有」。一層一層往下找（淺的先列），
        規則同 list_dir（略過捷徑、定址不到的名稱、根目錄的內部資料夾）。找到 limit 筆或花超過
        budget_s 秒就停，truncated 為真，畫面上請使用者把字打得更精確或到下一層再找。
        回傳的 path 是相對於 target 的路徑。
        """
        if not target.exists:
            raise NotFound("找不到：{where}", where=target.segments)
        if not target.is_dir:
            raise Conflict("這是檔案，不是資料夾")
        needle = unicodedata.normalize("NFC", query.strip()).casefold()
        if not needle:
            raise BadRequest("要給搜尋的文字")
        deadline = time.monotonic() + budget_s
        results: list[dict[str, object]] = []
        truncated = False
        queue: deque[tuple[str, tuple[str, ...]]] = deque([(target.path, ())])
        while queue:
            if time.monotonic() > deadline:
                truncated = True
                break
            current, relative = queue.popleft()
            try:
                with os.scandir(current) as iterator:
                    items = list(iterator)
            except OSError as exc:
                if not relative:
                    raise Forbidden("沒有權限讀取這個資料夾") from exc
                log.warning("搜尋時讀不到 %s：%s", current, exc)
                continue
            for entry in sorted(items, key=lambda item: item.name.casefold()):
                if not relative and not target.segments and entry.name.casefold() == INTERNAL_DIR_NAME:
                    continue
                try:
                    check_segment(entry.name)
                    st = entry.stat(follow_symlinks=False)
                except (PathError, OSError):
                    continue
                if is_link(st):
                    continue
                is_dir = stat.S_ISDIR(st.st_mode)
                if not is_dir and not stat.S_ISREG(st.st_mode):
                    continue
                segments = (*relative, entry.name)
                if is_dir:
                    queue.append((entry.path, segments))
                if needle in unicodedata.normalize("NFC", entry.name).casefold():
                    if len(results) >= limit:
                        truncated = True
                        queue.clear()
                        break
                    found: dict[str, object] = {
                        "name": entry.name,
                        "path": "/".join(segments),
                        "type": "dir" if is_dir else "file",
                        "type_name": type_name(entry.name, is_dir=is_dir),
                        "mtime": iso_from_ns(st.st_mtime_ns),
                    }
                    if not is_dir:
                        found["size"] = st.st_size
                    results.append(found)
        return {"results": results, "truncated": truncated}

    def open_read(self, target: Resolved) -> BinaryIO:
        if not target.exists:
            raise NotFound("找不到：{where}", where=target.segments)
        if not target.is_file:
            raise Conflict("這是資料夾，不是檔案")
        try:
            return _open_shared(target.path)
        except FileNotFoundError:
            raise NotFound("找不到：{where}", where=target.segments) from None
        except PermissionError as exc:
            raise Busy("檔案正在被其他程式使用，稍後再試") from exc

    # ------------------------------------------------------------ 寫入

    def precheck(self, segments: Sequence[str], size: int, sha256: str | None, *, make_parents: bool = True) -> str:
        """上傳前的檢查，不收內容。回傳 "identical"（內容相同，不用傳）或 "upload"。

        檢查的項目跟 begin_upload 相同（同名的檔案除外：要不要覆蓋由呼叫的人決定）。
        """
        target = self._check_destination(segments, size, make_parents=make_parents, overwrite=True)
        if target.is_file and sha256 and target.size == size and self._hash_or_none(target) == sha256:
            return "identical"
        cost = self.cost(segments, size)
        with self._space_lock:
            self._check_space_locked(cost)
        return "upload"

    def cost(self, segments: Sequence[str], size: int | None) -> int:
        """在這個位置放一個 size 大小的檔案（None 是建資料夾），用量會多多少：它本身，加上還不存在、要順便建的
        上層資料夾。已經在的資料夾不用建，是 0。位置要先檢查過（resolve）。"""
        segments = tuple(segments)
        current, existing = self.root.path, 0
        for segment in segments:
            current = os.path.join(current, segment)
            if not os.path.lexists(current):
                break
            existing += 1
        if size is None:
            return (len(segments) - existing) * rules.item_cost()
        return max(0, len(segments) - 1 - existing) * rules.item_cost() + rules.item_cost(size)

    def _check_destination(
        self, segments: Sequence[str], size: int, *, make_parents: bool, overwrite: bool
    ) -> Resolved:
        if not segments:
            raise BadRequest("要指定檔案的位置")
        _validate_size(size)
        target = self.root.resolve(segments)
        if target.is_dir:
            raise Conflict("這個位置已經有同名的資料夾")
        if target.is_file and not overwrite:
            raise Exists("已經有同名的檔案")
        if not make_parents and len(segments) > 1 and not self.root.resolve(tuple(segments)[:-1]).is_dir:
            raise NotFound("要放的資料夾不存在")
        return target

    def begin_upload(
        self,
        segments: Sequence[str],
        size: int,
        sha256: str | None,
        actor: str,
        *,
        make_parents: bool = True,
        overwrite: bool = True,
        from_internet: bool = False,
    ) -> Upload:
        """開始一次上傳（還沒讀任何內容）。位置、空間不對的話在這裡就拒絕。

        make_parents=False：上層資料夾要本來就在（給不該順便建資料夾的呼叫端用）。
        overwrite=False：位置上已經有檔案就拒絕（Exists），讓網頁先問過要不要覆蓋。
        from_internet=True：經由網際網路、不是擁有者放的，存好的檔案帶「從網路來的」標記。
        """
        self._check_destination(segments, size, make_parents=make_parents, overwrite=overwrite)
        cost = self.cost(segments, size)
        tmp_path = os.path.join(self.root.tmp_dir, secrets.token_hex(8) + ".part")
        with self._space_lock:
            self._check_space_locked(cost)
            self._reserved += cost
            self._active_tmp.add(tmp_path)
        try:
            return Upload(
                self, tuple(segments), size, sha256, actor, tmp_path, make_parents=make_parents, overwrite=overwrite,
                cost=cost, from_internet=from_internet,
            )
        except BaseException:
            with self._space_lock:
                self._reserved -= cost
                self._active_tmp.discard(tmp_path)
            raise

    def check_destination(
        self, segments: Sequence[str], size: int, *, make_parents: bool, overwrite: bool
    ) -> Resolved:
        """上傳前檢查位置（不收內容、不預留空間）：續傳的上傳開始時用。"""
        return self._check_destination(segments, size, make_parents=make_parents, overwrite=overwrite)

    def reserve(self, cost: int, *, check: bool = True) -> None:
        """預留空間（續傳的上傳從開始到傳完一直佔著），cost 是 self.cost 算出來的。check=False：服務重新啟動時
        讀回來的，照樣預留不再檢查。"""
        with self._space_lock:
            if check:
                self._check_space_locked(cost)
            self._reserved += cost

    def release(self, cost: int) -> None:
        with self._space_lock:
            self._reserved -= cost

    def reserve_scratch(self, size: int) -> None:
        """服務自己的暫存要用 size 位元組的硬碟（不算進空間上限）。硬碟會低於「至少要留的空間」就丟 DiskFull。"""
        with self._space_lock:
            free = self._disk_free(self.root.path) - self._reserved - self._scratch
            if free - size < self.settings.min_free_disk_bytes:
                raise DiskFull(
                    f"硬碟的空間不夠：要先留 {rules.format_bytes(size)} 給打包用，"
                    f"硬碟至少要留 {rules.format_bytes(self.settings.min_free_disk_bytes)}"
                )
            self._scratch += size

    def release_scratch(self, size: int) -> None:
        with self._space_lock:
            self._scratch = max(0, self._scratch - size)

    def claim_tmp(self, path: str) -> None:
        """暫存區裡這個檔案正在用：清暫存區時不要刪。"""
        with self._space_lock:
            self._active_tmp.add(path)

    def release_tmp(self, path: str) -> None:
        with self._space_lock:
            self._active_tmp.discard(path)

    def commit_prepared(
        self,
        segments: Sequence[str],
        size: int,
        digest: str,
        actor: str,
        path: str,
        *,
        make_parents: bool,
        overwrite: bool,
        release: Callable[[], None],
        from_internet: bool = False,
    ) -> dict[str, object]:
        """把已經收齊、核對過的檔案（續傳的上傳）存進正式位置，跟一般上傳走同一段提交。

        path 要在雲端資料夾的同一顆磁碟上（改名搬過去）。不管成功或失敗都會呼叫 release 一次（放掉預留）。
        """
        prepared = _Prepared(tuple(segments), size, actor, path, make_parents, overwrite, release, from_internet)
        return self._commit(prepared, digest)  # type: ignore[arg-type]

    def delete(self, segments: Sequence[str], actor: str) -> dict[str, object]:
        segments = tuple(segments)
        if not segments:
            raise Forbidden("不能刪除根目錄")
        with self._locks.hold(path_key(segments)):
            target = self.root.resolve(segments)
            if not target.exists:
                raise NotFound("找不到：{where}", where=target.segments)
            kind = "dir" if target.is_dir else "file"
            # 資料夾的大小在寫紀錄之前先算好：搬進垃圾桶的那一刻，資料夾的上限看到的是「垃圾桶裡多了這麼多」，
            # 不會有一段時間資料夾裡的東西不見了、垃圾桶卻記 0（那段時間可以多放一份進來）。
            size, _files, cost = tree_stats(target.path)
            trash_id, slot = self._new_trash_slot()
            destination = os.path.join(slot, segments[-1])
            self._insert_trash_row(trash_id, segments, kind, size, cost, actor, "delete")
            try:
                os.mkdir(slot)
                self.own_writes.claim(segments, subtree=True)
                os.rename(target.path, destination)
            except OSError as exc:
                _rmdir_quietly(slot)
                self._delete_trash_row(trash_id)
                if isinstance(exc, FileNotFoundError):
                    raise NotFound("找不到：{where}", where=target.segments) from None
                raise Busy("有檔案正在被其他程式使用，稍後再試") from exc
            if kind == "dir":
                moved_size, _files, moved_cost = tree_stats(destination)
                if (moved_size, moved_cost) != (size, cost):  # 算完到搬走之間，資料夾裡又有變動
                    size, cost = moved_size, moved_cost
                    self.db.connection().execute(
                        "UPDATE trash SET size = ?, cost = ? WHERE id = ?", (size, cost, trash_id)
                    )
            self._forget_hashes(segments)
        self.events.record(actor, "delete", target.display, kind=kind, size=size, trash_id=trash_id)
        self._notify("deleted", segments)
        return {"path": target.display, "kind": kind, "size": size, "trash_id": trash_id}

    def mkdir(self, segments: Sequence[str], actor: str, *, check_space: bool = False) -> dict[str, object]:
        """建一個資料夾（上層不存在就一起建）。已經有同名的資料夾不算錯。

        check_space：跟上傳一樣先看空間上限與硬碟剩下的空間。擁有者不檢查：空間滿了還要能建資料夾來整理。"""
        segments = tuple(segments)
        if not segments:
            raise BadRequest("要指定資料夾的位置")
        with self._locks.hold(path_key(segments)):
            target = self.root.resolve(segments)
            if target.is_dir:
                return {"path": target.display, "created": False}
            if target.exists:
                raise Conflict("這個位置已經有同名的檔案")
            if check_space:
                cost = self.cost(segments, None)
                with self._space_lock:
                    self._check_space_locked(cost)
            self._ensure_dirs(segments)
        self.events.record(actor, "mkdir", target.display)
        self._notify("created", segments)
        return {"path": target.display, "created": True}

    def rename(self, segments: Sequence[str], new_name: str, actor: str) -> dict[str, object]:
        """改名（留在同一個資料夾裡）。只改大小寫也可以。"""
        segments = tuple(segments)
        check_segment(new_name)
        if not segments:
            raise Forbidden("不能改根目錄的名稱")
        return self._move(segments, segments[:-1] + (new_name,), actor, "rename")

    def move(self, segments: Sequence[str], folder: Sequence[str], actor: str) -> dict[str, object]:
        """搬到另一個資料夾（名稱不變）。folder 是空的代表搬到最上層。"""
        segments = tuple(segments)
        if not segments:
            raise Forbidden("不能搬動根目錄")
        destination = self.root.resolve(tuple(folder))
        if not destination.is_dir:
            raise NotFound("要搬去的資料夾不存在")
        return self._move(segments, tuple(folder) + (segments[-1],), actor, "move")

    def _move(self, old: tuple[str, ...], new: tuple[str, ...], actor: str, action: str) -> dict[str, object]:
        if path_key(new[: len(old)]) == path_key(old) and len(new) > len(old):
            raise Conflict("不能把資料夾搬進它自己裡面")
        same_item = path_key(old) == path_key(new)
        keys = sorted({path_key(old), path_key(new)})
        with contextlib.ExitStack() as stack:
            for key in keys:  # 照固定順序拿鎖，兩個方向相反的搬動不會互等
                stack.enter_context(self._locks.hold(key))
            source = self.root.resolve(old)
            if not source.exists:
                raise NotFound("找不到：{where}", where=source.segments)
            target = self.root.resolve(new)
            if target.exists and not same_item:
                raise Exists("{where} 已經有同名的項目", where=target.segments)
            if not self.root.resolve(new[:-1]).is_dir:
                raise NotFound("要放的資料夾不存在")
            self.own_writes.claim(old, subtree=True)
            self.own_writes.claim(new, subtree=True)
            try:
                os.rename(source.path, target.path)
            except FileNotFoundError:
                raise NotFound("找不到：{where}", where=source.segments) from None
            except FileExistsError:
                raise Exists("{where} 已經有同名的項目", where=target.segments) from None
            except OSError as exc:
                raise Busy("有檔案正在被其他程式使用，稍後再試") from exc
            self._forget_hashes(old)
        self.events.record(actor, action, source.display, to=join_path(new))
        self._notify("moved", old, new)
        return {"path": join_path(new), "from": source.display}

    def _notify(self, event: str, *args: tuple[str, ...]) -> None:
        for listener in list(self.listeners):
            try:
                getattr(listener, event)(*args)
            except Exception:
                log.exception("通知 %s（%s）失敗", event, listener)

    def _commit(self, upload: Upload, digest: str) -> dict[str, object]:
        trash_id: str | None = None
        try:
            # 舊檔的檢查碼在拿鎖之前先算好（大檔要算好幾秒），鎖裡通常只查快取。
            with contextlib.suppress(PathError):
                existing = self.root.resolve(upload.segments)
                if existing.is_file and existing.size == upload.size:
                    self._hash_or_none(existing)
            with self._locks.hold(path_key(upload.segments)):
                # 重新解析：上傳期間，上層資料夾可能被刪掉、被換成檔案或連結。
                target = self.root.resolve(upload.segments)
                if target.is_dir:
                    raise Conflict("這個位置已經有同名的資料夾")
                if target.is_file and not upload.overwrite:
                    raise Exists("上傳期間，這個位置出現了同名的檔案")
                if upload.make_parents:
                    self._ensure_parent_dirs(upload.segments)
                elif not self.root.resolve(upload.segments[:-1]).is_dir:
                    raise NotFound("要放的資料夾不存在了")
                self.own_writes.claim(upload.segments)
                unchanged = target.is_file and target.size == upload.size and self._hash_or_none(target) == digest
                if not unchanged and upload.before_store is not None:
                    # 拿著這個位置的鎖：例如上傳開始時內容相同、沒有預留資料夾的上限，
                    # 上傳期間原檔被刪掉或換掉，這次存進去就會增加用量，要在這裡照上限再檢查一次。
                    upload.before_store()
                if not unchanged and upload.from_internet:
                    self._mark(upload.tmp_path)  # 換到正式位置之前就標好：看得到檔案時標記一定已經在了
                if unchanged:
                    _remove_quietly(upload.tmp_path)
                    state = "unchanged"
                elif target.is_file:
                    trash_id = self._replace_into_trash(target, upload.tmp_path, upload.actor)
                    state = "replaced"
                else:
                    try:
                        os.rename(upload.tmp_path, target.path)
                        state = "created"
                    except FileExistsError:
                        # 上傳期間有人在同一個位置放了東西（例如用檔案總管）：允許覆蓋時當成覆蓋處理。
                        target = self.root.resolve(upload.segments)
                        if not target.is_file:
                            raise Conflict("這個位置已經有同名的資料夾") from None
                        if not upload.overwrite:
                            raise Exists("上傳期間，這個位置出現了同名的檔案") from None
                        trash_id = self._replace_into_trash(target, upload.tmp_path, upload.actor)
                        state = "replaced"
                st = os.stat(target.path)
                self._remember_hash(upload.segments, st, digest)
                if state != "unchanged":
                    # 還拿著這個位置的鎖、上傳的預留還沒放掉：資料夾的上限看到的用量沒有空檔。
                    self._grow(upload.segments, rules.item_cost(upload.size))
                    self._notify("uploaded", upload.segments, upload.size)
        finally:
            upload._release()
        display = join_path(upload.segments)
        self.events.record(upload.actor, "upload", display, size=upload.size, state=state, trash_id=trash_id)
        return {
            "path": display,
            "size": upload.size,
            "sha256": digest,
            "mtime": iso_from_ns(st.st_mtime_ns),
            "state": state,
            "trash_id": trash_id,
        }

    def _mark(self, path: str) -> None:
        """加上「從網路來的」標記。加不上去（例如雲端資料夾在 exFAT 的磁碟上）不影響存檔，記一次紀錄就好。"""
        try:
            _mark_from_internet(path)
        except OSError as exc:
            if not self._mark_problem_logged:
                self._mark_problem_logged = True
                log.warning("沒辦法替別人放的檔案加上「從網路來的」標記（之後不再重複記）：%s", exc)

    def _release(self, upload: Upload) -> None:
        with self._space_lock:
            self._reserved -= upload.cost
            self._active_tmp.discard(upload.tmp_path)

    def _replace_into_trash(self, target: Resolved, tmp_path: str, actor: str) -> str:
        """用新檔覆蓋舊檔，舊檔進垃圾桶。正式位置在任何時刻都有一個完整的檔案。"""
        trash_id, slot = self._new_trash_slot()
        destination = os.path.join(slot, target.segments[-1])
        self._insert_trash_row(
            trash_id, target.segments, "file", target.size, rules.item_cost(target.size), actor, "overwrite"
        )
        try:
            os.mkdir(slot)
        except OSError as exc:
            self._delete_trash_row(trash_id)
            raise Busy("垃圾桶暫時無法寫入，稍後再試") from exc

        # 先替舊檔在垃圾桶建一個硬連結，再把新檔原子地換上去：中間沒有「檔案不見」的空檔。
        try:
            os.link(target.path, destination)
            linked = True
        except OSError as exc:
            log.info("沒辦法替 %s 建硬連結，改用搬移：%s", target.display, exc)
            linked = False
        if linked:
            try:
                _replace_file(tmp_path, target.path)
                return trash_id
            except OSError as exc:
                log.info("沒辦法直接換掉 %s，改成先搬走舊檔：%s", target.display, exc)
                _remove_quietly(destination)

        # 先把舊檔搬進垃圾桶，再放新檔。中間有極短的時間這個位置沒有檔案。
        try:
            os.rename(target.path, destination)
        except OSError as exc:
            _rmdir_quietly(slot)
            self._delete_trash_row(trash_id)
            raise Busy("檔案正在被其他程式使用，稍後再試") from exc
        try:
            os.replace(tmp_path, target.path)
        except OSError as exc:
            try:
                os.rename(destination, target.path)
            except OSError:
                log.error("覆蓋 %s 失敗，舊檔留在垃圾桶 %s", target.display, trash_id)
            else:
                _rmdir_quietly(slot)
                self._delete_trash_row(trash_id)
            raise Busy("覆蓋失敗，稍後再試") from exc
        return trash_id

    def _ensure_parent_dirs(self, segments: Sequence[str]) -> None:
        self._ensure_dirs(tuple(segments)[:-1])

    def _ensure_dirs(self, segments: Sequence[str]) -> None:
        """一段一段建好 segments 的每一層資料夾，新建的算進用量。路上遇到檔案或連結就拒絕。"""
        current = self.root.path
        created = 0
        try:
            for depth, segment in enumerate(segments, start=1):
                current = os.path.join(current, segment)
                self.own_writes.claim(tuple(segments)[:depth])
                try:
                    os.mkdir(current)
                    created += 1
                except FileExistsError:
                    st = os.lstat(current)
                    if is_link(st):
                        raise Forbidden("阿舍雲不跟隨連結（符號連結、junction）") from None
                    if not stat.S_ISDIR(st.st_mode):
                        raise Conflict("路徑中有一段是檔案，不是資料夾") from None
                except (NotADirectoryError, FileNotFoundError):
                    raise Conflict("路徑中有一段是檔案，不是資料夾") from None
                except PermissionError:
                    raise Forbidden("沒有權限在這個位置建立資料夾") from None
        finally:
            if created:  # 建到一半失敗時，已經建好的那幾層也算
                self._grow(tuple(segments), created * rules.item_cost())

    def _check_space_locked(self, incoming: int) -> None:
        verdict = rules.check_space(
            used=self.settings.usage_bytes,
            reserved=self._reserved,
            incoming=incoming,
            quota=self.settings.quota_bytes,
            disk_free=self._disk_free(self.root.path) - self._scratch,
            min_free=self.settings.min_free_disk_bytes,
        )
        if not verdict.ok:
            error = QuotaExceeded if verdict.code == "quota_exceeded" else DiskFull
            raise error(verdict.message or "空間不足")

    # ------------------------------------------------------------ 檢查碼的快取

    def _known_hash(self, target: Resolved) -> str:
        """目前這個檔案的 SHA-256。大小與修改時間沒變就用快取，變了（例如你用檔案總管換過）就重算。"""
        key = path_key(target.segments)
        conn = self.db.connection()
        row = conn.execute("SELECT size, mtime_ns, sha256 FROM hashes WHERE path_key = ?", (key,)).fetchone()
        if row is not None and row["size"] == target.size and row["mtime_ns"] == target.mtime_ns:
            return str(row["sha256"])
        digest = hash_file(target.path)
        self._store_hash(key, target.size, target.mtime_ns, digest)
        return digest

    def file_hash(self, target: Resolved) -> str:
        """給 API 用的 SHA-256：讀不到時轉成可以告訴呼叫端的錯誤。"""
        if not target.is_file:
            raise NotFound("找不到檔案：{where}", where=target.segments)
        try:
            return self._known_hash(target)
        except FileNotFoundError:
            raise NotFound("找不到：{where}", where=target.segments) from None
        except OSError as exc:
            raise Busy("檔案正在被其他程式使用，稍後再試") from exc

    def _hash_or_none(self, target: Resolved) -> str | None:
        """同 _known_hash，但檔案讀不到（剛被刪、被別的程式鎖住）時回 None，當成「內容不同」。"""
        try:
            return self._known_hash(target)
        except OSError as exc:
            log.info("算不出 %s 的檢查碼：%s", target.display, exc)
            return None

    def _remember_hash(self, segments: Sequence[str], st: os.stat_result, digest: str) -> None:
        self._store_hash(path_key(segments), st.st_size, st.st_mtime_ns, digest)

    def _store_hash(self, key: str, size: int, mtime_ns: int, digest: str) -> None:
        self.db.connection().execute(
            "INSERT INTO hashes(path_key, size, mtime_ns, sha256) VALUES(?, ?, ?, ?) "
            "ON CONFLICT(path_key) DO UPDATE SET size = excluded.size, mtime_ns = excluded.mtime_ns, "
            "sha256 = excluded.sha256",
            (key, size, mtime_ns, digest),
        )

    def _forget_hashes(self, segments: Sequence[str]) -> None:
        key = path_key(segments)
        self.db.connection().execute(
            "DELETE FROM hashes WHERE path_key = ? OR substr(path_key, 1, ?) = ?",
            (key, len(key) + 1, key + "/"),
        )

    # ------------------------------------------------------------ 垃圾桶

    def _new_trash_slot(self) -> tuple[str, str]:
        while True:
            trash_id = secrets.token_hex(6)
            slot = extended(os.path.join(self.root.trash_dir, trash_id))
            if not os.path.lexists(slot):
                return trash_id, slot

    def _insert_trash_row(
        self, trash_id: str, segments: Sequence[str], kind: str, size: int, cost: int, actor: str, reason: str,
        *, deleted_at: dt.datetime | None = None,
    ) -> None:
        """size 是內容的大小（給人看）；cost 是算進用量多少（見 rules.item_cost），清掉時照它扣。"""
        self.db.connection().execute(
            "INSERT INTO trash(id, original_path, kind, size, cost, deleted_at, deleted_by, reason) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (trash_id, join_path(segments), kind, size, cost, to_iso(deleted_at or self._clock()), actor, reason),
        )

    def _delete_trash_row(self, trash_id: str) -> bool:
        """刪掉一筆垃圾桶紀錄。回傳這次有沒有真的刪到（別的行程可能剛刪掉同一筆）。"""
        cursor = self.db.connection().execute("DELETE FROM trash WHERE id = ?", (trash_id,))
        return cursor.rowcount > 0

    def trash_list(self) -> list[dict[str, object]]:
        rows = self.db.connection().execute(
            "SELECT id, original_path, kind, size, deleted_at, deleted_by, reason FROM trash "
            "ORDER BY deleted_at DESC"
        )
        return [dict(row) for row in rows]

    def trash_restore(
        self,
        trash_id: str,
        to_segments: Sequence[str] | None = None,
        *,
        actor: str,
        on_restored: Callable[[tuple[str, ...]], object] | None = None,
    ) -> dict[str, object]:
        """on_restored：真的救回來之後（還在鎖裡、通知分享與連結恢復之前）呼叫，參數是救回的位置。
        救回失敗（同名已存在、內容不完整等）就不會呼叫。"""
        # 用垃圾桶項目的編號鎖住：同一項不會一邊被救回、一邊被清掉（例如你按救回時，維護工作剛好在清過期的）。
        with self._locks.hold(f"trash:{trash_id}"):
            row = self._trash_row(trash_id)
            if row is None:
                raise NotFound(f"垃圾桶裡沒有 {trash_id}")
            segments = tuple(to_segments) if to_segments is not None else split_path(row["original_path"])
            if not segments:
                raise BadRequest("要指定救回的位置")
            slot = extended(os.path.join(self.root.trash_dir, trash_id))
            try:
                names = os.listdir(slot)
            except FileNotFoundError:
                names = []
            if len(names) != 1 or names[0].startswith(PURGING_PREFIX):
                raise Conflict(f"垃圾桶裡 {trash_id} 的內容不完整，沒辦法自動救回")
            source = os.path.join(slot, names[0])
            with self._locks.hold(path_key(segments)):
                target = self.root.resolve(segments)
                if target.exists:
                    raise Exists("{where} 已經有同名的項目，請指定其他位置", where=target.segments)
                self._ensure_parent_dirs(segments)
                self.own_writes.claim(segments, subtree=True)
                try:
                    os.rename(source, target.path)
                except OSError as exc:
                    raise Busy("救回失敗，稍後再試") from exc
                _rmdir_quietly(slot)
                self._delete_trash_row(trash_id)
                if on_restored is not None:
                    on_restored(segments)
        self.events.record(actor, "restore", target.display, trash_id=trash_id)
        self._notify("restored", segments)
        return {"path": target.display, "trash_id": trash_id, "kind": row["kind"], "size": row["size"]}

    def keep_copy(
        self, segments: Sequence[str], source: str, *, deleted_at: dt.datetime, actor: str, reason: str
    ) -> str | None:
        """把雲端資料夾外面的一份內容（檔案總管刪掉、進了資源回收筒的那一份）複製進垃圾桶，回傳垃圾桶的編號。

        只讀 source、不動它。先複製到暫存區、複製完才整份改名進垃圾桶並寫紀錄，所以垃圾桶裡不會有複製到一半的。
        硬碟剩下的空間扣掉這一份會低於下限時不複製（回 None）；空間上限不擋：被刪掉的東西本來就算在用量裡。
        記下的用量不加：檔案總管的刪除沒有減掉用量（要等下一次重新計算），刪掉＋複本進垃圾桶合起來剛好不變。
        """
        segments = tuple(segments)
        if not segments:
            return None
        try:
            kind = "dir" if os.path.isdir(source) else "file"
            os.stat(source)  # 讀不到的在這裡就放棄（tree_stats 會當成空的）
            size, _files, cost = tree_stats(extended(source))
        except OSError as exc:
            log.info("讀不到要留複本的 %s：%s", join_path(segments), exc)
            return None
        if self._disk_free(self.root.path) - size < self.settings.min_free_disk_bytes:
            log.warning("硬碟空間不夠，%s 沒有在垃圾桶留複本（%s）", join_path(segments), rules.format_bytes(size))
            return None
        staging = os.path.join(self.root.tmp_dir, secrets.token_hex(8) + ".copy")
        with self._space_lock:
            self._active_tmp.add(staging)
        try:
            os.mkdir(staging)
            inner = os.path.join(staging, segments[-1])
            if kind == "dir":
                shutil.copytree(extended(source), extended(inner), symlinks=True)
            else:
                shutil.copy2(extended(source), extended(inner))
            trash_id, slot = self._new_trash_slot()
            os.rename(extended(staging), slot)
        except OSError as exc:
            log.warning("%s 沒能在垃圾桶留複本：%s", join_path(segments), exc)
            with contextlib.suppress(OSError):
                shutil.rmtree(extended(staging), onexc=_clear_readonly_and_retry)
            return None
        finally:
            with self._space_lock:
                self._active_tmp.discard(staging)
        self._insert_trash_row(trash_id, segments, kind, size, cost, actor, reason, deleted_at=deleted_at)
        self._notify("deleted", segments)
        return trash_id

    def trash_purge_expired(self) -> int:
        retention = self.settings.trash_retention
        if retention is None:  # 0 天：不自動清
            return 0
        cutoff = to_iso(self._clock() - retention)
        rows = self.db.connection().execute("SELECT id FROM trash WHERE deleted_at < ?", (cutoff,)).fetchall()
        removed = sum(1 for row in rows if self._remove_trash_item(row["id"]))
        if removed:
            self._notify("trash_purged")
        return removed

    def trash_remove(self, trash_id: str, *, actor: str) -> dict[str, object]:
        """永久刪掉垃圾桶裡的一項。"""
        row = self._trash_row(trash_id)
        if row is None or not self._remove_trash_item(trash_id):
            raise NotFound(f"垃圾桶裡沒有 {trash_id}（或刪不掉，詳情在服務紀錄裡）")
        self._notify("trash_purged")
        self.events.record(actor, "purge", row["original_path"], trash_id=trash_id, size=row["size"])
        return {"trash_id": trash_id, "size": row["size"]}

    def trash_empty(self, *, actor: str) -> int:
        rows = self.db.connection().execute("SELECT id FROM trash").fetchall()
        removed = sum(1 for row in rows if self._remove_trash_item(row["id"]))
        self.events.record(actor, "empty_trash", None, removed=removed)
        if removed:
            self._notify("trash_purged")
        return removed

    def trash_source(self, trash_id: str) -> str | None:
        """垃圾桶裡這一項在磁碟上的位置（救回前比對分享、連結記的是不是同一個用）；不完整或不在了回 None。"""
        slot = extended(os.path.join(self.root.trash_dir, trash_id))
        try:
            names = os.listdir(slot)
        except OSError:
            return None
        if len(names) != 1 or names[0].startswith(PURGING_PREFIX):
            return None
        return os.path.join(slot, names[0])

    def _trash_row(self, trash_id: str):
        return self.db.connection().execute("SELECT * FROM trash WHERE id = ?", (trash_id,)).fetchone()

    def _remove_trash_item(self, trash_id: str) -> bool:
        """永久刪掉垃圾桶裡的一項。回傳是不是由這一次刪掉的。

        拿著這一項的鎖、在鎖裡重新讀紀錄：同一項同時被救回、清空或清過期時，只有一邊做得到，
        用量也只扣一次。
        """
        with self._locks.hold(f"trash:{trash_id}"):
            row = self._trash_row(trash_id)
            if row is None:
                return False
            slot = extended(os.path.join(self.root.trash_dir, trash_id))
            try:
                if os.path.lexists(slot):
                    # 先把裡面那一項改名做記號再刪：刪到一半失敗時，留下的是「看得出刪過」的殘骸，
                    # 不會被當成完整的項目救回去（救回來會少東西）。改名失敗就是什麼都還沒刪。
                    for name in os.listdir(slot):
                        if not name.startswith(PURGING_PREFIX):
                            os.rename(os.path.join(slot, name), os.path.join(slot, PURGING_PREFIX + name))
                    shutil.rmtree(slot, onexc=_clear_readonly_and_retry)
            except OSError as exc:
                log.warning("刪不掉垃圾桶裡的 %s（%s）：%s", trash_id, row["original_path"], exc)
                return False
            if not self._delete_trash_row(trash_id):
                return False
            self._add_usage(-trash_cost(row))
            return True

    def reconcile_trash(self, *, grace: dt.timedelta = RECONCILE_GRACE) -> None:
        """資料庫與垃圾桶資料夾對不起來的時候（例如當機、或你直接在檔案總管刪了垃圾桶裡的東西）。

        刪除的步驟是「先寫紀錄、再建資料夾、再搬進去」，跟請求同時跑的時候，
        剛開始的刪除看起來也像對不起來。所以只處理 grace 以前的；服務啟動時
        還沒有任何請求，grace 給 0。
        """
        now = self._clock()
        cutoff = to_iso(now - grace) or ""
        rows = self.db.connection().execute("SELECT id, original_path, deleted_at FROM trash").fetchall()
        known = set()
        for row in rows:
            known.add(row["id"])
            if row["deleted_at"] >= cutoff:
                continue
            slot = extended(os.path.join(self.root.trash_dir, row["id"]))
            try:
                names = os.listdir(slot)
            except FileNotFoundError:
                names = []
            except OSError:
                continue
            if not names:
                _rmdir_quietly(slot)
                self._delete_trash_row(row["id"])
                log.info("垃圾桶裡 %s（%s）已經不在了，移除這筆紀錄", row["id"], row["original_path"])
        # 反過來：資料夾在、紀錄不在（例如移除紀錄後刪資料夾失敗）。空的直接清掉；
        # 有東西的不動，只寫進服務紀錄，因為不知道它原本在哪裡。
        try:
            slots = os.listdir(self.root.trash_dir)
        except OSError:
            return
        for name in slots:
            if name in known:
                continue
            slot = os.path.join(self.root.trash_dir, name)
            try:
                st = os.stat(extended(slot))
                created = dt.datetime.fromtimestamp(getattr(st, "st_birthtime", st.st_mtime), dt.timezone.utc)
                if created > now - grace:
                    continue
                empty = not os.listdir(extended(slot))
            except OSError:
                continue
            if empty:
                _rmdir_quietly(extended(slot))
            else:
                log.warning("垃圾桶裡有沒有紀錄的項目：%s（請用檔案總管查看）", slot)

    # ------------------------------------------------------------ 用量

    def scan_usage(self) -> int:
        """把整個雲端資料夾（含垃圾桶，不含正在上傳的暫存檔）掃一次，結果寫回資料庫。

        掃描期間經過阿舍雲的寫入與清垃圾桶，掃完後加回去，不會被掃描結果蓋掉；
        掃描已經算到的那幾筆會多算一次（寧可多算），下一次掃描校正。
        掃了幾個檔案、花了多久寫進服務紀錄：資料夾很大時，實際要掃多久看紀錄就知道。
        """
        # 阿舍雲自己的資料夾裡只算垃圾桶的內容（每一項外面包的那層資料夾不算，跟刪除時記的一樣）。
        # 正在上傳的（暫存區與還沒傳完的續傳）不算：它們已經預留了，傳完才加進用量。
        internal = frozenset({os.path.normcase(extended(self.root.internal))})
        with self._scan_lock:  # 維護工作與「重新計算」同時按下時，一次只掃一份
            started = time.monotonic()
            with self._space_lock:
                self._scan_delta = 0
            try:
                _size, files, cost = tree_stats(extended(self.root.path), skip=internal)
                total = max(0, cost - rules.item_cost())  # 雲端資料夾本身不算
                with contextlib.suppress(FileNotFoundError), os.scandir(extended(self.root.trash_dir)) as slots:
                    for slot in slots:
                        _size, slot_files, slot_cost = tree_stats(slot.path)
                        files += slot_files
                        total += max(0, slot_cost - rules.item_cost())
            except BaseException:
                with self._space_lock:
                    self._scan_delta = None
                raise
            with self._space_lock:
                # 在同一把鎖裡覆蓋：覆蓋之後的增減照常加在新的值上。
                total += self._scan_delta or 0
                self._scan_delta = None
                self.settings.set_usage(max(0, total), self._clock())
        log.info(
            "用量掃描完成：%d 個檔案，%s，花了 %.1f 秒", files, rules.format_bytes(total), time.monotonic() - started
        )
        return total

    def _grow(self, segments: tuple[str, ...], cost: int) -> None:
        """經過阿舍雲放了東西在 segments：用量加上去，也告訴記著資料夾用量的人（folder_quota）。"""
        self._add_usage(cost)
        self._notify("grew", segments, cost)

    def _add_usage(self, delta: int) -> None:
        with self._space_lock:
            self.settings.add_usage(delta)
            if self._scan_delta is not None:
                self._scan_delta += delta

    def is_identical(self, segments: Sequence[str], size: int, sha256: str) -> bool:
        """位置上已經是內容完全一樣的檔案（存了也不會有變動）。"""
        with contextlib.suppress(PathError):
            target = self.root.resolve(segments)
            return target.is_file and target.size == size and self._hash_or_none(target) == sha256
        return False

    def usage_report(self, *, with_trash: bool = False) -> dict[str, object]:
        used = self.settings.usage_bytes
        quota = self.settings.quota_bytes
        with self._space_lock:
            reserved = self._reserved
        report: dict[str, object] = {
            "used": used,
            "reserved": reserved,
            "quota": quota,
            "quota_gb": self.settings.quota_gb,
            "over_quota": used > quota,
            "scanned_at": to_iso(self.settings.usage_scanned_at),
            "disk_free": self._disk_free(self.root.path),
            "min_free": self.settings.min_free_disk_bytes,
        }
        if with_trash:
            count, size = self.db.connection().execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM trash").fetchone()
            report["trash_count"], report["trash_size"] = int(count), int(size)
        return report


def _validate_size(size: object) -> None:
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise BadRequest(f"檔案大小要是 0 以上的整數：{size!r}")
