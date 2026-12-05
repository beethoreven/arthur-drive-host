"""刪掉的東西：阿舍雲的垃圾桶與 Windows 的資源回收筒合成一份清單、同一個「救回」。

不管是經過阿舍雲刪的（網頁、程式、阿舍雲管理、被蓋掉的舊版本，進 .arthur-drive\\trash），
還是在檔案總管刪的（進資源回收筒），都從阿舍雲管理的「刪掉的東西」頁、或活動紀錄的那一筆救回。

資源回收筒：`<磁碟>:\\$Recycle.Bin\\<使用者的 SID>\\` 裡，每個項目是一對檔案，`$I…`（版本、大小、刪除時間、
原本的完整路徑）與 `$R…`（內容本身，資料夾就是整個資料夾）。只列原本在雲端資料夾裡的；救回是把 `$R`
改名回原本的位置、刪掉 `$I`，跟檔案總管的「還原」結果相同。資源回收筒裡的其他東西不動、也不清。

救不回來時照實說：內容已經不在（資源回收筒被清了、檔案太大當初直接永久刪除、Shift+Delete、
阿舍雲的垃圾桶被清掉）、原位置已經有同名的項目（可以改名救回，例如「報告 (救回).docx」）。
上層資料夾不見了就自動重建。
"""

from __future__ import annotations

import datetime as dt
import logging
import os
from collections.abc import Callable

from arthur_drive_host.core.paths import INTERNAL_DIR_NAME, PathError, check_segment, extended, join_path, path_key, split_path
from arthur_drive_host.storage import BadRequest, Busy, Exists, Storage, StorageError, tree_size
from arthur_drive_host.timeutil import from_iso, to_iso

log = logging.getLogger(__name__)

TRASH, RECYCLE = "trash", "recycle"
SOURCE_NAMES = {TRASH: "阿舍雲垃圾桶", RECYCLE: "Windows 資源回收筒"}
EVENT_MATCH_WINDOW = dt.timedelta(minutes=10)
"""從活動紀錄救回檔案總管刪掉的東西時，資源回收筒裡刪除時間差多少以內的才算同一筆。"""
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


