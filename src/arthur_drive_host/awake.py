"""清醒管理：時段內撐住不睡、時段開始時把電腦從睡眠叫醒。

一條常駐的執行緒負責全部的事：
- 依 core.rules.decide_awake 決定要不要撐住，呼叫 SetThreadExecutionState。
  這個設定跟著呼叫的執行緒走，所以只有這條執行緒會呼叫。
- 用兩個「絕對時間」的計時器等下一個變化：一個在下一個時段開始時把電腦叫醒
  （resume=True），另一個在情況改變時（時段結束、手動延長到期）重新判斷。
  不用相對時間的逾時：電腦睡著的時間不算在相對逾時裡，醒來後會晚判斷。
- 經過管理入口改了設定、或傳輸開始／結束時，用事件叫醒這條執行緒，不輪詢。
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import threading
from collections.abc import Callable, Iterator
from typing import Protocol

from arthur_drive_host.core import rules
from arthur_drive_host.settings import Settings
from arthur_drive_host.timeutil import local_naive_to_utc, to_iso, to_local_naive, utcnow

log = logging.getLogger(__name__)

# 判斷本身出錯（例如設定被改壞）時，隔多久再試。
RETRY_AFTER_ERROR = 60.0

REASON_NAMES = {"window": "清醒時段", "manual": "保持清醒", "transfer": "傳輸中"}


def _local(value: dt.datetime | None) -> dt.datetime | None:
    return to_local_naive(value) if value is not None else None


def _utc(value: dt.datetime | None) -> dt.datetime | None:
    return local_naive_to_utc(value) if value is not None else None


def format_local(value: dt.datetime | None) -> str:
    """UTC 時間 → 給人看的本地時間。"""
    if value is None:
        return "—"
    return to_local_naive(value).strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------- 傳輸


class Activity:
    """正在進行的傳輸。有傳輸時撐住不睡，傳完再撐 rules.TRANSFER_LINGER；
    一段連續的傳輸最多撐 rules.TRANSFER_HOLD_MAX（規則見 rules.py 裡這兩個值的說明）。
    雲端資料夾的備份另外算：有進度就撐，卡住超過 rules.BACKUP_STALL 才放手。"""

    def __init__(self, on_change: Callable[[], None] = lambda: None, *, clock=utcnow) -> None:
        self._on_change = on_change
        self._clock = clock
        self._lock = threading.Lock()
        self._count = 0
        # 這一段連續傳輸的開始；最後一個傳輸結束的時間（還有傳輸在進行時是 None）。
        self._since: dt.datetime | None = None
        self._last_end: dt.datetime | None = None
        # 雲端資料夾的備份：進行中的輪數、最後一次有進度的時間（見 rules.BACKUP_STALL）。
        self._backups = 0
        self._backup_progress: dt.datetime | None = None

    @contextlib.contextmanager
    def transfer(self) -> Iterator[None]:
        self.begin()
        try:
            yield
        finally:
            self.end()

    @contextlib.contextmanager
    def backup(self) -> Iterator[None]:
        """雲端資料夾備份的一輪：有進度（progress）就一直撐，不受 TRANSFER_HOLD_MAX 限制。"""
        with self._lock:
            self._backups += 1
            self._backup_progress = self._clock()
        self._on_change()
        try:
            yield
        finally:
            with self._lock:
                self._backups -= 1
                if self._backups == 0:
                    self._backup_progress = None
            self._on_change()

    def progress(self) -> None:
        """備份檢查或複製了一個檔案。只記時間；清醒管理到期重新判斷時會看到撐的時間往後延了。"""
        with self._lock:
            if self._backups:
                self._backup_progress = self._clock()

    def begin(self) -> None:
        with self._lock:
            self._count += 1
            first = self._count == 1
            if first:
                now = self._clock()
                if self._last_end is None or now - self._last_end >= rules.TRANSFER_LINGER:
                    self._since = now  # 空檔夠長（或第一次）：算新的一段
                self._last_end = None
        if first:
            self._on_change()

    def end(self) -> None:
        with self._lock:
            if self._count == 0:
                return
            self._count -= 1
            last = self._count == 0
            if last:
                self._last_end = self._clock()
        if last:
            # 撐到什麼時候變了（變成傳完後的緩衝結束時），請清醒管理重新排計時器。
            self._on_change()

    @property
    def active(self) -> int:
        with self._lock:
            return self._count

    def hold_until(self) -> dt.datetime | None:
        """因為傳輸或備份要撐到什麼時候；不必撐（沒有傳輸、緩衝已過、已經撐到上限，備份也沒在跑或卡住了）是 None。"""
        with self._lock:
            now = self._clock()
            candidates: list[dt.datetime] = []
            if self._since is not None:
                until = self._since + rules.TRANSFER_HOLD_MAX
                if self._count == 0 and self._last_end is not None:
                    until = min(until, self._last_end + rules.TRANSFER_LINGER)
                candidates.append(until)
            if self._backups and self._backup_progress is not None:
                candidates.append(self._backup_progress + rules.BACKUP_STALL)
            until = max(candidates, default=None)
            return until if until is not None and now < until else None


# ---------------------------------------------------------------- 跟作業系統打交道的部分


class PowerBackend(Protocol):
    def hold(self, on: bool) -> None:
        """撐住或放手。只能由清醒管理的執行緒呼叫。"""

    def poke(self) -> None:
        """重設系統的閒置計時。"""

    def set_wake(self, when: dt.datetime | None) -> bool:
        """在 when（UTC）把電腦叫醒；None 取消。回傳 False 代表這台電腦不支援。"""

    def set_reevaluate(self, when: dt.datetime | None) -> None:
        """在 when（UTC）叫醒等待中的執行緒重新判斷（不叫醒電腦）；None 取消。"""

    def wait(self, timeout: float | None) -> str:
        """等到被 signal、計時器觸發或逾時。回傳 "signal"、"wake"、"reevaluate" 或 "timeout"。"""

    def signal(self) -> None:
        """叫醒等待中的執行緒。任何執行緒都可以呼叫。"""

    def close(self) -> None: ...


class WindowsPower:
    """真的 Windows 版本。manage_power=False 時不撐住、不叫醒電腦（測試或不想讓服務管睡眠時用），
    但叫醒等待的事件與重新判斷照常運作。"""

    def __init__(self, *, manage_power: bool = True) -> None:
        from arthur_drive_host import winapi

        self._api = winapi
        self.manage_power = manage_power
        # 沒有名字：只有服務自己會設定它（管理入口改了設定時呼叫 AwakeManager.refresh，
        # 傳輸開始／結束時 Activity 直接呼叫 signal）。
        self._signal = winapi.Event.create()
        self._wake = winapi.WaitableTimer.create()
        self._reevaluate = winapi.WaitableTimer.create()

    def hold(self, on: bool) -> None:
        if self.manage_power:
            self._api.set_thread_execution_state(on)

    def poke(self) -> None:
        if self.manage_power:
            self._api.poke_idle_timer()

    def set_wake(self, when: dt.datetime | None) -> bool:
        if when is None:
            self._wake.cancel()
            return True
        return self._wake.set_at(when, resume=self.manage_power)

    def set_reevaluate(self, when: dt.datetime | None) -> None:
        if when is None:
            self._reevaluate.cancel()
        else:
            self._reevaluate.set_at(when, resume=False)

    def wait(self, timeout: float | None) -> str:
        index = self._api.wait_any([self._signal.handle, self._wake.handle, self._reevaluate.handle], timeout)
        return {None: "timeout", 0: "signal", 1: "wake", 2: "reevaluate"}[index]

    def signal(self) -> None:
        self._signal.set()

    def close(self) -> None:
        for handle in (self._signal, self._wake, self._reevaluate):
            handle.close()


class ThreadPower:
    """不碰作業系統的版本（測試、或不在 Windows 上時）。計時器以真實時間換算成等待時間。"""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._signaled = False
        self.held = False
        self.pokes = 0
        self.wake_at: dt.datetime | None = None
        self.reevaluate_at: dt.datetime | None = None

    def hold(self, on: bool) -> None:
        self.held = on

    def poke(self) -> None:
        self.pokes += 1

    def set_wake(self, when: dt.datetime | None) -> bool:
        self.wake_at = when
        return True

    def set_reevaluate(self, when: dt.datetime | None) -> None:
        self.reevaluate_at = when

    def wait(self, timeout: float | None) -> str:
        with self._condition:
            timers = [(when, name) for when, name in ((self.wake_at, "wake"), (self.reevaluate_at, "reevaluate")) if when]
            due = min(timers) if timers else None
            limit = timeout
            if due is not None:
                remaining = max(0.0, (due[0] - utcnow()).total_seconds())
                limit = remaining if limit is None else min(limit, remaining)
            if not self._signaled:
                self._condition.wait(limit)
            if self._signaled:
                self._signaled = False
                return "signal"
            if due is not None and utcnow() >= due[0]:
                if due[1] == "wake":
                    self.wake_at = None
                else:
                    self.reevaluate_at = None
                return due[1]
            return "timeout"

    def signal(self) -> None:
        with self._condition:
            self._signaled = True
            self._condition.notify_all()

    def close(self) -> None:
        return None


# ---------------------------------------------------------------- 判斷與套用


def describe(decision: rules.AwakeDecision) -> str:
    if decision.hold:
        reasons = "、".join(REASON_NAMES.get(reason, reason) for reason in decision.reasons)
        return f"撐住不睡（{reasons}）"
    return "放手，電腦照平常的設定睡眠"


class AwakeManager:
    def __init__(
        self,
        settings: Settings,
        activity: Activity,
        power: PowerBackend,
        *,
        clock: Callable[[], dt.datetime] = utcnow,
        on_window_start: Callable[[], object] | None = None,
    ) -> None:
        self._settings = settings
        self._activity = activity
        self._power = power
        self._clock = clock
        self._on_window_start = on_window_start
        self._lock = threading.Lock()
        self._evaluated = threading.Condition(self._lock)
        self._requested = 0  # refresh() 要求過幾次
        self._served = 0  # 判斷完的那一次，開始時已經看到第幾次要求
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._decision: rules.AwakeDecision | None = None
        self._held: bool | None = None
        self._window_start: dt.datetime | None = None
        self.wake_supported = True

    # ------------------------------------------------------------ 執行緒

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="awake", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._power.signal()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                log.warning("清醒管理的執行緒沒有在 %.0f 秒內結束", timeout)

    def notify(self) -> None:
        """設定改了（或有傳輸開始／結束），請它重新判斷。"""
        self._power.signal()

    def refresh(self, timeout: float = 2.0) -> bool:
        """請它重新判斷，並等到用新設定判斷完（最多 timeout 秒）。

        阿舍雲管理改了時段之後，回應裡的「現在撐不撐住」才是新的；只送訊號就回應的話，
        執行緒還沒重新判斷，畫面會顯示改之前的狀態。正在進行、開始時還沒看到這次要求的判斷不算。
        """
        with self._lock:
            self._requested += 1
            mine = self._requested
        self._power.signal()
        if self._thread is None or not self._thread.is_alive():
            return False
        with self._evaluated:
            return self._evaluated.wait_for(lambda: self._served >= mine, timeout)

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                timeout: float | None = None
                try:
                    self.evaluate()
                except Exception:
                    log.exception("清醒管理判斷失敗，%.0f 秒後再試", RETRY_AFTER_ERROR)
                    timeout = RETRY_AFTER_ERROR
                if self._stop.is_set():
                    break
                if self._power.wait(timeout) == "wake":
                    log.info("喚醒計時器觸發：清醒時段開始")
        finally:
            self._release()

    def _release(self) -> None:
        for action, name in (
            (lambda: self._power.hold(False), "放手"),
            (lambda: self._power.set_wake(None), "取消喚醒計時器"),
            (lambda: self._power.set_reevaluate(None), "取消重新判斷的計時器"),
        ):
            try:
                action()
            except Exception:
                log.exception("結束清醒管理時%s失敗", name)

    # ------------------------------------------------------------ 判斷

    def evaluate(self) -> rules.AwakeDecision:
        with self._lock:
            request = self._requested
        now = self._clock()
        decision = rules.decide_awake(
            now=to_local_naive(now),
            windows=self._settings.schedule,
            keep_awake_until=_local(self._settings.keep_awake_until),
            skip_until=_local(self._settings.skip_until),
            transfer_hold_until=_local(self._activity.hold_until()),
        )
        with self._lock:
            previous = self._decision

        if decision.hold != self._held:
            self._power.hold(decision.hold)
            self._held = decision.hold
        if previous is not None and "transfer" in previous.reasons and "transfer" not in decision.reasons:
            # 傳輸剛結束：從現在起重新算閒置時間，不要一傳完就馬上睡著。
            self._power.poke()

        supported = self._power.set_wake(_utc(decision.next_wake))
        if not supported and self.wake_supported:
            log.warning("這台電腦不支援用計時器把電腦從睡眠叫醒；時段開始時電腦要本來就醒著")
        self.wake_supported = supported
        self._power.set_reevaluate(_utc(decision.reevaluate_at))

        window_start = decision.current_window[0] if decision.current_window else None
        if window_start is not None and window_start != self._window_start and previous is not None:
            # 新的時段開始（服務啟動時已經做過一次維護，所以第一次判斷不算）。
            if self._on_window_start is not None:
                self._on_window_start()
        self._window_start = window_start

        if previous is None or (previous.hold, previous.reasons) != (decision.hold, decision.reasons):
            log.info("%s；下次重新判斷：%s", describe(decision), format_local(_utc(decision.reevaluate_at)))
        if previous is None or previous.next_wake != decision.next_wake:
            log.info("下一次叫醒電腦：%s", format_local(_utc(decision.next_wake)))

        with self._lock:
            self._decision = decision
            self._served = max(self._served, request)
            self._evaluated.notify_all()
        return decision

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            decision = self._decision
        if decision is None:
            return {"evaluated": False}
        return {
            "evaluated": True,
            "hold": decision.hold,
            "reasons": list(decision.reasons),
            "next_wake": to_iso(_utc(decision.next_wake)),
            "reevaluate_at": to_iso(_utc(decision.reevaluate_at)),
            "wake_supported": self.wake_supported,
            "transfers": self._activity.active,
        }


def current_decision(settings: Settings, now: dt.datetime, transfer_hold_until: dt.datetime | None = None):
    """依設定，現在的判斷（不含傳輸）。"""
    return rules.decide_awake(
        now=to_local_naive(now),
        windows=settings.schedule,
        keep_awake_until=_local(settings.keep_awake_until),
        skip_until=_local(settings.skip_until),
        transfer_hold_until=_local(transfer_hold_until),
    )


def keep_awake_until(settings: Settings, hhmm: str, *, now: dt.datetime) -> dt.datetime:
    """「保持清醒到幾點」：今天的那個時間；已經過了就是明天。回傳 UTC 時間。"""
    minutes = rules.parse_hhmm(hhmm, allow_24=True)
    local_now = to_local_naive(now)
    target = dt.datetime.combine(local_now.date(), dt.time()) + dt.timedelta(minutes=minutes)
    if target <= local_now:
        target += dt.timedelta(days=1)
    settings.keep_awake_until = local_naive_to_utc(target)
    settings.skip_until = None
    return local_naive_to_utc(target)


def sleep_now(settings: Settings, *, now: dt.datetime) -> dt.datetime | None:
    """「現在可以睡了」：這一段時段不再撐住，並取消手動延長。回傳不撐住到什麼時候（UTC）；不在時段內回 None。"""
    settings.keep_awake_until = None
    decision = current_decision(settings, now)
    if decision.current_window:
        until = local_naive_to_utc(decision.current_window[1])
        settings.skip_until = until
        return until
    settings.skip_until = None
    return None


def clear_manual(settings: Settings) -> None:
    """取消「保持清醒」與「現在可以睡了」，回到照時段。"""
    settings.keep_awake_until = None
    settings.skip_until = None


def awake_report(settings: Settings, *, now: dt.datetime, manager: AwakeManager | None = None) -> dict:
    """給阿舍雲管理的清醒狀態：時段、手動設定、現在撐不撐住與原因、下一次叫醒電腦的時間。"""
    decision = current_decision(settings, now)
    report: dict[str, object] = {
        "windows": [window.to_dict() for window in settings.schedule],
        "keep_awake_until": to_iso(settings.keep_awake_until),
        "skip_until": to_iso(settings.skip_until),
        "hold": decision.hold,
        "reasons": list(decision.reasons),
        "current_window_end": to_iso(_utc(decision.current_window[1])) if decision.current_window else None,
        "next_wake": to_iso(_utc(decision.next_wake)),
        "managed": manager is not None,
    }
    if manager is not None:
        snapshot = manager.snapshot()
        if snapshot.get("evaluated"):
            report.update(
                hold=snapshot["hold"],
                reasons=snapshot["reasons"],
                wake_supported=snapshot["wake_supported"],
                transfers=snapshot["transfers"],
            )
    return report


def schedule_report(settings: Settings, *, now: dt.datetime, days: int = rules.HELLO_SCHEDULE_DAYS) -> dict:
    """給用戶端的時段資訊（UTC）：接下來預計在線的時段，以及現在這一段到幾點。"""
    local_now = to_local_naive(now)
    spans = rules.online_spans(
        now=local_now,
        windows=settings.schedule,
        days=days,
        keep_awake_until=_local(settings.keep_awake_until),
        skip_until=_local(settings.skip_until),
    )
    current_end = next((end for start, end in spans if start <= local_now < end), None)
    return {
        "windows": [{"start": to_iso(_utc(start)), "end": to_iso(_utc(end))} for start, end in spans],
        "awake_until": to_iso(_utc(current_end)),
    }
