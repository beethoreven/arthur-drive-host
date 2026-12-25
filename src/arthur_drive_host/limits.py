"""公開入口的次數上限與一次性的下載票。全部放在記憶體裡，不寫磁碟。

公開入口的網址會被公開記錄（憑證透明度紀錄），要假設人人知道。沒帶有效登入憑證或連結的
請求，每個訪客位址各有每分鐘的上限，全部加起來另有一個較大的上限（保護磁碟）；被拒絕的
請求寫進活動紀錄也有每分鐘的上限，超過的只計數，併進下一筆。否則任何人都能靠一直送請求，
讓這台電腦一直寫磁碟。

訪客位址：Funnel 把請求從本機轉進來（連進來的位址是 127.0.0.1），訪客的位址放在 X-Forwarded-For。
只有連線來自本機時才採用這個標頭，而且只取最右邊那一個：訪客自己可以在請求裡帶一個假的
X-Forwarded-For，Funnel 不論是蓋掉還是接在後面，最右邊都是 Funnel 加的。不是從本機連進來的
（例如同一個區域網路直接連埠號）就用連線本身的位址，不看標頭。IPv6 照 /64 網段計數：一條網路線通常分到
一整個 /64 以上，照完整的位址算的話，同一個人一直換位址就限制不到（見 address_key）。
能照「驗過的身分」各算的都各算（每個帳號、每條連結）；登入與 ping 不算在沒登入的上限裡
（不然任何人都能讓所有人登入不了）。
"""

from __future__ import annotations

import dataclasses
import ipaddress
import secrets
import threading
import time
from collections.abc import Callable

from arthur_drive_host.db import Batch, Events


