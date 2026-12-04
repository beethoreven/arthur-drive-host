"""Windows API 的包裝：在這台電腦上實際呼叫，確認行為跟設計時的假設一致。"""

from __future__ import annotations

import datetime as dt
import os
import threading
import time

import pytest

from arthur_drive_host.timeutil import UTC, utcnow

pytestmark = pytest.mark.windows

winapi = pytest.importorskip("arthur_drive_host.winapi") if os.name == "nt" else None


def test_filetime_epoch():
    assert winapi.to_filetime(dt.datetime(1601, 1, 1, tzinfo=UTC)) == 0
    assert winapi.to_filetime(dt.datetime(1970, 1, 1, tzinfo=UTC)) == 116_444_736_000_000_000


def test_plain_replace_is_refused_while_destination_is_open(tmp_path):
    """設計前提：下載中的檔案會擋住 os.replace，所以才需要 replace_posix。"""
    source, destination = tmp_path / "new.bin", tmp_path / "old.bin"
    source.write_bytes(b"new")
    destination.write_bytes(b"old content")
    reader = winapi.open_shared_read(str(destination))
    try:
        with pytest.raises(PermissionError):
            os.replace(source, destination)
    finally:
        reader.close()


def test_replace_posix_while_destination_is_open(tmp_path):
    source, destination = tmp_path / "new.bin", tmp_path / "old.bin"
    source.write_bytes(b"new")
    destination.write_bytes(b"old content")
    reader = winapi.open_shared_read(str(destination))
    try:
        winapi.replace_posix(str(source), str(destination))
        assert reader.read() == b"old content", "已經開著的 handle 繼續讀到舊內容"
    finally:
        reader.close()
    assert destination.read_bytes() == b"new"
    assert not source.exists()


def test_open_shared_read_missing_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        winapi.open_shared_read(str(tmp_path / "missing.bin"))


def test_event_wakes_waiter_once():
    event = winapi.Event.create()
    try:
        event.set()
        assert winapi.wait_any([event.handle], 1.0) == 0
        assert winapi.wait_any([event.handle], 0.05) is None, "自動重設：叫醒一次後回到未觸發"
    finally:
        event.close()


def test_named_mutex_allows_one_holder():
    name = f"Local\\ArthurDriveTest-{os.getpid()}-instance"
    first = winapi.NamedMutex.acquire(name)
    assert first is not None
    try:
        assert winapi.NamedMutex.acquire(name) is None, "已經有人拿著時回 None（服務已經在跑）"
    finally:
        first.close()
    again = winapi.NamedMutex.acquire(name)
    assert again is not None, "放開之後可以再拿"
    again.close()


def test_waitable_timer_fires_at_absolute_time():
    timer = winapi.WaitableTimer.create()
    other = winapi.Event.create()
    try:
        started = time.monotonic()
        timer.set_at(utcnow() + dt.timedelta(milliseconds=300), resume=False)
        assert winapi.wait_any([other.handle, timer.handle], 5.0) == 1, "等多個 handle 時回傳觸發的那個的索引"
        elapsed = time.monotonic() - started
        assert 0.2 <= elapsed < 2.0, f"應該在 0.3 秒左右觸發，實際 {elapsed:.2f} 秒"

        timer.set_at(utcnow() + dt.timedelta(seconds=10), resume=False)
        timer.cancel()
        assert winapi.wait_any([timer.handle], 0.3) is None, "取消後不會觸發"
    finally:
        timer.close()
        other.close()


def test_wake_timer_support_on_this_machine():
    timer = winapi.WaitableTimer.create()
    try:
        supported = timer.set_at(utcnow() + dt.timedelta(hours=1), resume=True)
        timer.cancel()
    finally:
        timer.close()
    if not supported:
        pytest.skip("這台電腦不支援用計時器把電腦從睡眠叫醒")


def test_execution_state_from_a_thread():
    errors: list[BaseException] = []

    def hold_then_release():
        try:
            winapi.set_thread_execution_state(True)
            winapi.set_thread_execution_state(False)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=hold_then_release)
    thread.start()
    thread.join()
    assert errors == []


def test_set_hidden(tmp_path):
    import stat

    folder = tmp_path / "folder"
    folder.mkdir()
    winapi.set_hidden(str(folder))
    winapi.set_hidden(str(folder))  # 已經是隱藏的，再設一次不出錯
    assert os.stat(folder).st_file_attributes & stat.FILE_ATTRIBUTE_HIDDEN
