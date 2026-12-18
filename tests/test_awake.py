"""清醒管理：用假的時鐘與假的電源介面，一步一步呼叫 evaluate() 看它怎麼套用。

時間一律從「本地時間」換算，測試結果不受這台電腦的時區影響。
"""

from __future__ import annotations

import datetime as dt
import logging
import threading
import time

import pytest

from arthur_drive_host.awake import Activity, AwakeManager, ThreadPower, schedule_report
from arthur_drive_host.core import rules
from arthur_drive_host.timeutil import from_iso, local_naive_to_utc, utcnow

DAY = dt.datetime(2026, 12, 4)


def local(hours: int, minutes: int = 0, *, day: int = 0) -> dt.datetime:
    """本地時間 → UTC（給假時鐘與比對用）。"""
    return local_naive_to_utc(DAY + dt.timedelta(days=day, hours=hours, minutes=minutes))


@pytest.fixture
def power():
    return ThreadPower()


@pytest.fixture
def activity(clock):
    return Activity(clock=clock)


@pytest.fixture
def window_starts():
    return []


@pytest.fixture
def manager(settings, activity, power, clock, window_starts):
    return AwakeManager(settings, activity, power, clock=clock, on_window_start=lambda: window_starts.append(clock()))


def test_inside_window_holds_and_sets_timers(manager, power, clock):
    clock.now = local(10)
    decision = manager.evaluate()
    assert power.held and decision.reasons == ("window",)
    assert power.wake_at == local(9, day=1), "明天時段開始時叫醒"
    assert power.reevaluate_at == local(0, day=1), "時段結束時重新判斷"


def test_outside_window_releases(manager, power, clock):
    clock.now = local(3)
    manager.evaluate()
    assert not power.held
    assert power.wake_at == local(9)
    assert power.reevaluate_at == local(9)


def test_window_start_triggers_maintenance_once(manager, clock, window_starts):
    clock.now = local(8)
    manager.evaluate()
    clock.now = local(9, 0)
    manager.evaluate()
    manager.evaluate()
    assert window_starts == [local(9)], "每個時段開始時維護一次，不重複"


def test_first_evaluation_inside_window_does_not_trigger_maintenance(manager, clock, window_starts):
    clock.now = local(10)
    manager.evaluate()
    assert window_starts == [], "服務啟動時已經維護過，第一次判斷不用再跑"


def test_keep_awake_past_window_end(manager, settings, power, clock):
    clock.now = local(23)
    settings.keep_awake_until = local(2, day=1)
    assert manager.evaluate().reasons == ("window", "manual")
    clock.now = local(0, 30, day=1)
    assert manager.evaluate().reasons == ("manual",)
    assert power.held
    clock.now = local(2, 1, day=1)
    manager.evaluate()
    assert not power.held


def test_sleep_now_releases_until_window_end(manager, settings, power, clock):
    clock.now = local(10)
    settings.skip_until = local(0, day=1)
    manager.evaluate()
    assert not power.held
    assert power.wake_at == local(9, day=1)


def test_transfer_holds_a_little_past_its_end_then_pokes(manager, activity, power, clock):
    clock.now = local(3)
    activity.begin()
    assert manager.evaluate().reasons == ("transfer",)
    assert power.held
    activity.end()
    manager.evaluate()
    assert power.held, "傳完後再撐一下：下一個檔案常常緊接著來"
    assert power.reevaluate_at == clock() + rules.TRANSFER_LINGER, "緩衝結束時重新判斷"
    assert power.pokes == 0
    clock.advance(seconds=rules.TRANSFER_LINGER.total_seconds())
    manager.evaluate()
    assert not power.held
    assert power.pokes == 1, "不再因為傳輸撐住時重設閒置計時，不要一傳完就睡著"


def test_back_to_back_transfers_hold_and_release_once(manager, activity, power, clock, caplog):
    caplog.set_level(logging.INFO, logger="arthur_drive_host.awake")
    clock.now = local(3)
    manager.evaluate()
    caplog.clear()
    for _ in range(5):
        activity.begin()
        manager.evaluate()
        clock.advance(seconds=3)
        activity.end()
        manager.evaluate()
        clock.advance(seconds=2)
        assert power.held, "檔案之間的空檔不放手"
    clock.advance(seconds=rules.TRANSFER_LINGER.total_seconds())
    manager.evaluate()
    assert not power.held
    states = [record.getMessage() for record in caplog.records if "下次重新判斷" in record.getMessage()]
    assert len(states) == 2, f"連續傳 5 個檔案只撐住、放手各記一次：{states}"


def test_stuck_transfer_is_capped(manager, activity, power, clock):
    clock.now = local(3)
    activity.begin()
    manager.evaluate()
    clock.advance(hours=2, minutes=1)
    manager.evaluate()
    assert not power.held, "卡住的連線最多撐 2 小時"


def test_steady_stream_of_transfers_is_capped_too(manager, activity, power, clock):
    clock.now = local(3)
    started = clock()
    while clock() < started + rules.TRANSFER_HOLD_MAX:
        activity.begin()
        clock.advance(seconds=30)
        activity.end()
        clock.advance(seconds=20)
    activity.begin()
    manager.evaluate()
    assert not power.held, "一直有東西在傳，也最多撐 2 小時"
    activity.end()
    clock.advance(seconds=rules.TRANSFER_LINGER.total_seconds())
    activity.begin()
    manager.evaluate()
    assert power.held, "空檔超過緩衝之後的傳輸算新的一段，重新開始算"