class RateLimit:
    """權杖桶：每分鐘最多 per_minute 個，可以一次用完（應付網頁剛打開時的一小波請求）。"""

    def __init__(self, per_minute: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.capacity = float(per_minute)
        self.rate = per_minute / 60.0
        self._clock = clock
        self._tokens = self.capacity
        self._at = clock()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            now = self._clock()
            self._tokens = min(self.capacity, self._tokens + (now - self._at) * self.rate)
            self._at = now
            if self._tokens >= 1:
                self._tokens -= 1
                return True
            return False

    def retry_after(self) -> int:
        with self._lock:
            missing = max(0.0, 1 - self._tokens)
        return max(1, int(missing / self.rate + 0.999))

    def idle(self) -> bool:
        """已經補滿（跟沒用過一樣）：可以丟掉。"""
        with self._lock:
            return self._tokens + (self._clock() - self._at) * self.rate >= self.capacity


def address_key(text: str) -> str | None:
    """位址計數用的鍵：IPv4 是位址本身，IPv6 是它的 /64 網段（用 IPv6 寫的 IPv4 先換回 IPv4）。不是位址回 None。"""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return f"{ipaddress.IPv6Address(int(address) >> 64 << 64)}/64"
    return str(address)


class KeyedRateLimit:
    """每個 key（帳號、連結）各自一個權杖桶。最多記 max_keys 個；滿了先清掉已經回滿的（等於沒用過），
    還是太多就整份清空：寧可暫時放過，也不讓記憶體一直長。"""

    def __init__(self, per_minute: int, *, max_keys: int = 10_000, clock: Callable[[], float] = time.monotonic) -> None:
        self.per_minute = per_minute
        self.max_keys = max_keys
        self._clock = clock
        self._buckets: dict[object, RateLimit] = {}
        self._lock = threading.Lock()

    def bucket(self, key: object) -> RateLimit:
        with self._lock:
            found = self._buckets.get(key)
            if found is None:
                if len(self._buckets) >= self.max_keys:
                    self._prune_locked()
                found = self._buckets[key] = RateLimit(self.per_minute, clock=self._clock)
            return found

    def allow(self, key: object) -> bool:
        return self.bucket(key).allow()

    def _prune_locked(self) -> None:
        for key, bucket in list(self._buckets.items()):
            if bucket.idle():
                del self._buckets[key]
        if len(self._buckets) >= self.max_keys:
            self._buckets.clear()


class Slots:
    """同時處理中的數量上限（見 rules.OTHERS_CONCURRENT 一帶）。滿了立刻拒絕，不排隊：排隊的也占著執行緒。"""

    def __init__(self) -> None:
        self._active: dict[object, int] = {}
        # 可重入：放掉名額的函式可能在回收記憶體時才被呼叫（見 api_common._Sending），那時同一條執行緒可能正拿著鎖。
        self._lock = threading.RLock()

    def take(self, *wanted: tuple[object, int]) -> Callable[[], None] | None:
        """一次拿好幾個名額，每個是（名稱, 這個名稱同時最多幾個）。有一個滿了就全部不拿，回 None；拿到時回傳
        放掉的函式（重複呼叫只放一次）。"""
        with self._lock:
            if not self.room(*wanted):
                return None
            for name, _limit in wanted:
                self._active[name] = self._active.get(name, 0) + 1
        held = [name for name, _limit in wanted]

        def release() -> None:
            with self._lock:
                while held:
                    name = held.pop()
                    left = self._active[name] - 1
                    if left:
                        self._active[name] = left
                    else:
                        del self._active[name]

        return release

    def room(self, *wanted: tuple[object, int]) -> bool:
        """現在拿不拿得到（只看，不拿）。"""
        with self._lock:
            return all(self._active.get(name, 0) < limit for name, limit in wanted)

    def active(self) -> dict[object, int]:
        with self._lock:
            return dict(self._active)


class RejectionLog:
    """被拒絕的請求寫進活動紀錄，每分鐘最多 per_minute 筆；超過的只計數，寫進下一筆的 suppressed。"""

    def __init__(self, events: Events, per_minute: int, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._events = events
        self._limit = RateLimit(per_minute, clock=clock)
        self._lock = threading.Lock()
        self._suppressed = 0

    def record(self, actor: str, path: str | None, **detail: object) -> bool:
        """回傳這一筆有沒有寫進去。"""
        if not self._limit.allow():
            with self._lock:
                self._suppressed += 1
            return False
        with self._lock:
            suppressed, self._suppressed = self._suppressed, 0
        if suppressed:
            detail["suppressed"] = suppressed
        self._events.record(actor, "rejected", path, **detail)
        return True

    def idle(self) -> bool:
        """跟沒用過一樣（額度回滿、沒有還沒寫進去的次數）：可以丟掉。"""
        with self._lock:
            return self._suppressed == 0 and self._limit.idle()


class KeyedRejectionLog:
    """有身分的請求（連結、登入的人、程式）被拒絕：每個身分各自每分鐘最多寫 per_minute 筆，其餘只計數。

    不能照位置合併：位置是送的人填的，每次都可以不同。最多記 max_keys 個身分，滿了先丟掉沒在用的。"""

    def __init__(
        self, events: Events, per_minute: int, *, max_keys: int = 1000, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._events = events
        self._per_minute = per_minute
        self._max_keys = max_keys
        self._clock = clock
        self._logs: dict[str, RejectionLog] = {}
        self._lock = threading.Lock()

    def record(self, actor: str, path: str | None, **detail: object) -> bool:
        with self._lock:
            log = self._logs.get(actor)
            if log is None:
                if len(self._logs) >= self._max_keys:
                    self._logs = {key: value for key, value in self._logs.items() if not value.idle()}
                    if len(self._logs) >= self._max_keys:
                        self._logs.clear()
                log = self._logs[actor] = RejectionLog(self._events, self._per_minute, clock=self._clock)
        return log.record(actor, path, **detail)


@dataclasses.dataclass(frozen=True)
class Ticket:
    """一次性的下載票：60 秒內有效、只能用一次、綁定一個檔案與發票時的身分（登入的人綁那一個登入憑證）。"""

    principal_kind: str
    email: str | None
    session_id: int | None
    link_id: int | None
    space: str
    relative: tuple[str, ...]
    expires: float
    batch: Batch | None = None
    """App 的批次下載：換票時帶了批次的標頭，下載時併進那一批的一筆紀錄。"""
    archive: str | None = None
    """網頁的打包下載：做好的 zip 的編號（space、relative 是打包的那個資料夾）。"""


class Tickets:
    MAX_OUTSTANDING = 10_000

    def __init__(self, ttl_seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._tickets: dict[str, Ticket] = {}

    def issue(
        self,
        *,
        principal_kind: str,
        email: str | None,
        link_id: int | None,
        space: str,
        relative,
        session_id: int | None = None,
        batch: Batch | None = None,
        archive: str | None = None,
    ) -> str:
        now = self._clock()
        code = secrets.token_urlsafe(24)
        with self._lock:
            if len(self._tickets) >= self.MAX_OUTSTANDING:
                self._tickets = {key: value for key, value in self._tickets.items() if value.expires > now}
                if len(self._tickets) >= self.MAX_OUTSTANDING:
                    raise OverflowError("下載票太多了，稍後再試")
            self._tickets[code] = Ticket(
                principal_kind, email, session_id, link_id, space, tuple(relative), now + self._ttl, batch, archive
            )
        return code

    def valid(self, code: str) -> bool:
        """這張票現在能不能用（只看，不會用掉）。"""
        with self._lock:
            ticket = self._tickets.get(code)
        return ticket is not None and ticket.expires > self._clock()

    def redeem(self, code: str) -> Ticket | None:
        """用掉一張票。沒有、過期、用過的都回 None。"""
        with self._lock:
            ticket = self._tickets.pop(code, None)
        if ticket is None or ticket.expires <= self._clock():
            return None
        return ticket
