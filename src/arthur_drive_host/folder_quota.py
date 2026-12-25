"""資料夾上限（可以編輯的連結、有設上限的分享）：用量、正在傳的預留、上傳前的檢查。

用量＝資料夾裡現在的東西＋原本在那個資料夾裡、現在在垃圾桶的項目（擋「一直上傳再刪除」）。
每個檔案與資料夾至少算 rules.ITEM_MIN_BYTES，跟整個雲端硬碟的用量同一個算法，所以上限也限制住個數。
這裡收到的數字（要放多少、預留多少）都是 Storage.cost 算好的，不是檔案的大小。
算一次要整個走過資料夾，所以照資料夾記下來（`rules.FOLDER_USAGE_TTL` 內直接用），
經過阿舍雲的上傳即時加上去；移動、救回、清垃圾桶之後整份重算。直接用檔案總管放進去的，
最晚 `FOLDER_USAGE_TTL` 之後算進來。

檢查的是「涵蓋這個位置的每一條可以編輯的連結」：同一個資料夾開了兩條連結、或資料夾裡面
又開了一條連結，每一條的上限都要守住，換一條連結繞不過去。預留照資料夾記，不照連結記。

整個資料夾走一次是在鎖外面做的（同一個資料夾一次只算一份）；鎖裡只有查表與加減。
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import threading
import time
from collections.abc import Callable, Iterator, Sequence

from arthur_drive_host.access import Links, Shares, _under
from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import DataRoot, path_key, split_path
from arthur_drive_host.db import Database
from arthur_drive_host.storage import FolderFull, Listener, trash_cost, tree_contents_cost


@dataclasses.dataclass(frozen=True)
class FolderLimit:
    """一個要守住的上限：segments 這個資料夾（含垃圾桶裡原本在那裡的）最多 quota_bytes。"""

    segments: tuple[str, ...]
    quota_bytes: int


class FolderQuotas(Listener):
    def __init__(
        self,
        links: Links,
        root: DataRoot,
        db: Database,
        *,
        shares: Shares | None = None,
        ttl: float = rules.FOLDER_USAGE_TTL.total_seconds(),
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.links = links
        self.shares = shares
        self.root = root
        self.db = db
        self._ttl = ttl
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[tuple[str, ...], int, float]] = {}
        self._reserved: dict[str, int] = {}
        self._measuring: dict[str, int] = {}  # 正在算的資料夾：算的期間經手的增減
        self._key_locks: dict[str, threading.Lock] = {}
        self._generation = 0

    # ------------------------------------------------------------ 用量

    def usage(self, segments: Sequence[str]) -> int:
        """資料夾用了多少（含垃圾桶裡原本在那裡的項目）。"""
        segments = tuple(segments)
        key = path_key(segments)
        with self._lock:
            fresh = self._fresh_locked(key)
            if fresh is not None:
                return fresh
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._lock:
                fresh = self._fresh_locked(key)  # 等鎖的時候別人已經算好
                if fresh is not None:
                    return fresh
                self._measuring[key] = 0
                generation = self._generation
            try:
                value = self._measure(segments)
            except BaseException:
                with self._lock:
                    self._measuring.pop(key, None)
                raise
            with self._lock:
                # 算的期間經手的上傳加回去（掃描已經算到的會多算一次，寧可多算；過期後重算校正）。
                value += self._measuring.pop(key, 0)
                if generation == self._generation:
                    self._cache[key] = (segments, value, self._monotonic())
            return value

    def _fresh_locked(self, key: str) -> int | None:
        hit = self._cache.get(key)
        if hit is not None and self._monotonic() - hit[2] < self._ttl:
            return hit[1]
        return None

    def _measure(self, segments: tuple[str, ...]) -> int:
        target = self.root.resolve(segments)
        internal = frozenset({os.path.normcase(self.root.internal)})  # 只有 segments 是整個雲端硬碟時才碰得到
        used = tree_contents_cost(target.path, skip=internal)
        for row in self.db.connection().execute("SELECT original_path, size, cost FROM trash"):
            if _under(split_path(row["original_path"]), segments):
                used += trash_cost(row)
        return used

    def invalidate(self) -> None:
        with self._lock:
            self._cache.clear()
            self._generation += 1

    # ------------------------------------------------------------ 檢查與預留

    def limits_for(
        self,
        segments: Sequence[str],
        *,
        via_link: bool,
        share_group: int | None = None,
        share_email: str | None = None,
    ) -> list[FolderLimit]:
        """這次上傳要守住哪些上限。

        via_link：涵蓋這個位置的每一條可以編輯的連結。
        share_email：這個人每一組涵蓋這個位置、設了上限的分享（巢狀的分享各組都要守：從裡面那一組進去，
        外面那一組的上限照樣算，換一個入口繞不過去）。
        share_group：只看那一組（0.x 開的、還沒傳完的續傳存的是這個）。
        """
        segments = tuple(segments)
        limits: list[FolderLimit] = []
        if via_link:
            for link in self.links.editable_covering(segments):
                assert link.quota_bytes is not None
                limits.append(FolderLimit(link.segments, link.quota_bytes))
        if self.shares is not None:
            groups: list[int] = []
            if share_group is not None:
                groups.append(share_group)
            if share_email:
                groups.extend(share.group_id for share in self.shares.active_for(share_email) if _under(segments, share.segments))
            for group in dict.fromkeys(groups):
                quota = self.shares.quota(group)
                members = self.shares._rows("WHERE group_id = ? AND disabled_at IS NULL", (group,))
                if quota is not None and members:
                    base = split_path(members[0]["path"])
                    if _under(segments, base):
                        limits.append(FolderLimit(base, quota))
        return list(dict.fromkeys(limits))

    def tightest(self, limits: Sequence[FolderLimit]) -> dict[str, int] | None:
        """幾個上限裡剩下最少的那一個（網頁顯示用）：{"limit", "used"}；沒有上限回 None。"""
        best: dict[str, int] | None = None
        for limit in limits:
            used = self.usage(limit.segments)
            if best is None or limit.quota_bytes - used < best["limit"] - best["used"]:
                best = {"limit": limit.quota_bytes, "used": used}
        return best

    def check(self, segments: Sequence[str], cost: int, limits: Sequence[FolderLimit]) -> None:
        """要在 segments 放東西、用量會多 cost：每一個上限都還放得下，否則 FolderFull。"""
        self._check(tuple(segments), cost, limits, reserve=False)

    @contextlib.contextmanager
    def reservation(self, segments: Sequence[str], cost: int, limits: Sequence[FolderLimit]) -> Iterator[None]:
        """檢查並預留，離開時放掉。上傳存好時（`grew`）用量已經加上去，之後才放掉預留，不會有空檔。"""
        keys = self.reserve(segments, cost, limits)
        try:
            yield
        finally:
            self.release(keys, cost)

    def reserve(
        self, segments: Sequence[str], cost: int, limits: Sequence[FolderLimit], *, check: bool = True
    ) -> list[str]:
        """檢查並預留（續傳的上傳要從開始一直留到傳完或取消，所以不能用 reservation）。
        回傳預留在哪些資料夾，放掉時交給 release。check=False：服務重新啟動時讀回還沒傳完的上傳，照樣留著。"""
        if check:
            return self._check(tuple(segments), cost, limits, reserve=True)
        keys = list(dict.fromkeys(path_key(limit.segments) for limit in limits))
        with self._lock:
            for key in keys:
                self._reserved[key] = self._reserved.get(key, 0) + cost
        return keys

    def release(self, keys: Sequence[str], cost: int) -> None:
        with self._lock:
            for key in keys:
                left = self._reserved.get(key, 0) - cost
                if left > 0:
                    self._reserved[key] = left
                else:
                    self._reserved.pop(key, None)

    def _check(
        self, segments: tuple[str, ...], cost: int, limits: Sequence[FolderLimit], *, reserve: bool
    ) -> list[str]:
        measured = {path_key(limit.segments): self.usage(limit.segments) for limit in limits}
        with self._lock:
            for limit in limits:
                key = path_key(limit.segments)
                hit = self._cache.get(key)
                used = (hit[1] if hit is not None else measured[key]) + self._reserved.get(key, 0)
                if used + cost > limit.quota_bytes:
                    raise _full(limit.quota_bytes, used)
            if reserve:
                for key in measured:
                    self._reserved[key] = self._reserved.get(key, 0) + cost
        return list(measured)

    # ------------------------------------------------------------ 存放的通知

    def grew(self, segments: tuple[str, ...], cost: int) -> None:
        # 一起建好幾層資料夾時只通知一次、位置是最裡面那一層：記著的資料夾本來就在，新的全部在它裡面或都不在。
        with self._lock:
            for key, (base, value, at) in list(self._cache.items()):
                if _under(segments, base):
                    self._cache[key] = (base, value + cost, at)
            for key in self._measuring:
                if self._covers(key, segments):
                    self._measuring[key] += cost

    def _covers(self, key: str, segments: tuple[str, ...]) -> bool:
        return any(path_key(segments[:n]) == key for n in range(len(segments) + 1))

    def moved(self, old: tuple[str, ...], new: tuple[str, ...]) -> None:
        self.invalidate()

    def restored(self, segments: tuple[str, ...]) -> None:
        self.invalidate()

    def trash_purged(self) -> None:
        self.invalidate()

    # 刪除不用處理：東西從資料夾搬進垃圾桶，垃圾桶記的是原本的位置，用量不變。


def _full(quota_bytes: int, used: int) -> FolderFull:
    return FolderFull(
        f"這個資料夾的空間已滿：上限 {rules.format_bytes(quota_bytes)}，已經用了 {rules.format_bytes(used)}"
        "（刪掉的檔案在垃圾桶清掉之前也算在內）",
        limit=quota_bytes,
        used=used,
    )
