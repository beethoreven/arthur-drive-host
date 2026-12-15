"""檔案總管（或任何直接動雲端資料夾的程式）做的改動，寫進活動紀錄。

服務用 ReadDirectoryChangesW 監看整個雲端資料夾（winapi.DirectoryChanges）。記的人一律是擁有者，
活動紀錄的 actor 是 explorer（阿舍雲管理顯示成「你（在檔案總管）」）：能直接碰到這個資料夾的只有這台電腦上的你。

- 服務自己的寫入不重複記：storage 動手前先登記（OwnWrites.claim），監看收到時對掉；.arthur-drive 整個略過。
- 同一個位置在 MERGE_WINDOW 秒內的事件合併成一筆：存檔軟體常見的「寫暫存檔→刪舊檔→暫存檔改名」記成一筆「修改」，
  暫存檔本身（出現又消失）不記；資料夾本身的「修改」（裡面有東西變動時都會有）不記。
- 跨資料夾的搬動，Windows 回報成「這裡刪除、那裡新增」：同一批裡名稱相同的配成一筆「移動」。
- 一次拖進（或刪掉）很多東西時：資料夾底下的項目併進資料夾那一筆，同一個資料夾裡超過 BULK_THRESHOLD 筆
  記成一筆「新增 N 個項目」，不會一個檔案一筆。
- 刪除另外交給 on_deleted（一個項目一次）：服務到資源回收筒找那一份、複製進阿舍雲垃圾桶（見 recycle.py）。
- 看不到的時候照實記一筆「這段期間的改動沒有記到」（explorer_missed）：監看的緩衝區溢位、服務沒在跑
  （關機、服務停了）、監看出錯停下來。不假裝完整。
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import os
import threading
import time
from collections.abc import Callable, Sequence

from arthur_drive_host.core.paths import INTERNAL_DIR_NAME, DataRoot, join_path, path_key
from arthur_drive_host.db import Events
from arthur_drive_host.timeutil import to_iso, utcnow

log = logging.getLogger(__name__)

ACTOR = "explorer"
CLAIM_TTL = 10.0
"""服務登記「接下來這個位置是我改的」之後，這麼多秒內監看到的事件都算服務自己的。"""
MERGE_WINDOW = 2.0
"""同一個位置的事件，安靜這麼多秒之後才整理成一筆（暫存檔換名、連續寫入合併在一起）。"""
BULK_THRESHOLD = 20
"""同一個資料夾裡同一批新增（或刪除）超過這麼多筆，記成一筆「N 個項目」。"""

ADDED, REMOVED, MODIFIED, RENAMED_OLD, RENAMED_NEW = 1, 2, 3, 4, 5


class OwnWrites:
    """服務自己即將做的改動。storage 在搬檔、改名、建資料夾之前登記，監看收到事件時查這裡。"""

    def __init__(self, *, monotonic: Callable[[], float] = time.monotonic, ttl: float = CLAIM_TTL) -> None:
        self._monotonic = monotonic
        self._ttl = ttl
        self._lock = threading.Lock()
        self._claims: list[tuple[tuple[str, ...], bool, float]] = []

    def claim(self, segments: Sequence[str], *, subtree: bool = False) -> None:
        """subtree：底下的東西也算（搬動、刪除整個資料夾時，Windows 只回報資料夾本身，但保險起見一起算）。"""
        keys = tuple(segment.casefold() for segment in segments)
        now = self._monotonic()
        with self._lock:
            self._claims = [claim for claim in self._claims if claim[2] > now]
            self._claims.append((keys, subtree, now + self._ttl))

    def claimed(self, segments: Sequence[str]) -> bool:
        keys = tuple(segment.casefold() for segment in segments)
        now = self._monotonic()
        with self._lock:
            for claim, subtree, expires in self._claims:
                if expires <= now:
                    continue
                if claim == keys or (subtree and keys[: len(claim)] == claim):
                    return True
        return False


@dataclasses.dataclass
class Change:
    """整理好、要寫進活動紀錄的一筆。action：add、delete、modify、rename、move、add_many、delete_many。"""

    action: str
    segments: tuple[str, ...]
    to: tuple[str, ...] | None = None
    kind: str | None = None
    count: int = 1
    items: list[tuple[str, ...]] = dataclasses.field(default_factory=list)
    """刪除（delete、delete_many）：被刪掉的最上層項目，一個一個（給垃圾桶留複本用）。"""


@dataclasses.dataclass
class _Pending:
    segments: tuple[str, ...]
    existed: bool
    exists: bool
    first_at: float
    last_at: float
    renamed_from: str | None = None
    renamed_to: str | None = None


class ChangeAggregator:
    """把 ReadDirectoryChangesW 的原始事件整理成活動紀錄的幾筆。純計算，可以單獨測試。

    is_dir 回答「現在這個位置是不是資料夾」（整理時才問：被刪掉的問不到，所以刪除不標種類）。
    """

    def __init__(
        self,
        is_dir: Callable[[tuple[str, ...]], bool],
        *,
        merge_window: float = MERGE_WINDOW,
        bulk_threshold: int = BULK_THRESHOLD,
    ) -> None:
        self._is_dir = is_dir
        self._window = merge_window
        self._bulk = bulk_threshold
        self._pending: dict[str, _Pending] = {}
        self._last_rename_old: str | None = None

    @property
    def has_pending(self) -> bool:
        return bool(self._pending)

    def clear(self) -> None:
        self._pending.clear()
        self._last_rename_old = None

    def feed(self, action: int, segments: tuple[str, ...], now: float) -> None:
        if not segments:
            return
        key = path_key(segments)
        item = self._pending.get(key)
        before = action in (REMOVED, MODIFIED, RENAMED_OLD)  # 第一次看到時，這個位置原本有沒有東西
        if item is None:
            item = self._pending[key] = _Pending(segments, existed=before, exists=before, first_at=now, last_at=now)
        item.last_at = now
        if action in (ADDED, RENAMED_NEW, MODIFIED):
            item.exists = True
            item.segments = segments  # 用最新的寫法（大小寫）
        else:
            item.exists = False
        if action == RENAMED_OLD:
            self._last_rename_old = key
        elif action == RENAMED_NEW:
            old = self._pending.get(self._last_rename_old or "")
            if old is not None and self._last_rename_old != key:
                old.renamed_to = key
                item.renamed_from = self._last_rename_old
            self._last_rename_old = None

    def flush(self, now: float, *, force: bool = False) -> list[Change]:
        """把安靜超過 merge_window 的整理出來（force：全部）。改名的兩邊要都安靜了才一起整理。"""
        ready: dict[str, _Pending] = {}
        for key, item in self._pending.items():
            if force or now - item.last_at >= self._window:
                ready[key] = item
        for key in list(ready):
            item = ready[key]
            partner = item.renamed_to or item.renamed_from
            if partner and partner in self._pending and partner not in ready:
                del ready[key]
        for key in ready:
            del self._pending[key]
        return self._summarize(ready)

    def _summarize(self, ready: dict[str, _Pending]) -> list[Change]:
        changes: list[Change] = []
        adds: list[Change] = []
        deletes: list[Change] = []
        done: set[str] = set()
        for key, item in ready.items():
            if key in done:
                continue
            partner = ready.get(item.renamed_to or "")
            if partner is not None and item.existed and not item.exists and not partner.existed and partner.exists:
                done.update({key, item.renamed_to or ""})
                old, new = item.segments, partner.segments
                action = "rename" if path_key(old[:-1]) == path_key(new[:-1]) else "move"
                changes.append(Change(action, old, to=new, kind=self._kind(new)))
                continue
            done.add(key)
            if item.existed and item.exists:
                if not self._is_dir(item.segments):
                    changes.append(Change("modify", item.segments, kind="file"))
            elif item.existed:
                deletes.append(Change("delete", item.segments, items=[item.segments]))
            elif item.exists:
                adds.append(Change("add", item.segments, kind=self._kind(item.segments)))
        # 跨資料夾的搬動：同一批裡一邊刪除、一邊新增、名稱相同。
        by_name: dict[str, list[Change]] = {}
        for change in deletes:
            by_name.setdefault(change.segments[-1].casefold(), []).append(change)
        unmatched_adds = []
        for change in adds:
            candidates = by_name.get(change.segments[-1].casefold())
            if candidates:
                gone = candidates.pop(0)
                deletes.remove(gone)
                changes.append(Change("move", gone.segments, to=change.segments, kind=change.kind))
            else:
                unmatched_adds.append(change)
        changes.extend(self._bundle(unmatched_adds, "add_many"))
        changes.extend(self._bundle(deletes, "delete_many"))
        return changes

    def _kind(self, segments: tuple[str, ...]) -> str:
        return "dir" if self._is_dir(segments) else "file"

    def _bundle(self, items: list[Change], many: str) -> list[Change]:
        """資料夾底下的項目併進資料夾那一筆；同一個資料夾裡太多筆時併成一筆「N 個項目」。"""
        keys = {path_key(change.segments) for change in items}
        tops: list[Change] = []
        for change in sorted(items, key=lambda c: len(c.segments)):
            ancestors = [path_key(change.segments[:n]) for n in range(1, len(change.segments))]
            owner = next((key for key in ancestors if key in keys), None)
            if owner is None:
                tops.append(change)
            else:
                for top in tops:
                    if path_key(top.segments) == owner:
                        top.count += change.count
                        break  # 資料夾底下的不另外列：留複本時整個資料夾一起
        by_parent: dict[str, list[Change]] = {}
        for change in tops:
            by_parent.setdefault(path_key(change.segments[:-1]), []).append(change)
        result: list[Change] = []
        for group in by_parent.values():
            if len(group) > self._bulk:
                total = sum(change.count for change in group)
                items = [entry for change in group for entry in change.items]
                result.append(Change(many, group[0].segments[:-1], count=total, items=items))
            else:
                result.extend(group)
        return result


def record_change(events: Events, change: Change) -> None:
    path = join_path(change.segments)
    if change.action in ("rename", "move"):
        events.record(ACTOR, change.action, path, to=join_path(change.to or ()), kind=change.kind)
    elif change.action in ("add_many", "delete_many"):
        events.record(ACTOR, change.action, path, count=change.count)
    elif change.action == "add":
        events.record(ACTOR, "add", path, kind=change.kind, **({"items": change.count} if change.count > 1 else {}))
    elif change.action == "delete":
        events.record(ACTOR, "delete", path, **({"items": change.count} if change.count > 1 else {}))
    else:
        events.record(ACTOR, change.action, path, kind=change.kind)


STOPPED_AT = "explorer_watch_stopped_at"
WATCHED = "explorer_watch_started"


class ExplorerWatcher:
    """監看雲端資料夾的背景執行緒（只在 Windows 上）。沒有事情時一直等在核心裡，不輪詢。"""

    def __init__(
        self,
        root: DataRoot,
        events: Events,
        own_writes: OwnWrites,
        settings,
        *,
        on_change: Callable[[], None] = lambda: None,
        on_changes: Callable[[list[Change]], None] = lambda changes: None,
        on_deleted: Callable[[tuple[str, ...]], None] = lambda segments: None,
        clock: Callable[[], dt.datetime] = utcnow,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root = root
        self.events = events
        self.own_writes = own_writes
        self.settings = settings
        self._on_change = on_change
        self._on_changes = on_changes
        self._on_deleted = on_deleted
        self._clock = clock
        self._monotonic = monotonic
        self._aggregator = ChangeAggregator(self._is_dir)
        self._thread: threading.Thread | None = None
        self._stop = None
        self._changes = None
        self.running = False

    def _is_dir(self, segments: tuple[str, ...]) -> bool:
        return os.path.isdir(os.path.join(self.root.path, *segments))

    def start(self) -> None:
        from arthur_drive_host import winapi

        self._note_unwatched_span()
        self._changes = winapi.DirectoryChanges(self.root.path)
        self._stop = winapi.Event.create()
        self.running = True
        self._thread = threading.Thread(target=self._run, name="explorer-watch", daemon=True)
        self._thread.start()
        log.info("開始監看雲端資料夾的改動（檔案總管做的改動會寫進活動紀錄）")

    def _note_unwatched_span(self) -> None:
        """服務沒在跑的期間看不到改動：照實記一筆。第一次監看（剛裝好）不記。"""
        now = to_iso(self._clock())
        stopped = self.settings.get(STOPPED_AT)
        if stopped:
            self.events.record(ACTOR, "explorer_missed", None, reason="not_running", since=stopped, until=now)
        elif self.settings.get(WATCHED):
            # 上次沒有好好停下來（當機、斷電）：從最後一筆活動紀錄算起，只是大概。
            self.events.record(
                ACTOR, "explorer_missed", None, reason="not_running", since=self.events.latest_at(), until=now,
                approximate=True,
            )
        self.settings.set(WATCHED, True)
        self.settings.delete(STOPPED_AT)

    def _run(self) -> None:
        from arthur_drive_host import winapi

        assert self._changes is not None and self._stop is not None
        try:
            while True:
                timeout = 1.0 if self._aggregator.has_pending else None
                result = self._changes.read(self._stop.handle, timeout)
                if result is None:
                    break
                now = self._monotonic()
                if result is winapi.OVERFLOW:
                    self._aggregator.clear()
                    self.events.record(ACTOR, "explorer_missed", None, reason="overflow", until=to_iso(self._clock()))
                    log.warning("監看的緩衝區溢位：這段期間檔案總管的改動沒有記到")
                    self._on_change()
                    continue
                for action, name in result:
                    segments = tuple(part for part in name.split("\\") if part)
                    if not segments or segments[0].casefold() == INTERNAL_DIR_NAME:
                        continue
                    if self.own_writes.claimed(segments):
                        continue
                    self._aggregator.feed(action, segments, now)
                self._emit(self._aggregator.flush(now))
        except Exception as exc:
            log.exception("監看雲端資料夾出錯，停止監看")
            self.events.record(ACTOR, "explorer_missed", None, reason="error", error=str(exc)[:300], since=to_iso(self._clock()))
        finally:
            self._emit(self._aggregator.flush(self._monotonic(), force=True))
            self.running = False

    def _emit(self, changes: list[Change]) -> None:
        for change in changes:
            try:
                record_change(self.events, change)
            except Exception:
                log.exception("寫入檔案總管的改動失敗：%s", change)
            if change.action in ("delete", "delete_many"):
                for segments in change.items:
                    try:
                        self._on_deleted(segments)
                    except Exception:
                        log.exception("交出要留複本的 %s 失敗", join_path(segments))
        if changes:
            self._on_change()
            try:
                self._on_changes(changes)
            except Exception:
                log.exception("處理檔案總管的改動（分享與連結跟著走）失敗")

    def stop(self) -> None:
        if self._thread is None:
            return
        assert self._stop is not None and self._changes is not None
        self._stop.set()
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            # 還在寫紀錄（例如資料庫被鎖住）：不從它底下關掉 handle（它可能還在用），留給行程結束時收掉。
            log.warning("監看的執行緒 10 秒內沒有停下來")
        else:
            self._changes.close()
            self._stop.close()
        self._thread = None
        try:
            self.settings.set(STOPPED_AT, to_iso(self._clock()))
        except Exception:
            log.exception("記不下停止監看的時間")
