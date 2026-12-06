"""垃圾桶與「在檔案總管刪掉的東西」。

救回只從阿舍雲的垃圾桶（.arthur-drive\\trash）。經過阿舍雲刪的（網頁、程式、阿舍雲管理、被蓋掉的舊版本）
本來就進垃圾桶；在檔案總管刪的，Windows 搬進資源回收筒，監看收到「這個項目不見了」時（explorer.py），
RecycleKeeper 到資源回收筒找到那一份，**只讀、複製**一份進垃圾桶。資源回收筒裡的東西永遠不改、不刪、
也不從那裡救回：阿舍雲只管自己的垃圾桶。

資源回收筒：`<磁碟>:\\$Recycle.Bin\\<使用者的 SID>\\` 裡，每個項目是一對檔案，`$I…`（版本、大小、刪除時間、
原本的完整路徑）與 `$R…`（內容本身，資料夾就是整個資料夾）。

找不到那一份時（Shift+Delete、檔案太大直接永久刪除、服務沒在跑時刪的）就不留複本：這些本來就救不回來，
跟阿舍雲無關。
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import queue
import threading
from collections.abc import Callable

from arthur_drive_host.core.paths import INTERNAL_DIR_NAME, PathError, check_segment, extended, join_path, path_key, split_path
from arthur_drive_host.storage import PURGING_PREFIX, BadRequest, Exists, Storage, StorageError
from arthur_drive_host.timeutil import from_iso, utcnow

log = logging.getLogger(__name__)

TRASH = "trash"
SOURCE_NAME = "阿舍雲垃圾桶"
EXPLORER = "explorer"
"""垃圾桶紀錄的 deleted_by 與 reason：在檔案總管刪的。"""
EVENT_MATCH_WINDOW = dt.timedelta(minutes=10)
"""資源回收筒裡刪除時間差多少以內的才算同一筆（留複本時、從活動紀錄救回時）。"""
FIND_ATTEMPTS = 3
FIND_RETRY_SECONDS = 2.0
"""資源回收筒的 `$I` 偶爾比監看的通知晚一點寫好：找不到時隔一下再找，最多這麼多次。"""
MAX_INFO_BYTES = 64 * 1024
_FILETIME_EPOCH = dt.datetime(1601, 1, 1, tzinfo=dt.timezone.utc)


class Gone(StorageError):
    """刪掉的東西內容已經不在了，救不回來。"""

    status, code = 410, "gone"


def parse_info(data: bytes) -> tuple[int, dt.datetime, str] | None:
    """`$I` 檔：(大小, 刪除時間, 原本的完整路徑)。看不懂的格式回 None。

    版本 1（Vista–8.1）：8 位元組版本、8 位元組大小、8 位元組 FILETIME、固定 260 個 UTF-16 字元的路徑。
    版本 2（Windows 10 起）：前三個欄位相同，接著 4 位元組的路徑長度（字元數，含結尾的 NUL）與路徑。
    """
    if len(data) < 24:
        return None
    version = int.from_bytes(data[0:8], "little")
    size = int.from_bytes(data[8:16], "little", signed=True)
    filetime = int.from_bytes(data[16:24], "little")
    if version == 1:
        raw = data[24 : 24 + 520]
    elif version == 2 and len(data) >= 28:
        length = int.from_bytes(data[24:28], "little")
        raw = data[28 : 28 + length * 2]
    else:
        return None
    path = raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0]
    if not path:
        return None
    try:
        deleted_at = _FILETIME_EPOCH + dt.timedelta(microseconds=filetime // 10)
    except OverflowError:
        return None
    return max(0, size), deleted_at, path


def build_info(path: str, size: int, deleted_at: dt.datetime) -> bytes:
    """產生版本 2 的 `$I` 內容（測試用：在臨時資料夾裡做一個假的資源回收筒）。"""
    delta = deleted_at.astimezone(dt.timezone.utc) - _FILETIME_EPOCH
    filetime = (delta.days * 86_400 + delta.seconds) * 10_000_000 + delta.microseconds * 10
    name = (path + "\x00").encode("utf-16-le")
    return (
        (2).to_bytes(8, "little") + size.to_bytes(8, "little") + filetime.to_bytes(8, "little")
        + (len(name) // 2).to_bytes(4, "little") + name
    )


def default_bin_dirs(data_root: str) -> list[str]:
    """雲端資料夾所在磁碟上，目前使用者的資源回收筒。網路磁碟、沒有資源回收筒的磁碟回空清單。"""
    if os.name != "nt":
        return []
    from arthur_drive_host.winapi import current_user_sid

    drive = os.path.splitdrive(data_root)[0]
    if not drive or drive.startswith("\\\\"):
        return []
    folder = os.path.join(drive + "\\", "$Recycle.Bin", current_user_sid())
    return [folder] if os.path.isdir(folder) else []


def relative_segments(data_root: str, original: str) -> tuple[str, ...] | None:
    """資源回收筒記的完整路徑 → 雲端資料夾裡的段落；不在雲端資料夾裡（或在 .arthur-drive 裡）回 None。"""
    root = os.path.normcase(os.path.normpath(data_root)).rstrip("\\/")
    full = os.path.normpath(original)
    if not os.path.normcase(full).startswith(root + os.sep):
        return None
    segments = tuple(part for part in full[len(root) + 1 :].split(os.sep) if part)
    if not segments or segments[0].casefold() == INTERNAL_DIR_NAME:
        return None
    try:
        for segment in segments:
            check_segment(segment)
    except PathError:
        return None
    return segments


class RecycleKeeper:
    """在檔案總管刪掉的項目：到資源回收筒找那一份，複製一份進阿舍雲垃圾桶。

    監看執行緒只把位置交過來（submit），複製在自己的執行緒做，大資料夾不會卡住監看。
    沒事做時等在佇列上，不輪詢。資源回收筒只讀。
    """

    def __init__(
        self,
        storage: Storage,
        *,
        bin_dirs: Callable[[], list[str]] | None = None,
        clock: Callable[[], dt.datetime] = utcnow,
        retry_seconds: float = FIND_RETRY_SECONDS,
    ) -> None:
        self.storage = storage
        self._bin_dirs = bin_dirs or (lambda: default_bin_dirs(storage.root.path))
        self._clock = clock
        self._retry = retry_seconds
        self._queue: queue.Queue[tuple[tuple[str, ...], dt.datetime] | None] = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._copied: dict[str, None] = {}  # 已經留過複本的 `$I`（同一份不留兩次），只記最近的

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="recycle-keeper", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._thread is None:
            return
        self._stop.set()
        self._queue.put(None)
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            log.warning("留複本的執行緒 10 秒內沒有停下來（可能正在複製大資料夾）")
        self._thread = None

    def submit(self, segments: tuple[str, ...]) -> None:
        self._queue.put((tuple(segments), self._clock()))

    def _run(self) -> None:
        while not self._stop.is_set():
            job = self._queue.get()
            if job is None:
                break
            try:
                self.keep(*job)
            except Exception:
                log.exception("替 %s 留複本失敗", join_path(job[0]))

    def keep(self, segments: tuple[str, ...], noticed_at: dt.datetime) -> str | None:
        """找到就複製進垃圾桶並回傳垃圾桶的編號；找不到回 None（不另外提示）。"""
        for attempt in range(FIND_ATTEMPTS):
            found = self.find(segments, noticed_at)
            if found is not None:
                info_name, content, deleted_at = found
                trash_id = self.storage.keep_copy(
                    segments, content, deleted_at=deleted_at, actor=EXPLORER, reason=EXPLORER
                )
                if trash_id is not None:
                    self._copied[info_name] = None
                    while len(self._copied) > 1000:
                        self._copied.pop(next(iter(self._copied)))
                    log.info("在檔案總管刪掉的 %s 在垃圾桶留了一份", join_path(segments))
                return trash_id
            if attempt + 1 < FIND_ATTEMPTS and self._stop.wait(self._retry):
                return None
        log.info("資源回收筒裡找不到 %s（可能是永久刪除），沒有留複本", join_path(segments))
        return None

    def find(self, segments: tuple[str, ...], noticed_at: dt.datetime) -> tuple[str, str, dt.datetime] | None:
        """資源回收筒裡原本在這個位置、刪除時間最接近 noticed_at 的那一份：(`$I` 名稱, `$R` 的路徑, 刪除時間)。"""
        key = path_key(segments)
        best: tuple[dt.timedelta, str, str, dt.datetime] | None = None
        for folder in self._safe_bin_dirs():
            try:
                names = [entry.name for entry in os.scandir(folder) if entry.name.startswith("$I")]
            except OSError as exc:
                log.info("讀不到資源回收筒 %s：%s", folder, exc)
                continue
            for name in names:
                if name in self._copied:
                    continue
                try:
                    with open(os.path.join(folder, name), "rb") as handle:
                        parsed = parse_info(handle.read(MAX_INFO_BYTES))
                except OSError:
                    continue
                if parsed is None:
                    continue
                _, deleted_at, original = parsed
                relative = relative_segments(self.storage.root.path, original)
                if relative is None or path_key(relative) != key:
                    continue
                gap = abs(deleted_at - noticed_at)
                if gap > EVENT_MATCH_WINDOW:
                    continue
                content = os.path.join(folder, "$R" + name[2:])
                if not os.path.lexists(content):
                    continue
                if best is None or gap < best[0]:
                    best = (gap, name, content, deleted_at)
        return None if best is None else best[1:]

    def _safe_bin_dirs(self) -> list[str]:
        try:
            return self._bin_dirs()
        except OSError as exc:
            log.info("找不到資源回收筒：%s", exc)
            return []


class DeletedItems:
    """阿舍雲管理的垃圾桶頁：清單與救回，只有阿舍雲的垃圾桶。"""

    def __init__(self, storage: Storage) -> None:
        self.storage = storage

    def list(self) -> list[dict[str, object]]:
        """照刪除時間由新到舊。"""
        items = [self._trash_item(row) for row in self.storage.trash_list()]
        items.sort(key=lambda item: str(item["deleted_at"]), reverse=True)
        return items

    def _trash_item(self, row: dict[str, object]) -> dict[str, object]:
        slot = extended(os.path.join(self.storage.root.trash_dir, str(row["id"])))
        try:
            names = os.listdir(slot)
            restorable = len(names) == 1 and not names[0].startswith(PURGING_PREFIX)
        except OSError:
            restorable = False
        return {
            "id": f"{TRASH}:{row['id']}",
            "source": TRASH,
            "source_name": SOURCE_NAME,
            "original_path": row["original_path"],
            "name": split_path(str(row["original_path"]))[-1] if row["original_path"] else "",
            "kind": row["kind"],
            "size": row["size"],
            "deleted_at": row["deleted_at"],
            "deleted_by": row["deleted_by"],
            "reason": row["reason"],
            "restorable": restorable,
            "problem": None if restorable else "垃圾桶裡的內容不完整，沒辦法自動救回",
        }

    # ------------------------------------------------------------ 救回

    def restore(
        self,
        item_id: str,
        *,
        rename: bool = False,
        actor: str,
        on_restored: Callable[[tuple[str, ...]], object] | None = None,
    ) -> dict[str, object]:
        """救回一項。原位置已經有同名的項目時：rename=False 丟 Exists（附建議的新名稱），True 就用那個名稱救回。
        on_restored 見 Storage.trash_restore（真的救回來才呼叫）。"""
        source, _, key = str(item_id).partition(":")
        if source != TRASH:
            raise BadRequest(f"不認得的項目：{item_id!r}")
        row = self.storage._trash_row(key)
        if row is None:
            raise Gone("這一項已經從阿舍雲的垃圾桶清掉了，救不回來")
        segments = split_path(row["original_path"])
        # 建議的新名稱是在鎖外面算的：兩項同時「改名救回」到同一個位置時可能算出同一個名稱，
        # 後到的會撞名，那就再算一次（這時前一個已經救回來，會算出下一個名稱）。
        for attempt in range(5):
            target = self._free_target(segments, rename=rename)
            try:
                result = self.storage.trash_restore(
                    key, target if target != segments else None, actor=actor, on_restored=on_restored
                )
            except Exists:
                if not rename or attempt == 4:
                    raise
                continue
            return {**result, "source": TRASH, "renamed": target != segments}
        raise AssertionError("unreachable")

    def _free_target(self, segments: tuple[str, ...], *, rename: bool) -> tuple[str, ...]:
        """原位置空著就用原位置；有同名的：rename 時找一個「名稱 (救回)」的新名稱，否則丟 Exists。"""
        if not segments:
            raise BadRequest("要指定救回的位置")
        if not self.storage.root.resolve(segments).exists:
            return segments
        if not rename:
            raise self._exists(segments)
        return self._suggest(segments)

    def _suggest(self, segments: tuple[str, ...]) -> tuple[str, ...]:
        name = segments[-1]
        stem, dot, extension = name.rpartition(".")
        if not dot or not stem:
            stem, extension, dot = name, "", ""
        for number in range(1, 1000):
            label = "救回" if number == 1 else f"救回 {number}"
            candidate = segments[:-1] + (f"{stem} ({label}){dot}{extension}",)
            try:
                if not self.storage.root.resolve(candidate).exists:
                    return candidate
            except PathError:
                break
        raise Exists(f"{join_path(segments)} 已經有同名的項目，也找不到可以用的新名稱")

    def _exists(self, segments: tuple[str, ...]) -> Exists:
        suggestion = self._suggest(segments)
        return Exists(
            f"原本的位置已經有同名的「{segments[-1]}」。要改名成「{suggestion[-1]}」救回嗎？",
            suggested_name=suggestion[-1],
            suggested_path=join_path(suggestion),
        )

    # ------------------------------------------------------------ 從活動紀錄救回

    def find_for_event(self, event: dict[str, object]) -> str:
        """活動紀錄裡的一筆刪除（或覆蓋）→ 對應的垃圾桶編號。找不到時丟錯誤，說明為什麼。"""
        action, actor, path = event.get("action"), str(event.get("actor") or ""), str(event.get("path") or "")
        detail = event.get("detail") or {}
        assert isinstance(detail, dict)
        trash_id = detail.get("trash_id")
        if action in ("delete", "upload") and trash_id:
            if self.storage._trash_row(str(trash_id)) is None:
                raise Gone("這一筆刪掉（或被蓋掉）的東西已經從阿舍雲的垃圾桶清掉了，救不回來")
            return f"{TRASH}:{trash_id}"
        if action == "upload":
            raise BadRequest("這一筆上傳沒有蓋掉任何東西，沒有可以救回的舊版本")
        if actor == EXPLORER and action == "delete_many":
            raise BadRequest("這一筆是一次刪掉的很多個項目：請到「垃圾桶」頁，一項一項救回")
        if actor == EXPLORER and action == "delete":
            return f"{TRASH}:{self._explorer_copy(path, from_iso(str(event.get('at') or '')))}"
        if action == "delete":
            raise Gone("這一筆刪除沒有記下垃圾桶的編號，救不回來")
        raise BadRequest("這一筆不是刪除，沒有東西可以救回")

    def _explorer_copy(self, path: str, at: dt.datetime | None) -> str:
        """在檔案總管刪的那一筆：垃圾桶裡原本在同一個位置、刪除時間最接近的複本。"""
        key = path_key(split_path(path))
        best: tuple[dt.timedelta, str] | None = None
        for row in self.storage.trash_list():
            if row["reason"] != EXPLORER or path_key(split_path(str(row["original_path"]))) != key:
                continue
            deleted = from_iso(str(row["deleted_at"]))
            gap = abs(deleted - at) if deleted and at else EVENT_MATCH_WINDOW
            if gap <= EVENT_MATCH_WINDOW and (best is None or gap < best[0]):
                best = (gap, str(row["id"]))
        if best is None:
            raise Gone(
                "垃圾桶裡沒有這一筆的複本：可能已經從垃圾桶清掉、已經救回，或是當初沒有進 Windows 資源回收筒"
                "（用 Shift+Delete 或檔案太大直接永久刪除）"
            )
        return best[1]

    def restore_event(
        self,
        event: dict[str, object],
        *,
        rename: bool,
        actor: str,
        on_restored: Callable[[tuple[str, ...]], object] | None = None,
    ) -> dict[str, object]:
        item_id = self.find_for_event(event)
        return {**self.restore(item_id, rename=rename, actor=actor, on_restored=on_restored), "id": item_id}
