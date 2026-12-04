"""公開入口的次數上限與一次性的下載票。全部放在記憶體裡，不寫磁碟。

公開入口的網址會被公開記錄（憑證透明度紀錄），要假設人人知道。沒帶有效登入憑證或連結的
請求，全部加起來有每分鐘的上限；被拒絕的請求寫進活動紀錄也有每分鐘的上限，超過的只計數，
併進下一筆。否則任何人都能靠一直送請求，讓這台電腦一直寫磁碟。

Funnel 轉進來的請求帶不帶訪客的位址還沒確認，所以只用全域的上限，不信任 X-Forwarded-For。
"""

from __future__ import annotations

import dataclasses
import secrets
import threading
import time
from collections.abc import Callable

from arthur_drive_host.db import Events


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
    ) -> str:
        now = self._clock()
        code = secrets.token_urlsafe(24)
        with self._lock:
            if len(self._tickets) >= self.MAX_OUTSTANDING:
                self._tickets = {key: value for key, value in self._tickets.items() if value.expires > now}
                if len(self._tickets) >= self.MAX_OUTSTANDING:
                    raise OverflowError("下載票太多了，稍後再試")
            self._tickets[code] = Ticket(
                principal_kind, email, session_id, link_id, space, tuple(relative), now + self._ttl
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
