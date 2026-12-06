"""雲端資料夾的備份（folder_backup.py）與它的管理入口（/admin/v1/backup）。"""

from __future__ import annotations

import datetime as dt
import io
import os
import time

import pytest

from arthur_drive_host import folder_backup as fb
from arthur_drive_host.core import rules
from arthur_drive_host.folder_backup import FolderBackup
from arthur_drive_host.timeutil import from_iso
from test_api_admin import make_caller

GB = rules.GB


@pytest.fixture
def home_dir(tmp_path):
    path = tmp_path / "home"
    (path / "backups").mkdir(parents=True)
    return path


@pytest.fixture
def target(tmp_path):
    return tmp_path / "備份"


@pytest.fixture
def backup(data_dir, settings, events, home_dir, clock, disk):
    return FolderBackup(
        str(data_dir), settings, events, home=str(home_dir), database_backups=str(home_dir / "backups"),
        clock=clock, disk_free=disk,
    )


def enable(backup, target, **extra):
    backup.configure(enabled=True, folder=str(target), **extra)


def files_dir(target):
    return target / rules.BACKUP_FILES_DIR


def write(path, data: bytes, mtime: int | None = None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


# ---------------------------------------------------------------- 設定


def test_off_by_default(backup):
    status = backup.status()
    assert status["enabled"] is False and status["folder"] is None and status["next_at"] is None
    assert status["interval_hours"] == rules.BACKUP_INTERVAL_HOURS[2]


def test_turning_on_needs_a_folder(backup):
    with pytest.raises(ValueError, match="備份位置"):
        backup.configure(enabled=True)
    assert backup.enabled is False


def test_turning_on_creates_the_folder_when_its_parent_exists(backup, target):
    enable(backup, target)
    assert target.is_dir() and backup.enabled


def test_missing_parent_is_refused(backup, tmp_path):
    with pytest.raises(ValueError, match="上一層不存在"):
        enable(backup, tmp_path / "沒接上的硬碟" / "備份")
    assert backup.enabled is False and backup.folder is None, "被拒絕時設定不動"


@pytest.mark.parametrize("where", ["inside_data", "contains_data", "home"])
def test_folder_cannot_overlap_the_cloud_folder_or_home(backup, data_dir, home_dir, where):
    folder = {"inside_data": data_dir / "備份", "contains_data": data_dir.parent, "home": home_dir / "x"}[where]
    with pytest.raises(ValueError):
        enable(backup, folder)


def test_relative_folder_is_refused(backup):
    with pytest.raises(ValueError, match="完整的路徑"):
        enable(backup, "備份")


@pytest.mark.parametrize("hours", [0, 169, "3", True])
def test_interval_range(backup, target, hours):
    with pytest.raises(ValueError):
        enable(backup, target, interval_hours=hours)


def test_turning_off_keeps_the_folder(backup, target):
    enable(backup, target, interval_hours=6)
    backup.configure(enabled=False)
    status = backup.status()
    assert status["enabled"] is False and status["folder"] == str(target) and status["interval_hours"] == 6


# ---------------------------------------------------------------- 一輪備份


def test_first_round_copies_everything_except_the_internal_folder(backup, data_dir, home_dir, target):
    write(data_dir / "相片" / "a.jpg", b"aaa", mtime=1_700_000_000)
    write(data_dir / "空的" / "x.txt", b"")
    (data_dir / "只有資料夾").mkdir()
    write(data_dir / ".arthur-drive" / "trash" / "t.txt", b"trash")
    write(home_dir / "backups" / "latest.db", b"db")
    enable(backup, target)

    result = backup.run_round()

    assert result["error"] is None and result["failed_count"] == 0
    assert result["copied"] == 3 and result["bytes"] == 3 + 0 + 2
    copied = files_dir(target) / "相片" / "a.jpg"
    assert copied.read_bytes() == b"aaa"
    assert int(copied.stat().st_mtime) == 1_700_000_000, "修改時間跟著複製，下一輪才比得出沒改過"
    assert (files_dir(target) / "只有資料夾").is_dir()
    assert not (files_dir(target) / ".arthur-drive").exists(), "服務自己用的資料夾不備份"
    assert (target / rules.BACKUP_DATABASE_DIR / "latest.db").read_bytes() == b"db"
    assert not list(target.rglob("*.tmp")), "暫存檔都換成正式的名字了"


def test_unchanged_files_are_not_copied_again(backup, data_dir, target, events):
    write(data_dir / "a.txt", b"one", mtime=1_700_000_000)
    enable(backup, target)
    backup.run_round()
    second = backup.run_round()
    assert second["checked"] == 1 and second["copied"] == 0
    assert len(events.query(action="folder_backup")) == 1, "什麼都沒複製的一輪不寫活動紀錄"


def test_changed_file_overwrites_the_backup(backup, data_dir, target):
    write(data_dir / "a.txt", b"one", mtime=1_700_000_000)
    enable(backup, target)
    backup.run_round()
    write(data_dir / "a.txt", b"two!", mtime=1_700_000_100)
    result = backup.run_round()
    assert result["copied"] == 1
    assert (files_dir(target) / "a.txt").read_bytes() == b"two!"
    assert sorted(path.name for path in files_dir(target).iterdir()) == ["a.txt"], "不留舊版本"


def test_same_size_with_a_new_time_is_copied(backup, data_dir, target):
    write(data_dir / "a.txt", b"one", mtime=1_700_000_000)
    enable(backup, target)
    backup.run_round()
    write(data_dir / "a.txt", b"ONE", mtime=1_700_000_010)
    assert backup.run_round()["copied"] == 1
    assert (files_dir(target) / "a.txt").read_bytes() == b"ONE"


@pytest.fixture
def coarse_target(monkeypatch):
    """把備份位置當成 FAT／exFAT（修改時間只記到 2 秒）：測試的暫存資料夾是 NTFS，試寫一定是精確的。"""
    monkeypatch.setattr(fb, "_mtime_tolerance", lambda folder: rules.BACKUP_MTIME_TOLERANCE_NS)


def test_time_within_two_seconds_counts_as_unchanged(backup, data_dir, target, coarse_target):
    """FAT／exFAT 的外接硬碟只記到 2 秒，修改時間會被捨去。"""
    write(data_dir / "a.txt", b"one", mtime=1_700_000_001)
    enable(backup, target)
    backup.run_round()
    os.utime(files_dir(target) / "a.txt", (1_700_000_000, 1_700_000_000))
    assert backup.run_round()["copied"] == 0


def test_backup_folder_that_keeps_exact_times_is_detected(target):
    target.mkdir()
    assert fb._mtime_tolerance(str(target)) == rules.BACKUP_MTIME_PRECISE_TOLERANCE_NS, "NTFS 記得住精確的修改時間"
    assert list(target.iterdir()) == [], "試寫的暫存檔要刪掉"


def test_unreachable_backup_folder_falls_back_to_two_seconds(tmp_path):
    assert fb._mtime_tolerance(str(tmp_path / "不存在")) == rules.BACKUP_MTIME_TOLERANCE_NS


def test_same_size_saved_again_within_two_seconds_is_copied(backup, data_dir, target):
    """備份位置記得住精確的修改時間時，2 秒內同樣大小再存一次的也要再複製。"""
    write(data_dir / "doc.txt", b"AAAA")
    t0 = 1_700_000_000_000_000_000
    os.utime(data_dir / "doc.txt", ns=(t0, t0))
    enable(backup, target)
    backup.run_round()
    (data_dir / "doc.txt").write_bytes(b"BBBB")
    os.utime(data_dir / "doc.txt", ns=(t0 + 1_500_000_000, t0 + 1_500_000_000))
    assert backup.run_round()["copied"] == 1
    assert (files_dir(target) / "doc.txt").read_bytes() == b"BBBB"
    assert backup.run_round()["copied"] == 0, "複製好之後就不再複製"


def test_file_changed_while_copying_is_copied_again(backup, data_dir, target, coarse_target, monkeypatch):
    """複製途中檔案又被存了一次（同樣大小、修改時間只差 1 秒）：就算容許 2 秒誤差，下一輪也一定再複製。"""
    source = data_dir / "doc.txt"
    write(source, b"AAAA", mtime=1_700_000_000)
    original = fb._open_shared
    changed = []

    def open_then_change(path):
        if changed:
            return original(path)
        changed.append(True)
        with original(path) as reader:
            before = io.BytesIO(reader.read())  # 複製拿到的是改之前的內容
        source.write_bytes(b"BBBB")  # 複製期間來源被改掉
        os.utime(source, (1_700_000_001, 1_700_000_001))
        return before

    monkeypatch.setattr(fb, "_open_shared", open_then_change)
    enable(backup, target)
    assert backup.run_round()["copied"] == 1
    assert (files_dir(target) / "doc.txt").read_bytes() == b"AAAA", "第一輪複製到的是改之前的內容"
    assert backup.run_round()["copied"] == 1
    assert (files_dir(target) / "doc.txt").read_bytes() == b"BBBB"
    assert os.stat(files_dir(target) / "doc.txt").st_mtime == 1_700_000_001, "再複製後修改時間跟來源一樣"


def test_deleted_files_stay_in_the_backup(backup, data_dir, target):
    write(data_dir / "a.txt", b"one")
    enable(backup, target)
    backup.run_round()
    (data_dir / "a.txt").unlink()
    backup.run_round()
    assert (files_dir(target) / "a.txt").read_bytes() == b"one"


def test_file_turned_into_folder_keeps_the_old_file(backup, data_dir, target):
    write(data_dir / "筆記", b"old file")
    enable(backup, target)
    backup.run_round()
    (data_dir / "筆記").unlink()
    write(data_dir / "筆記" / "新.txt", b"new")
    result = backup.run_round()
    assert result["error"] is None
    assert (files_dir(target) / "筆記" / "新.txt").read_bytes() == b"new"
    aside = [path for path in files_dir(target).iterdir() if path.name.startswith("筆記 (備份時被取代")]
    assert len(aside) == 1 and aside[0].read_bytes() == b"old file"


def test_folder_turned_into_file_keeps_the_old_folder(backup, data_dir, target):
    write(data_dir / "筆記" / "舊.txt", b"old")
    enable(backup, target)
    backup.run_round()
    (data_dir / "筆記" / "舊.txt").unlink()
    (data_dir / "筆記").rmdir()
    write(data_dir / "筆記", b"now a file")
    backup.run_round()
    assert (files_dir(target) / "筆記").read_bytes() == b"now a file"
    aside = [path for path in files_dir(target).iterdir() if path.name.startswith("筆記 (備份時被取代")]
    assert len(aside) == 1 and (aside[0] / "舊.txt").read_bytes() == b"old"


def test_unreadable_file_is_reported_and_retried(backup, data_dir, target, monkeypatch):
    write(data_dir / "鎖住.txt", b"locked")
    write(data_dir / "好的.txt", b"fine")
    enable(backup, target)
    real_open = fb._open_shared

    def fake_open(path):
        if path.endswith("鎖住.txt"):
            raise PermissionError(13, "in use")
        return real_open(path)

    monkeypatch.setattr(fb, "_open_shared", fake_open)
    result = backup.run_round()
    assert result["copied"] == 1 and result["failed_count"] == 1
    assert result["failed"][0]["path"] == "鎖住.txt" and "其他程式" in result["failed"][0]["error"]
    assert backup.status()["dirty"] is True, "失敗的檔案下一輪再試"
    monkeypatch.setattr(fb, "_open_shared", real_open)
    assert backup.run_round()["copied"] == 1


def test_missing_backup_folder_fails_the_round(backup, data_dir, target):
    write(data_dir / "a.txt", b"one")
    enable(backup, target)
    target.rmdir()
    result = backup.run_round()
    assert "找不到備份位置" in result["error"] and result["copied"] == 0
    assert not target.exists(), "外接硬碟沒接上時不在別處亂建"
    assert backup.status()["dirty"] is True


def test_not_enough_space_stops_the_round(backup, data_dir, target, disk):
    write(data_dir / "a.txt", b"one")
    enable(backup, target)
    disk.free = 10
    result = backup.run_round()
    assert "空間不夠" in result["error"]
    assert not (files_dir(target) / "a.txt").exists()


@pytest.mark.skipif(os.name != "nt", reason="長路徑寫法只有 Windows 有")
def test_space_check_uses_the_long_path_form(backup, data_dir, target, disk, monkeypatch):
    """很深的檔案，所在資料夾的路徑可能超過 260 個字：查剩餘空間也要用長路徑的寫法，不然那個檔案每一輪都會讓備份中止。"""
    write(data_dir / "深" / "a.txt", b"one")
    enable(backup, target)
    asked = []

    def free(path):
        asked.append(path)
        return disk(path)

    monkeypatch.setattr(backup, "_disk_free", free)
    result = backup.run_round()
    assert result["error"] is None and result["copied"] == 1
    assert asked and all(path.startswith("\\\\?\\") for path in asked), asked


@pytest.mark.parametrize("before", [None, "2026-12-01T00:00:00Z"])
def test_stopped_round_does_not_count_as_checked(backup, data_dir, target, settings, monkeypatch, before):
    """服務停止或備份被關掉時停下的那一輪不算檢查過：檢查時間改回原本的，下次啟動馬上接著做，不用多等一個週期。"""
    write(data_dir / "a.txt", b"x")
    write(data_dir / "b.txt", b"y")
    enable(backup, target)
    if before is None:
        settings.delete(fb.CHECKED_AT)
    else:
        settings.set(fb.CHECKED_AT, before)
    real_copy = backup._copy_file

    def copy_then_stop(*args):
        real_copy(*args)
        backup._cancel.set()

    monkeypatch.setattr(backup, "_copy_file", copy_then_stop)
    result = backup.run_round()
    assert "停下來" in result["error"]
    assert settings.get(fb.CHECKED_AT) == before


def test_failed_round_still_counts_as_checked(backup, data_dir, target, settings, clock):
    """備份位置不見這類失敗照樣記下檢查時間：不然每次醒來都會重試。"""
    write(data_dir / "a.txt", b"x")
    enable(backup, target)
    target.rmdir()
    result = backup.run_round()
    assert "找不到備份位置" in result["error"]
    assert from_iso(settings.get(fb.CHECKED_AT)) == clock()


def test_result_is_kept_for_the_page(backup, data_dir, target, clock):
    write(data_dir / "a.txt", b"one")
    enable(backup, target, interval_hours=3)
    backup.run_round()
    status = backup.status()
    assert status["last"]["copied"] == 1 and status["last"]["folder"] == str(target)
    assert status["dirty"] is False
    assert status["next_at"] == (clock() + __import__("datetime").timedelta(hours=3)).isoformat().replace("+00:00", "Z") \
        or status["next_at"].startswith("2026-12-04T06:00")


def test_turning_off_stops_a_round_in_progress(backup, data_dir, target, monkeypatch):
    for n in range(5):
        write(data_dir / f"{n}.txt", b"x")
    enable(backup, target)
    real_copy = backup._copy_file
    calls = []

    def copy_then_turn_off(*args):
        calls.append(1)
        real_copy(*args)
        backup.configure(enabled=False)

    monkeypatch.setattr(backup, "_copy_file", copy_then_turn_off)
    result = backup.run_round()
    assert len(calls) == 1 and "停下來" in result["error"]


def test_switching_folder_just_as_a_round_starts_still_stops_it(backup, data_dir, target, tmp_path, monkeypatch):
    """換位置剛好卡在一輪開始時：那一輪讀到舊位置的話，一定要看到停止，不能把整份複製到舊位置。"""
    write(data_dir / "a.txt", b"x")
    enable(backup, target)
    other = tmp_path / "other"
    real_clock = backup._clock
    switched = []

    def clock_then_switch():
        if not switched:  # run_round 讀完位置後第一次看時間：這時換位置
            switched.append(1)
            backup.configure(folder=str(other))
        return real_clock()

    monkeypatch.setattr(backup, "_clock", clock_then_switch)
    result = backup.run_round()
    assert result["folder"] == str(target) and "停下來" in result["error"]
    assert not (files_dir(target) / "a.txt").exists()


def test_leftover_temporary_files_are_cleaned_after_a_restart(backup, data_dir, target):
    write(data_dir / "a.txt", b"x")
    enable(backup, target)
    files_dir(target).mkdir(parents=True)
    leftover = files_dir(target) / ".arthur-backup-0123456789ab.tmp"
    leftover.write_bytes(b"half")
    backup.run_round()
    assert not leftover.exists() and (files_dir(target) / "a.txt").exists()


def test_unexpected_error_keeps_the_round_for_next_time(backup, data_dir, target, monkeypatch):
    write(data_dir / "a.txt", b"x")
    enable(backup, target)

    def boom(*args, **kwargs):
        raise RuntimeError("沒想到")

    monkeypatch.setattr(backup, "_copy_tree", boom)
    result = backup.run_round()
    assert "沒想到" in result["error"] and backup.status()["dirty"] is True


def test_run_now_shows_running_before_the_round_starts(backup, target):
    enable(backup, target)
    backup.request_run()
    assert backup.status()["running"] is True, "還沒開始跑也要顯示在跑，畫面不會閃「沒在跑」"
    backup.configure(enabled=False)
    assert backup.status()["running"] is False


# ---------------------------------------------------------------- 排程


def wait_for(condition, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def test_thread_runs_right_after_turning_on(backup, data_dir, target):
    write(data_dir / "a.txt", b"one")
    backup.start()
    try:
        enable(backup, target)
        assert wait_for(lambda: (files_dir(target) / "a.txt").exists())
    finally:
        backup.stop()


def test_no_changes_means_no_round(backup, data_dir, target, clock, settings):
    write(data_dir / "a.txt", b"one")
    enable(backup, target, interval_hours=1)
    backup.run_round()
    rounds = []
    backup.run_round = lambda: rounds.append(1)  # type: ignore[method-assign]
    clock.advance(hours=2)
    backup.start()
    try:
        assert wait_for(lambda: from_iso(settings.get(fb.CHECKED_AT)) == clock())
        assert rounds == [], "時間到了但沒有改動：不比對、不碰磁碟，只把下一次往後排"
        backup.mark_dirty()
        clock.advance(hours=1)
        backup._wake.set()
        assert wait_for(lambda: len(rounds) >= 1)
    finally:
        backup.stop()


def test_run_now_ignores_the_schedule(backup, data_dir, target):
    enable(backup, target, interval_hours=168)
    backup.run_round()
    write(data_dir / "b.txt", b"new")
    backup.start()
    try:
        backup.request_run()
        assert wait_for(lambda: (files_dir(target) / "b.txt").exists())
    finally:
        backup.stop()


# ---------------------------------------------------------------- 服務與管理入口


@pytest.fixture
def admin(service):
    return make_caller(service)


def test_admin_api_round_trip(admin, service, tmp_path):
    reply = admin("GET", "/admin/v1/backup")
    assert reply.status_code == 200 and reply.json["enabled"] is False

    reply = admin("PUT", "/admin/v1/backup", json={"enabled": True})
    assert reply.status_code == 400 and "備份位置" in reply.json["message"]

    assert admin("POST", "/admin/v1/backup/run").status_code == 400, "還沒打開不能備份"

    folder = tmp_path / "F" / "ArthurDrive 備份"
    folder.parent.mkdir()
    reply = admin("PUT", "/admin/v1/backup", json={"enabled": True, "folder": str(folder), "interval_hours": 12})
    assert reply.status_code == 200, reply.json
    assert reply.json["enabled"] is True and reply.json["interval_hours"] == 12 and folder.is_dir()
    assert service.events.query(action="backup_settings")[0]["detail"]["folder"] == str(folder)

    assert admin("PUT", "/admin/v1/backup", json={"folder": str(folder), "extra": 1}).status_code == 400
    assert admin("POST", "/admin/v1/backup/run").status_code == 202


def test_changes_through_the_service_mark_the_backup(service, data_dir):
    backup = service.folder_backup
    backup._dirty = False
    service.storage._notify("uploaded", ("a.txt",), 3)
    assert backup.status()["dirty"] is True

    backup._dirty = False
    service._explorer_changed()
    assert backup.status()["dirty"] is True, "檔案總管的改動也標"


def test_settings_are_saved_together(backup, target, settings, monkeypatch):
    """三個設定在同一個交易裡：寫到一半失敗，全部退回，不會只存到備份位置。"""
    real_set = settings.set

    def failing_set(key, value):
        if key == fb.ENABLED:
            raise OSError("磁碟滿了")
        real_set(key, value)

    monkeypatch.setattr(settings, "set", failing_set)
    with pytest.raises(OSError):
        backup.configure(enabled=True, folder=str(target), interval_hours=rules.BACKUP_INTERVAL_HOURS[0])
    monkeypatch.undo()
    assert backup.folder is None and not backup.enabled
    assert settings.get(fb.INTERVAL) is None


def test_round_reports_progress_for_every_file(data_dir, settings, events, home_dir, clock, disk, target):
    ticks = []
    backup = FolderBackup(
        str(data_dir), settings, events, home=str(home_dir), database_backups=str(home_dir / "backups"),
        clock=clock, disk_free=disk, progress=lambda: ticks.append(1),
    )
    write(data_dir / "a.txt", b"a")
    write(data_dir / "sub" / "b.txt", b"b")
    enable(backup, target)
    backup.run_round()
    assert len(ticks) >= 3, "每個項目（和複製的每一塊）都算有進度，保持清醒才知道備份還在動"
