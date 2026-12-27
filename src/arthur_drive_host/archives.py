"""網頁的批次下載：選好的檔案與資料夾打包成一個 zip，好了再用一次性的下載票拿。

- 開始之前先算壓縮前的總大小，超過「網頁打包下載的上限」就拒絕（什麼都不做）。算的時候要整個走過選的資料夾，
  所以先登記「正在打包」再算，個數與時間也有上限（MAX_FILES、COLLECT_SECONDS）。
- 暫存放在雲端資料夾的 .arthur-drive\\tmp\\archives（用量掃描不算暫存區；硬碟的空間要先留好，
  不夠就跟上傳一樣回 disk_full）。下載完、失敗、或做好 READY_TTL 沒人拿就刪掉。
- 同一個人同時只能有一個在打包，擁有者以外的人加起來最多 MAX_BUILDING 個；打好還沒拿的最多留 READY_PER_OWNER 個，再開新的就先刪最舊的。
  不然一個人（例如公開連結的訪客）一個接一個打包，每個都留一小時，就能把硬碟佔到只剩最低保留量
  （tells_check 2026-12-18；使用者同意這個行為改變）。
- zip 裡的路徑相對於所在的資料夾，檔名用 UTF-8（zipfile 遇到非 ASCII 的名稱會自己設 UTF-8 旗標），
  大檔用 ZIP64。已經壓縮過的格式（相片、影片、壓縮檔）直接存（STORED），其他的壓縮（DEFLATED）。
- 不跟隨連結（symlink、junction）。
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import os
import secrets
import stat
import threading
import time
import zipfile
from collections.abc import Callable, Sequence

from arthur_drive_host.core.paths import is_link
from arthur_drive_host.storage import BadRequest, Busy, Conflict, NotFound, Storage, StorageError

log = logging.getLogger(__name__)

READY_TTL = 3600.0
"""做好之後多久沒人拿就刪掉（秒）。"""
READY_PER_OWNER = 2
"""同一個人打好、還沒拿的最多留幾個（網頁打好就會開始下載，通常一個也不會留）。"""
FINISHED_KEEP = 600.0
"""失敗、已經拿走的，狀態留多久讓網頁讀得到（秒）。"""
MAX_NAMES = 10_000
MAX_FILES = 100_000
"""一次打包最多幾個檔案（與空的資料夾）。"""
COLLECT_SECONDS = 15.0
"""走過選的資料夾、算總大小最多花幾秒。要比用戶端等回應的時間（20 秒）短，才來得及告訴對方。"""
MAX_BUILDING = 2
"""擁有者以外的人加起來同時最多幾個在打包：讀檔與壓縮都很吃這台電腦。"""
CHUNK = 1024 * 1024
STORED_EXTENSIONS = frozenset(
    """
    jpg jpeg png gif webp avif heic heif bmp mp4 mov m4v mkv webm avi mp3 m4a aac ogg opus flac
    zip 7z rar gz tgz bz2 xz zst cab jar apk dmg iso docx xlsx pptx odt ods odp epub pdf
    """.split()
)


class ArchiveTooLarge(StorageError):
    status, code = 413, "archive_too_large"


class ArchiveBusy(StorageError):
    status, code = 409, "archive_busy"


@dataclasses.dataclass
class Archive:
    id: str
    owner: str
    """發起的人（user:<信箱> 或 link:<編號>:<信箱>）：只有他看得到、拿得到。"""
    actor: str
    zip_name: str
    total: int
    """壓縮前的合計大小。"""
    count: int
    """名單裡選了幾項（給紀錄用）。"""
    path: str
    state: str = "building"
    done: int = 0
    error: str | None = None
    finished_at: float | None = None
    reserved: bool = False
    place: tuple = ()
    """呼叫端自己要記的位置（網頁入口記空間與資料夾，換票時用）。"""
    by_owner: bool = False
    """是擁有者開的（不算在 MAX_BUILDING 裡）。"""

    def to_dict(self) -> dict[str, object]:
        return {"state": self.state, "done": self.done, "total": self.total, "error": self.error}


class Archives:
    def __init__(
        self,
        storage: Storage,
        *,
        limit_bytes: Callable[[], int],
        monotonic: Callable[[], float] = time.monotonic,
        start_thread: bool = True,
    ) -> None:
        self.storage = storage
        self.directory = os.path.join(storage.root.tmp_dir, "archives")
        self._limit_bytes = limit_bytes
        self._monotonic = monotonic
        self._start_thread = start_thread
        self._lock = threading.Lock()
        self._archives: dict[str, Archive] = {}

    # ------------------------------------------------------------ 開始

    def start(
        self,
        *,
        owner: str,
        actor: str,
        base: Sequence[str],
        names: Sequence[str],
        zip_name: str,
        place: tuple = (),
        by_owner: bool = False,
    ) -> Archive:
        """base 是所在資料夾（雲端資料夾裡的完整位置），names 是裡面選的項目。by_owner：擁有者開的。
        zip_name：好幾個一起打包時的檔名；只選一個資料夾時用那個資料夾的名稱。"""
        base = tuple(base)
        if not isinstance(names, (list, tuple)) or not names:
            raise BadRequest("names 要是不是空的清單")
        if len(names) > MAX_NAMES:
            raise BadRequest(f"一次最多 {MAX_NAMES} 項")
        if len(set(names)) != len(names) or not all(isinstance(name, str) for name in names):
            raise BadRequest("names 裡要是不重複的名稱")
        if any("/" in name for name in names):
            raise BadRequest("names 只放名稱，不放路徑")
        self.purge()
        archive_id = secrets.token_urlsafe(16)
        path = os.path.join(self.directory, archive_id + ".zip")
        archive = Archive(archive_id, owner, actor, zip_name, 0, len(names), path, place=place, by_owner=by_owner)
        with self._lock:
            building = [item for item in self._archives.values() if item.state == "building"]
            if any(item.owner == owner for item in building):
                raise ArchiveBusy("你已經有一個在打包了，等它好了再試")
            if not by_owner and sum(not item.by_owner for item in building) >= MAX_BUILDING:
                raise Busy("現在有別人在打包，請稍後再試", retry_after=15)
            self._archives[archive_id] = archive  # 先占住位置，再去走資料夾
        try:
            files = self._plan(base, names)
            if len(names) == 1 and self.storage.resolve((*base, names[0])).is_dir:
                archive.zip_name = f"{names[0]}.zip"  # 只打包一個資料夾：用它自己的名稱
            total = sum(size for _arc, _path, size in files)
            limit = self._limit_bytes()
            if total > limit:
                raise ArchiveTooLarge(
                    f"選的檔案加起來太大：上限 {_fmt(limit)}，這次選了 {_fmt(total)}",
                    limit=limit,
                    size=total,
                )
            with self._lock:
                ready = sorted(
                    (item for item in self._archives.values() if item.owner == owner and item.state == "ready"),
                    key=lambda item: item.finished_at or 0.0,
                )
                evicted = ready[: max(0, len(ready) - READY_PER_OWNER + 1)]
                for item in evicted:
                    item.state = "expired"
                    item.finished_at = self._monotonic()
                # 先留硬碟空間（壓縮後不會比壓縮前大太多；不夠就跟上傳一樣回 disk_full）。
                self.storage.reserve_scratch(total)
                archive.total, archive.reserved = total, True
            for item in evicted:
                self._drop_file(item)
            os.makedirs(self.directory, exist_ok=True)
            self.storage.claim_tmp(path)
        except BaseException:
            with self._lock:
                self._archives.pop(archive_id, None)
            self._drop_file(archive)
            raise
        if self._start_thread:
            threading.Thread(target=self._build, args=(archive, files), name="archive", daemon=True).start()
        else:
            self._build(archive, files)
        return archive

    def _plan(self, base: tuple[str, ...], names: Sequence[str]) -> list[tuple[str, str | None, int]]:
        """要放進 zip 的每一個檔案（見 _collect）。太多、太久就拒絕：這段時間占著請求的執行緒。"""
        deadline = self._monotonic() + COLLECT_SECONDS

        def check(count: int) -> None:
            if count > MAX_FILES or self._monotonic() > deadline:
                raise ArchiveTooLarge("裡面的檔案太多，一次打包不完，請分成幾次下載")

        targets = []
        for name in names:
            target = self.storage.resolve((*base, name))  # 會檢查名稱（不能是 ..、阿舍雲自己的資料夾）
            if not target.exists:
                raise NotFound(f"找不到：{name}")
            targets.append((name, target.path))
            check(len(targets))
        files = []
        for item in _collect(targets):
            files.append(item)
            check(len(files))
        return files

    def _build(self, archive: Archive, files: list[tuple[str, str | None, int]]) -> None:
        try:
            with zipfile.ZipFile(archive.path, "w", allowZip64=True) as zf:
                for arcname, path, size in files:
                    method = zipfile.ZIP_STORED if _extension(arcname) in STORED_EXTENSIONS else zipfile.ZIP_DEFLATED
                    if path is None:  # 空的資料夾
                        zf.writestr(zipfile.ZipInfo(arcname + "/"), b"")
                        continue
                    info = zipfile.ZipInfo.from_file(path, arcname)
                    info.compress_type = method
                    with open(path, "rb") as source, zf.open(info, "w", force_zip64=size > 0x7FFFFFFF) as target:
                        while True:
                            chunk = source.read(CHUNK)
                            if not chunk:
                                break
                            target.write(chunk)
                            with self._lock:
                                archive.done += len(chunk)
            with self._lock:
                archive.state = "ready"
                archive.done = archive.total
                archive.finished_at = self._monotonic()
        except Exception as exc:  # noqa: BLE001  打包失敗：告訴網頁，暫存刪掉
            log.warning("打包失敗：%s", exc)
            with self._lock:
                archive.state = "failed"
                archive.error = "打包失敗（檔案可能正在被使用或剛被移走），請再試一次"
                archive.finished_at = self._monotonic()
            self._drop_file(archive)

    # ------------------------------------------------------------ 查詢與下載

    def get(self, archive_id: str, owner: str) -> Archive:
        with self._lock:
            archive = self._archives.get(archive_id)
        if archive is None or archive.owner != owner:
            raise NotFound("找不到這個打包（可能已經過期或拿走了）")
        return archive

    def require_ready(self, archive_id: str, owner: str) -> Archive:
        archive = self.get(archive_id, owner)
        if archive.state != "ready":
            raise Conflict("還沒打包好")
        return archive

    def open(self, archive_id: str):
        """下載票兌換時：打開做好的 zip。回傳 (archive, 檔案)；拿走之後（on_close）呼叫 taken。"""
        with self._lock:
            archive = self._archives.get(archive_id)
            if archive is None or archive.state != "ready":
                raise NotFound("這個打包已經過期或拿走了，請重新打包")
            archive.state = "taken"
            archive.finished_at = self._monotonic()
        try:
            return archive, open(archive.path, "rb")
        except OSError:
            self._drop_file(archive)
            raise NotFound("這個打包已經不在了，請重新打包") from None

    def taken(self, archive: Archive) -> None:
        self._drop_file(archive)

    # ------------------------------------------------------------ 清理

    def purge(self) -> int:
        """做好太久沒人拿的刪掉；結束很久的狀態也忘掉。"""
        now = self._monotonic()
        stale: list[Archive] = []
        with self._lock:
            for archive_id, archive in list(self._archives.items()):
                if archive.finished_at is None:
                    continue
                age = now - archive.finished_at
                if archive.state == "ready" and age > READY_TTL:
                    archive.state = "expired"
                    stale.append(archive)
                elif archive.state in ("failed", "taken", "expired") and age > FINISHED_KEEP:
                    del self._archives[archive_id]
        for archive in stale:
            self._drop_file(archive)
        return len(stale)

    def _drop_file(self, archive: Archive) -> None:
        with contextlib.suppress(OSError):
            os.remove(archive.path)
        self.storage.release_tmp(archive.path)
        with self._lock:
            reserved, archive.reserved = archive.reserved, False
        if reserved:
            self.storage.release_scratch(archive.total)

    def close(self) -> None:
        with self._lock:
            archives = list(self._archives.values())
            self._archives.clear()
        for archive in archives:
            if archive.state != "building":
                self._drop_file(archive)


def _collect(targets: Sequence[tuple[str, str]]):
    """(zip 裡的路徑, 檔案的位置或 None＝空資料夾, 大小)。不跟隨連結。"""
    for name, path in targets:
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if is_link(st):
            continue
        if not stat.S_ISDIR(st.st_mode):
            yield name, path, st.st_size
            continue
        stack = [(name, path)]
        while stack:
            arc, current = stack.pop()
            try:
                with os.scandir(current) as iterator:
                    entries = sorted(iterator, key=lambda entry: entry.name)
            except OSError:
                continue
            if not entries:
                yield arc, None, 0
            for entry in entries:
                try:
                    entry_stat = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if is_link(entry_stat):
                    continue
                child = f"{arc}/{entry.name}"
                if stat.S_ISDIR(entry_stat.st_mode):
                    stack.append((child, entry.path))
                else:
                    yield child, entry.path, entry_stat.st_size


def _extension(name: str) -> str:
    _, dot, ext = name.rpartition(".")
    return ext.lower() if dot else ""


def _fmt(size: int) -> str:
    from arthur_drive_host.core import rules

    return rules.format_bytes(size)