class DeletedItems:
    def __init__(self, storage: Storage, *, bin_dirs: Callable[[], list[str]] | None = None) -> None:
        self.storage = storage
        self._bin_dirs = bin_dirs or (lambda: default_bin_dirs(storage.root.path))

    # ------------------------------------------------------------ 清單

    def list(self) -> list[dict[str, object]]:
        """兩個來源合在一起，照刪除時間由新到舊。"""
        items = [self._trash_item(row) for row in self.storage.trash_list()]
        items.extend(self._recycle_items())
        items.sort(key=lambda item: str(item["deleted_at"]), reverse=True)
        return items

    def _trash_item(self, row: dict[str, object]) -> dict[str, object]:
        slot = extended(os.path.join(self.storage.root.trash_dir, str(row["id"])))
        try:
            restorable = len(os.listdir(slot)) == 1
        except OSError:
            restorable = False
        return {
            "id": f"{TRASH}:{row['id']}",
            "source": TRASH,
            "source_name": SOURCE_NAMES[TRASH],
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

    def _recycle_items(self) -> list[dict[str, object]]:
        found = []
        for folder in self._safe_bin_dirs():
            try:
                names = [entry.name for entry in os.scandir(folder) if entry.name.startswith("$I")]
            except OSError as exc:
                log.info("讀不到資源回收筒 %s：%s", folder, exc)
                continue
            for name in names:
                item = self._recycle_item(folder, name)
                if item is not None:
                    found.append(item)
        return found

    def _safe_bin_dirs(self) -> list[str]:
        try:
            return self._bin_dirs()
        except OSError as exc:
            log.info("找不到資源回收筒：%s", exc)
            return []

    def _recycle_item(self, folder: str, info_name: str) -> dict[str, object] | None:
        try:
            with open(os.path.join(folder, info_name), "rb") as handle:
                parsed = parse_info(handle.read(MAX_INFO_BYTES))
        except OSError:
            return None
        if parsed is None:
            return None
        size, deleted_at, original = parsed
        segments = self._relative(original)
        if segments is None:
            return None
        content = os.path.join(folder, "$R" + info_name[2:])
        try:
            st = os.lstat(content)
            kind = "dir" if os.path.isdir(content) else "file"
            restorable = True
        except OSError:
            st, kind, restorable = None, None, False
        return {
            "id": f"{RECYCLE}:{info_name}",
            "source": RECYCLE,
            "source_name": SOURCE_NAMES[RECYCLE],
            "original_path": join_path(segments),
            "name": segments[-1],
            "kind": kind,
            "size": size if st is None or kind == "dir" else st.st_size,
            "deleted_at": to_iso(deleted_at),
            "deleted_by": "explorer",
            "reason": "explorer",
            "restorable": restorable,
            "problem": None if restorable else "內容已經不在資源回收筒裡（可能被清掉了）",
        }

    def _relative(self, original: str) -> tuple[str, ...] | None:
        """資源回收筒記的完整路徑 → 雲端資料夾裡的段落；不在雲端資料夾裡（或在 .arthur-drive 裡）回 None。"""
        root = os.path.normcase(os.path.normpath(self.storage.root.path))
        full = os.path.normpath(original)
        if not os.path.normcase(full).startswith(root.rstrip("\\/") + os.sep):
            return None
        relative = full[len(root.rstrip("\\/")) + 1 :]
        segments = tuple(part for part in relative.split(os.sep) if part)
        if not segments or segments[0].casefold() == INTERNAL_DIR_NAME:
            return None
        try:
            for segment in segments:
                check_segment(segment)
        except PathError:
            return None
        return segments

    # ------------------------------------------------------------ 救回

    def restore(self, item_id: str, *, rename: bool = False, actor: str) -> dict[str, object]:
        """救回一項。原位置已經有同名的項目時：rename=False 丟 Exists（附建議的新名稱），True 就用那個名稱救回。"""
        source, _, key = str(item_id).partition(":")
        if source == TRASH:
            return self._restore_trash(key, rename=rename, actor=actor)
        if source == RECYCLE:
            return self._restore_recycle(key, rename=rename, actor=actor)
        raise BadRequest(f"不認得的項目：{item_id!r}")

    def _restore_trash(self, trash_id: str, *, rename: bool, actor: str) -> dict[str, object]:
        row = self.storage._trash_row(trash_id)
        if row is None:
            raise Gone("這一項已經從阿舍雲的垃圾桶清掉了，救不回來")
        segments = split_path(row["original_path"])
        target = self._free_target(segments, rename=rename)
        result = self.storage.trash_restore(trash_id, target if target != segments else None, actor=actor)
        return {**result, "source": TRASH, "renamed": target != segments}

    def _restore_recycle(self, info_name: str, *, rename: bool, actor: str) -> dict[str, object]:
        if not info_name.startswith("$I") or os.sep in info_name or "/" in info_name:
            raise BadRequest(f"不認得的項目：{info_name!r}")
        for folder in self._safe_bin_dirs():
            if os.path.exists(os.path.join(folder, info_name)):
                break
        else:
            raise Gone("資源回收筒裡已經沒有這一項了（可能被清掉，或已經從檔案總管還原）")
        item = self._recycle_item(folder, info_name)
        if item is None:
            raise Gone("資源回收筒裡這一項讀不懂，或原本不在雲端資料夾裡")
        if not item["restorable"]:
            raise Gone(str(item["problem"]))
        segments = split_path(str(item["original_path"]))
        content = os.path.join(folder, "$R" + info_name[2:])
        storage = self.storage
        with storage._locks.hold(f"recycle:{info_name}"):
            target_segments = self._free_target(segments, rename=rename)
            with storage._locks.hold(path_key(target_segments)):
                target = storage.root.resolve(target_segments)
                if target.exists:
                    raise self._exists(target_segments)
                storage._ensure_parent_dirs(target_segments)
                storage.own_writes.claim(target_segments, subtree=True)
                try:
                    os.rename(content, target.path)
                except FileNotFoundError:
                    raise Gone("內容已經不在資源回收筒裡（可能剛被清掉）") from None
                except OSError as exc:
                    raise Busy("救回失敗（檔案可能正在被其他程式使用），稍後再試") from exc
                try:
                    os.remove(os.path.join(folder, info_name))
                except OSError as exc:
                    log.warning("救回了 %s，但刪不掉資源回收筒裡的 %s：%s", target.display, info_name, exc)
            # 資源回收筒不在雲端資料夾裡，用量沒算到它；救回來就算進去。
            size = tree_size(extended(target.path))
            storage._add_usage(size)
        storage.events.record(actor, "restore", target.display, source=RECYCLE, size=size)
        storage._notify("restored", target_segments)
        return {
            "path": target.display,
            "kind": item["kind"],
            "size": size,
            "source": RECYCLE,
            "renamed": target_segments != segments,
        }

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
        """活動紀錄裡的一筆刪除（或覆蓋）→ 對應的「刪掉的東西」編號。找不到時丟錯誤，說明為什麼。"""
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
        if actor == "explorer" and action == "delete_many":
            raise BadRequest("這一筆是一次刪掉的很多個項目：請到「刪掉的東西」頁，一項一項救回")
        if actor == "explorer" and action == "delete":
            at = from_iso(str(event.get("at") or ""))
            key = path_key(split_path(path))
            best: tuple[dt.timedelta, str] | None = None
            for item in self._recycle_items():
                if path_key(split_path(str(item["original_path"]))) != key:
                    continue
                deleted = from_iso(str(item["deleted_at"]))
                gap = abs(deleted - at) if deleted and at else EVENT_MATCH_WINDOW
                if gap <= EVENT_MATCH_WINDOW and (best is None or gap < best[0]):
                    best = (gap, str(item["id"]))
            if best is None:
                raise Gone(
                    "Windows 資源回收筒裡找不到這一筆。可能資源回收筒已經清掉、已經從檔案總管還原，"
                    "或是當初就沒有進資源回收筒（檔案太大直接永久刪除、用 Shift+Delete 刪的）"
                )
            return best[1]
        if action == "delete":
            raise Gone("這一筆刪除沒有記下垃圾桶的編號，救不回來")
        raise BadRequest("這一筆不是刪除，沒有東西可以救回")

    def restore_event(self, event: dict[str, object], *, rename: bool, actor: str) -> dict[str, object]:
        item_id = self.find_for_event(event)
        return {**self.restore(item_id, rename=rename, actor=actor), "id": item_id}
