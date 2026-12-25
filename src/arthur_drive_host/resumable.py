"""可以續傳的上傳（App 用）：斷線後問服務收到哪裡，再從那裡接著送。

做法照 tus 1.0（https://tus.io/protocols/resumable-upload）的核心：先開一個上傳（宣告位置、大小、SHA-256），
用 HEAD 問 Upload-Offset，用 PATCH 從那個位置接著送。全部收到之後才核對檢查碼，再走跟一般上傳同一段的提交
（覆蓋時舊檔進垃圾桶、用量、通知資料夾上限）。

- 收到一半的內容放在雲端資料夾的 .arthur-drive\\uploads 裡（<編號>.part 與 <編號>.json），服務重新啟動後還在。
- 開上傳時就把整個大小預留在空間上限裡，直到傳完、取消或過期；別的上傳不會把位置搶光。
- 7 天沒有送任何東西就清掉（rules.RESUMABLE_IDLE）；開了之後一個 byte 都沒送到的，24 小時就清掉（rules.RESUMABLE_EMPTY_IDLE）。
- 擁有者以外的人，還沒傳完的上傳宣告的大小加起來有上限（create 的 pending_limit），只開不送不能占住空間。
- 正在收內容時取消：先標成取消、馬上回應，那一段收完（或斷掉）時才刪檔、放掉預留。
- 每次送都重新檢查權限（權限可能在傳到一半時被收回），而且只有開這個上傳的人（同一個帳號、同一條連結）能接著送。
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import hashlib
import json
import logging
import os
import re
import secrets
import threading
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, BinaryIO

from arthur_drive_host.core import rules
from arthur_drive_host.storage import BadRequest, Busy, ChecksumMismatch, Conflict, Incomplete, NotFound, Storage, StorageError
from arthur_drive_host.timeutil import from_iso, to_iso, utcnow

if TYPE_CHECKING:
    from arthur_drive_host.folder_quota import FolderQuotas

log = logging.getLogger(__name__)

CHUNK = 1024 * 1024
ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


class OffsetMismatch(StorageError):
    """送來的位置跟服務收到的不一樣：用戶端照回應裡的 offset 重新送。"""

    status, code = 409, "offset_mismatch"


class TooManyUploads(StorageError):
    status, code = 429, "too_many_uploads"


class PendingTooLarge(StorageError):
    """還沒傳完的上傳加起來太大：先傳完或取消一些（跟 too_many_uploads 一樣，用戶端稍後再試）。"""

    status, code = 429, "pending_too_large"


@dataclasses.dataclass
class Pending:
    """一個還沒傳完的上傳。"""

    id: str
    owner: str
    """開這個上傳的人：user:<信箱> 或 link:<連結編號>:<信箱>。只有同一個人能接著送。"""
    actor: str
    space: str
    path: str
    """空間裡的位置（給用戶端看、每次送時重新檢查權限用）。"""
    segments: tuple[str, ...]
    """開上傳時算出來的雲端資料夾裡的完整位置；提交前會照權限重新算一次。"""
    size: int
    sha256: str
    overwrite: bool
    make_parents: bool
    created_at: str
    updated_at: str
    offset: int = 0
    folder_limited: bool = False
    """經由可以編輯的連結開的：資料夾上限從開始就預留，一直留到傳完、取消或過期。"""
    share_group: int | None = None
    """1.0 以前經由分享開的：那一組的編號（那一組有設空間上限時，跟連結一樣從開始就預留）。"""
    share_email: str | None = None
    """經由分享（或分享給的權限比連結高時經由連結）開的：這個人每一組涵蓋這個位置、設了上限的分享都預留。"""
    folder_keys: tuple[str, ...] = ()
    """預留在哪些資料夾（只在記憶體，不存檔；啟動時重新算）。"""
    cost: int = 0
    """預留了多少（只在記憶體，不存檔；見 Storage.cost）。放掉時要一樣多。"""
    released: bool = False
    """預留已經放掉了（只在記憶體，不存檔）。取消、提交、清掉可能同時發生，預留只能放一次。"""

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "path": self.path,
            "size": self.size,
            "offset": self.offset,
            "sha256": self.sha256,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": to_iso(self.expires_at()),
        }

    def expires_at(self) -> dt.datetime:
        """什麼時候清掉：一個 byte 都還沒收到的從開的時候算 24 小時（送空的內容不會延長），其他的從最後一次送算 7 天。"""
        if self.offset == 0 and self.size > 0:
            return (from_iso(self.created_at) or utcnow()) + rules.RESUMABLE_EMPTY_IDLE
        return (from_iso(self.updated_at) or utcnow()) + rules.RESUMABLE_IDLE


class ResumableUploads:
    def __init__(
        self, storage: Storage, *, clock: Callable[[], dt.datetime] = utcnow, folder_quotas: FolderQuotas | None = None
    ) -> None:
        self.storage = storage
        self.folder_quotas = folder_quotas
        self.directory = os.path.join(storage.root.internal, "uploads")
        os.makedirs(self.directory, exist_ok=True)
        self._clock = clock
        self._guard = threading.Lock()
        self._pending: dict[str, Pending] = {}
        self._opening: dict[str, tuple[str, int]] = {}  # 正在開（還沒放進 _pending）的上傳：id → (owner, 大小)，數每人上限時也要算
        self._busy: set[str] = set()
        self._cancelled: set[str] = set()  # 正在收內容時被取消的：那一段結束時才刪檔、放掉預留

    # ------------------------------------------------------------ 啟動與維護

    def load(self) -> None:
        """服務啟動時呼叫：讀回上次沒傳完的，重新預留空間；過期或壞掉的清掉。"""
        loaded = 0
        for name in sorted(os.listdir(self.directory)):
            stem, ext = os.path.splitext(name)
            if ext != ".json" or not ID_PATTERN.match(stem):
                if ext not in (".json", ".part") or not ID_PATTERN.match(stem):
                    self._remove_quietly(os.path.join(self.directory, name))
                continue
            try:
                with open(os.path.join(self.directory, name), encoding="utf-8") as handle:
                    data = json.load(handle)
                for name_in_memory in ("folder_keys", "cost", "released"):
                    data.pop(name_in_memory, None)
                pending = Pending(**{**data, "segments": tuple(data["segments"])})
                pending.offset = os.path.getsize(self._part(stem))
            except (OSError, ValueError, TypeError, KeyError):
                log.warning("續傳的上傳 %s 讀不回來，清掉", stem)
                self._remove_files(stem)
                continue
            if pending.offset > pending.size:
                self._remove_files(stem)
                continue
            try:
                pending.cost = self.storage.cost(pending.segments, pending.size)
                self.storage.reserve(pending.cost, check=False)
            except StorageError:
                self._remove_files(stem)
                continue
            limits = self._limits(pending.segments, pending.folder_limited, pending.share_group, pending.share_email)
            if limits:
                pending.folder_keys = tuple(self.folder_quotas.reserve(pending.segments, pending.cost, limits, check=False))
            self._pending[stem] = pending
            loaded += 1
        # 只有 .part 沒有 .json 的（寫到一半當機）：沒有用了。
        for name in os.listdir(self.directory):
            stem, ext = os.path.splitext(name)
            if ext == ".part" and stem not in self._pending:
                self._remove_quietly(os.path.join(self.directory, name))
        if loaded:
            log.info("讀回 %d 個還沒傳完的上傳", loaded)
        self.purge_expired()

    def purge_expired(self) -> int:
        now = self._clock()
        with self._guard:
            expired = [
                pending
                for pending in self._pending.values()
                if pending.id not in self._busy and pending.expires_at() <= now
            ]
            for pending in expired:
                del self._pending[pending.id]
        for pending in expired:
            self._discard(pending)
        if expired:
            log.info("清掉 %d 個過期的上傳（%d 天沒動，或開了 %d 小時都沒送任何內容）", len(expired),
                     rules.RESUMABLE_IDLE.days, rules.RESUMABLE_EMPTY_IDLE.total_seconds() // 3600)
        return len(expired)

    def close(self) -> None:
        """服務停止：放掉預留（檔案留著，下次啟動讀回來）。"""
        with self._guard:
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            self._release_space(item)

    # ------------------------------------------------------------ 開、查、取消

    def create(
        self,
        *,
        owner: str,
        actor: str,
        space: str,
        path: str,
        segments: tuple[str, ...],
        size: int,
        sha256: str,
        overwrite: bool,
        make_parents: bool,
        folder_limited: bool = False,
        share_group: int | None = None,
        share_email: str | None = None,
        pending_limit: int | None = None,
    ) -> Pending:
        """pending_limit：這個人還沒傳完的上傳（含這一個）宣告的大小加起來的上限；None 是不限（擁有者）。"""
        if not re.fullmatch(r"[0-9a-f]{64}", sha256 or ""):
            raise BadRequest("sha256 要是 64 個十六進位字元")
        upload_id = secrets.token_hex(16)
        # 維護工作一天才跑一次：開新的之前先清掉已經過期的（只看記憶體裡的清單），過期的預留不會擋住新的上傳。
        self.purge_expired()
        # 數與佔位在同一個鎖裡：同時開很多個時，先數再加的話每個都會看到「還沒滿」。
        with self._guard:
            sizes = [item.size for item in self._pending.values() if item.owner == owner] + [
                item_size for item_owner, item_size in self._opening.values() if item_owner == owner
            ]
            if len(sizes) >= rules.RESUMABLE_PER_OWNER:
                raise TooManyUploads(f"還沒傳完的上傳太多（最多 {rules.RESUMABLE_PER_OWNER} 個），先傳完或取消一些")
            if pending_limit is not None and sum(sizes) + size > pending_limit:
                raise PendingTooLarge(
                    f"還沒傳完的上傳加起來太大（最多 {rules.format_bytes(pending_limit)}），先傳完或取消一些",
                    retry_after=60,
                )
            self._opening[upload_id] = (owner, size)
        try:
            return self._create(
                upload_id, owner=owner, actor=actor, space=space, path=path, segments=segments, size=size,
                sha256=sha256, overwrite=overwrite, make_parents=make_parents, folder_limited=folder_limited,
                share_group=share_group, share_email=share_email,
            )
        finally:
            with self._guard:
                self._opening.pop(upload_id, None)

    def _create(
        self, upload_id: str, *, owner: str, actor: str, space: str, path: str, segments: tuple[str, ...], size: int,
        sha256: str, overwrite: bool, make_parents: bool, folder_limited: bool, share_group: int | None,
        share_email: str | None = None,
    ) -> Pending:
        self.storage.check_destination(segments, size, make_parents=make_parents, overwrite=overwrite)
        cost = self.storage.cost(segments, size)
        folder_keys: tuple[str, ...] = ()
        limits = self._limits(segments, folder_limited, share_group, share_email)
        if limits:
            # 資料夾上限在開的時候就預留（不是傳完才查）：不然同時開很多個再一起傳完，每個都會看到「還放得下」。
            folder_keys = tuple(self.folder_quotas.reserve(segments, cost, limits))
        try:
            self.storage.reserve(cost)
        except BaseException:
            if folder_keys:
                self.folder_quotas.release(folder_keys, cost)
            raise
        now = to_iso(self._clock()) or ""
        pending = Pending(
            id=upload_id,
            owner=owner,
            actor=actor,
            space=space,
            path=path,
            segments=tuple(segments),
            size=size,
            sha256=sha256,
            overwrite=overwrite,
            make_parents=make_parents,
            created_at=now,
            updated_at=now,
            folder_limited=folder_limited,
            share_group=share_group,
            share_email=share_email,
            folder_keys=folder_keys,
            cost=cost,
        )
        try:
            open(self._part(pending.id), "xb").close()
            self._save(pending)
        except OSError:
            self._release_space(pending)
            self._remove_files(pending.id)
            raise
        with self._guard:
            self._pending[pending.id] = pending
        return pending

    def get(self, upload_id: str, owner: str) -> Pending:
        with self._guard:
            pending = self._pending.get(upload_id) if ID_PATTERN.match(upload_id or "") else None
        if pending is None or pending.owner != owner:
            raise NotFound("找不到這個上傳（可能已經傳完、取消，或超過 7 天沒動被清掉了）")
        return pending

    def cancel(self, upload_id: str, owner: str) -> None:
        """取消。正在收內容時不等它：先從清單拿掉並標成取消（之後查、接著送都是「找不到」），
        那一段收完或斷掉時（_hold 結束時）才刪檔、放掉預留。"""
        pending = self.get(upload_id, owner)
        with self._guard:
            if self._pending.pop(pending.id, None) is None:
                raise NotFound("找不到這個上傳（可能已經傳完或取消了）")
            if pending.id in self._busy:
                self._cancelled.add(pending.id)
                return
            self._busy.add(pending.id)
        try:
            self._discard(pending)
        finally:
            with self._guard:
                self._busy.discard(pending.id)

    # ------------------------------------------------------------ 接著送

    def append(self, pending: Pending, offset: int, length: int, stream: BinaryIO) -> int:
        """從 offset 接著寫 length 個 bytes。連線中途斷掉時，收到的部分照樣留著（回傳新的位置之前先寫進磁碟）。"""
        with self._hold(pending):
            if offset != pending.offset:
                raise OffsetMismatch(f"位置不對：服務已經收到 {pending.offset} bytes", offset=pending.offset)
            if length < 0 or offset + length > pending.size:
                raise BadRequest("送來的內容超過宣告的大小")
            remaining = length
            failure: BaseException | None = None
            with open(self._part(pending.id), "r+b") as handle:
                handle.seek(offset)
                try:
                    while remaining > 0:
                        if pending.id in self._cancelled:
                            break  # 收的途中被取消：不再讀，_hold 結束時刪檔
                        chunk = stream.read(min(CHUNK, remaining))
                        if not chunk:
                            break
                        handle.write(chunk)
                        remaining -= len(chunk)
                except Exception as exc:  # 連線斷了：收到的部分留著
                    failure = exc
                handle.flush()
                os.fsync(handle.fileno())
                handle.truncate()
                pending.offset = handle.tell()
            if pending.id in self._cancelled:
                raise NotFound("這個上傳已經取消了")
            pending.updated_at = to_iso(self._clock()) or pending.updated_at
            self._save(pending)
            if failure is not None or remaining:
                raise Incomplete(f"上傳中斷：已經收到 {pending.offset} bytes，可以從那裡接著送", offset=pending.offset)
            return pending.offset

    def finish(
        self, pending: Pending, segments: tuple[str, ...], *, from_internet: bool = False
    ) -> dict[str, object]:
        """全部收到之後：核對檢查碼、存進正式位置。segments 是送最後一段時照權限重新算的位置。
        from_internet：見 Storage.begin_upload。"""
        with self._hold(pending):
            if pending.offset != pending.size:
                raise Incomplete(f"還沒傳完：收到 {pending.offset} / {pending.size} bytes", offset=pending.offset)
            if tuple(segments) != pending.segments:
                raise Conflict("上傳期間，這個位置的權限或空間變了，請重新上傳")
            part = self._part(pending.id)
            digest = _sha256_of(part)
            if digest != pending.sha256:
                with self._guard:
                    self._pending.pop(pending.id, None)
                self._discard(pending)
                raise ChecksumMismatch("收到的內容跟宣告的 SHA-256 不符，沒有存入，請重新上傳")
            released = False

            def release() -> None:
                nonlocal released
                if not released:
                    released = True
                    with self._guard:
                        self._pending.pop(pending.id, None)
                    self._release_space(pending)
                    self._remove_quietly(self._meta(pending.id))
                    self._remove_quietly(part)

            if pending.id in self._cancelled:
                raise NotFound("這個上傳已經取消了")
            # 提交失敗（例如上傳期間出現同名的檔案、資料夾被刪）時 release 也會被呼叫：這個上傳就結束了，
            # 用戶端照錯誤處理（例如問要不要覆蓋）後重新開一個上傳。
            return self.storage.commit_prepared(
                pending.segments,
                pending.size,
                digest,
                pending.actor,
                part,
                make_parents=pending.make_parents,
                overwrite=pending.overwrite,
                release=release,
                from_internet=from_internet,
            )

    # ------------------------------------------------------------ 內部

    @contextlib.contextmanager
    def _hold(self, pending: Pending) -> Iterator[None]:
        with self._guard:
            if pending.id in self._busy:
                # 用戶端斷線重連時，服務這邊舊的連線可能還在等資料（最多到連線逾時）：
                # 回 503 busy 讓用戶端稍後再試，不要當成被拒絕而放棄。
                raise Busy("這個上傳還在接收上一段內容，稍後再試", retry_after=10)
            if pending.id not in self._pending:
                raise NotFound("找不到這個上傳（可能已經傳完或取消了）")
            self._busy.add(pending.id)
        try:
            yield
        finally:
            with self._guard:
                self._busy.discard(pending.id)
                cancelled = pending.id in self._cancelled
                self._cancelled.discard(pending.id)
            if cancelled:
                # 收內容的途中被取消了：現在才刪（收的時候檔案還開著）。提交已經成功的話，release 放過預留了，不會放兩次。
                self._discard(pending)

    def _discard(self, pending: Pending) -> None:
        self._release_space(pending)
        self._remove_files(pending.id)

    def _limits(
        self, segments: tuple[str, ...], via_link: bool, share_group: int | None, share_email: str | None = None
    ) -> list:
        if self.folder_quotas is None or not (via_link or share_group is not None or share_email):
            return []
        return self.folder_quotas.limits_for(segments, via_link=via_link, share_group=share_group, share_email=share_email)

    def _release_space(self, pending: Pending) -> None:
        with self._guard:
            if pending.released:
                return
            pending.released = True
        self.storage.release(pending.cost)
        if pending.folder_keys and self.folder_quotas is not None:
            self.folder_quotas.release(pending.folder_keys, pending.cost)
            pending.folder_keys = ()

    def _save(self, pending: Pending) -> None:
        data = dataclasses.asdict(pending)
        for name in ("offset", "folder_keys", "cost", "released"):
            data.pop(name)
        data["segments"] = list(pending.segments)
        tmp = self._meta(pending.id) + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, self._meta(pending.id))

    def _part(self, upload_id: str) -> str:
        return os.path.join(self.directory, upload_id + ".part")

    def _meta(self, upload_id: str) -> str:
        return os.path.join(self.directory, upload_id + ".json")

    def _remove_files(self, upload_id: str) -> None:
        for path in (self._part(upload_id), self._meta(upload_id), self._meta(upload_id) + ".tmp"):
            self._remove_quietly(path)

    @staticmethod
    def _remove_quietly(path: str) -> None:
        with contextlib.suppress(FileNotFoundError):
            try:
                os.remove(path)
            except OSError as exc:
                if not isinstance(exc, FileNotFoundError):
                    log.warning("刪不掉 %s：%s", path, exc)


def _sha256_of(path: str) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(CHUNK):
            hasher.update(chunk)
    return hasher.hexdigest()