def test_backup_with_progress_is_not_capped(manager, activity, power, clock):
    clock.now = local(3)
    with activity.backup():
        manager.evaluate()
        assert power.held
        started = clock()
        while clock() < started + rules.TRANSFER_HOLD_MAX + dt.timedelta(hours=1):
            clock.advance(minutes=5)
            activity.progress()
        manager.evaluate()
        assert power.held, "備份一直有進度，超過 2 小時也照樣撐住"
        clock.advance(seconds=rules.BACKUP_STALL.total_seconds() + 1)
        manager.evaluate()
        assert not power.held, "卡住超過 BACKUP_STALL 沒有進度就放手"
    assert activity.hold_until() is None, "備份結束後不再因為它撐住"


def test_progress_outside_a_backup_does_nothing(activity, clock):
    activity.progress()
    assert activity.hold_until() is None


def test_activity_notifies_only_on_edges(clock):
    changes = []
    activity = Activity(lambda: changes.append(activity.active), clock=clock)
    with activity.transfer():
        with activity.transfer():
            assert activity.active == 2
    assert changes == [1, 0], "只在 0→1 與 1→0 時通知"
    assert activity.hold_until() == clock() + rules.TRANSFER_LINGER
    clock.advance(seconds=rules.TRANSFER_LINGER.total_seconds())
    assert activity.hold_until() is None
    activity.begin()
    assert activity.hold_until() == clock() + rules.TRANSFER_HOLD_MAX
    activity.end()
    activity.end()
    assert activity.active == 0 and changes == [1, 0, 1, 0], "多呼叫一次 end 不會變成負的，也不會多通知"


def test_snapshot(manager, clock):
    assert manager.snapshot() == {"evaluated": False}
    clock.now = local(10)
    manager.evaluate()
    snap = manager.snapshot()
    assert snap["hold"] is True and snap["reasons"] == ["window"]
    assert from_iso(snap["next_wake"]) == local(9, day=1)


def test_schedule_report_for_clients(settings, clock):
    report = schedule_report(settings, now=local(10), days=2)
    assert report["awake_until"] is not None and from_iso(report["awake_until"]) == local(0, day=1)
    first = report["windows"][0]
    assert from_iso(first["start"]) == local(9) and from_iso(first["end"]) == local(0, day=1)
    assert report["windows"][0]["start"].endswith("Z"), "給用戶端的時間一律是 UTC"
    outside = schedule_report(settings, now=local(3), days=1)
    assert outside["awake_until"] is None


def test_thread_reevaluates_when_signaled_and_releases_on_stop(settings):
    power = ThreadPower()
    manager = AwakeManager(settings, Activity(), power)
    calls = []
    original = manager.evaluate

    def counting():
        decision = original()
        calls.append(time.monotonic())
        return decision

    manager.evaluate = counting
    settings.keep_awake_until = local_naive_to_utc(dt.datetime.now() + dt.timedelta(hours=1))
    manager.start()
    try:
        _wait_for(lambda: len(calls) >= 1)
        assert power.held, "保持清醒中要撐住"
        power.signal()  # 請它重新判斷
        _wait_for(lambda: len(calls) >= 2)
    finally:
        manager.stop()
    assert not power.held, "停止時要放手"
    assert power.wake_at is None and power.reevaluate_at is None, "停止時取消計時器"


def test_refresh_waits_for_a_judgement_that_saw_the_new_settings(settings):
    """阿舍雲管理改了時段，回應裡的狀態要是改過之後的，不是執行緒上一次（或正在進行的那一次）判斷的結果。"""
    power = ThreadPower()
    blocking, started, release = threading.Event(), threading.Event(), threading.Event()

    def clock():
        if blocking.is_set():  # 讓這一次判斷卡在「已經開始、還沒讀設定」的地方
            blocking.clear()
            started.set()
            release.wait(3)
        return utcnow()

    manager = AwakeManager(settings, Activity(), power, clock=clock)
    begun = []
    original = manager.evaluate

    def counting():
        begun.append(time.monotonic())
        return original()

    manager.evaluate = counting
    settings.keep_awake_until = local_naive_to_utc(dt.datetime.now() + dt.timedelta(hours=1))
    settings.schedule = []
    manager.start()
    try:
        _wait_for(lambda: manager.snapshot().get("evaluated"))
        assert manager.snapshot()["hold"] is True
        blocking.set()
        power.signal()  # 請它重新判斷
        assert started.wait(3)
        settings.keep_awake_until = None
        threading.Timer(0.2, release.set).start()
        assert manager.refresh(timeout=3) is True
        assert len(begun) >= 3, "開始時還沒看到這次要求的那一次判斷不算，要等下一次"
        assert manager.snapshot()["hold"] is False
    finally:
        release.set()
        manager.stop()
    assert manager.refresh(timeout=0.1) is False, "執行緒停了就不等"


def _wait_for(condition, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail("等太久了", pytrace=False)
        threading.Event().wait(0.01)
