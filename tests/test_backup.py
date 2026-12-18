"""資料庫的備份與還原：資料庫被清空或換掉（例如防毒軟體的沙箱、誤刪）時，救得回設定、金鑰、分享與連結。"""

from __future__ import annotations

import datetime as dt
import os
import sqlite3

import pytest

from arthur_drive_host.api_admin import create_admin_app
from arthur_drive_host.awake import ThreadPower
from arthur_drive_host.backup import DAILY_KEEP, Backups
from arthur_drive_host.db import Database
from arthur_drive_host.home import Home
from arthur_drive_host.service import Service
from arthur_drive_host.settings import Settings

PORT = 50124


def make_caller(service):
    service.admin_port = PORT
    client = create_admin_app(service).test_client()

    def call(method, path, *, json=None):
        return client.open(
            path,
            method=method,
            json=json,
            headers={"Authorization": f"Bearer {service.admin_token}"},
            base_url=f"http://127.0.0.1:{PORT}",
        )

    return call


def backup_folder(service):
    return os.path.join(service.home.path, "backups")


def setting_in(path, key):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def wipe(home):
    for suffix in ("", "-wal", "-shm"):
        path = home.db_path + suffix
        if os.path.exists(path):
            os.remove(path)


def test_nothing_is_saved_until_the_cloud_folder_is_set(tmp_path):
    db = Database(os.fspath(tmp_path / "arthur-drive.db"))
    try:
        Backups(os.fspath(tmp_path / "backups"), db).save(dt.date(2026, 12, 4))
    finally:
        db.close()
    assert not (tmp_path / "backups").exists(), "沒有雲端資料夾的資料庫（新的或被清空的）不能拿去蓋掉好的備份"


def test_changes_through_the_admin_entrance_save_a_backup(service):
    call = make_caller(service)
    call("GET", "/admin/v1/overview")
    assert not os.path.exists(backup_folder(service)), "只看不改不存備份"

    assert call("PATCH", "/admin/v1/settings", json={"owner_email": "me@gmail.com"}).status_code == 200
    latest = os.path.join(backup_folder(service), "latest.db")
    assert setting_in(latest, "owner_email") == '"me@gmail.com"', "改完設定，latest.db 就是改過的內容"
    assert os.path.exists(os.path.join(backup_folder(service), "daily-2026-12-04.db")), "當天第一次也存每日備份"

    assert call("PATCH", "/admin/v1/settings", json={"owner_email": "bad"}).status_code == 400
    assert setting_in(latest, "owner_email") == '"me@gmail.com"', "失敗的請求不動備份"


def test_daily_backups_keep_the_last_seven_days(service):
    for offset in range(10):
        service.backups.save(dt.date(2026, 12, 1) + dt.timedelta(days=offset))
    dailies = sorted(name for name in os.listdir(backup_folder(service)) if name.startswith("daily-"))
    assert len(dailies) == DAILY_KEEP, "每日備份只留最近 7 天"
    assert dailies[0] == "daily-2026-12-04.db" and dailies[-1] == "daily-2026-12-10.db"


def test_saving_leaves_no_temporary_files_and_clears_old_ones(service):
    """複製時 SQLite 開的 -shm、-wal 要清掉（以前每次都留一個 .db.tmp-shm，清舊備份不認得，一直累積）；
    以前留下的暫存檔，下次存備份時清掉。"""
    folder = backup_folder(service)
    os.makedirs(folder, exist_ok=True)
    for leftover in ("daily-2026-11-01.db.tmp-shm", "latest.db.tmp", "latest.db.tmp-wal"):
        with open(os.path.join(folder, leftover), "wb") as handle:
            handle.write(b"x")
    for offset in range(3):
        service.backups.save(dt.date(2026, 12, 1) + dt.timedelta(days=offset))
    assert sorted(os.listdir(folder)) == [
        "daily-2026-12-01.db", "daily-2026-12-02.db", "daily-2026-12-03.db", "latest.db",
    ]


def test_a_wiped_database_offers_the_backup_and_restores_it(tmp_path, data_dir, clock, disk, verifier):
    home = Home(tmp_path / "home")
    home.ensure()
    first = Service(home, power=ThreadPower(), clock=clock, disk_free=disk, google_verifier=verifier)
    first_call = make_caller(first)
    try:
        first._requested_ports = (0, 0)
        assert first_call("POST", "/admin/v1/setup", json={"data_root": str(data_dir)}).status_code == 200
        reply = first_call("POST", "/admin/v1/apps", json={"name": "diary"})
        assert reply.status_code in (200, 201)
        (data_dir / "相片").mkdir()
        first.shares.create(("相片",), "friend@gmail.com", "viewer", actor="test")
        first.sessions.create("friend@gmail.com", "test")
        first.people.logged_in("friend@gmail.com", "Friend")
        first.people.logged_in("gone@gmail.com", "Gone")
        first.people.set_disabled("gone@gmail.com", True)
        first.save_backup()
    finally:
        first.stop()

    wipe(home)
    second = Service(home, power=ThreadPower(), clock=clock, disk_free=disk, google_verifier=verifier)
    second._requested_ports = (0, 0)
    call = make_caller(second)
    try:
        overview = call("GET", "/admin/v1/overview").json
        assert overview["state"] == "setup_required"
        candidates = overview["restore_candidates"]
        assert candidates, "資料庫被清空、但有備份時，要提供還原"
        newest = candidates[0]
        assert newest["data_root"] == os.path.realpath(data_dir) or newest["data_root"] == str(data_dir)
        assert newest["apps"] == 1

        assert call("POST", "/admin/v1/restore", json={"name": "../arthur-drive.db"}).status_code == 400, "只接受備份的名稱"
        assert call("POST", "/admin/v1/restore", json={"name": "daily-2000-01-01.db"}).status_code == 404

        reply = call("POST", "/admin/v1/restore", json={"name": newest["name"]})
        assert reply.status_code == 200 and reply.json["state"] == "running", reply.json
        assert reply.json["sessions_cleared"] is True and reply.json["active_shares"] == 1
        assert reply.json["active_apps"] == ["diary"], "還能用的程式金鑰列出來給擁有者確認"
        assert reply.json["active_people"] == ["friend@gmail.com"], "停用的人不列"
        assert second.sessions.list() == [], "備份裡的登入憑證可能早就收回了：還原後大家都要重新登入"
        assert [app.name for app in second.apps.list()] == ["diary"], "程式與金鑰一起回來"
        assert second.db.connection().execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert any(event["action"] == "restore_backup" for event in second.events.recent(5))
        assert call("GET", "/admin/v1/overview").json["restore_candidates"] == [], "設定好之後不再提供還原"
        assert call("POST", "/admin/v1/restore", json={"name": newest["name"]}).status_code == 409, "有設定時不能還原"
    finally:
        second.stop()


def test_restore_from_the_command_line_setup(tmp_path, data_dir):
    """服務沒在執行時用 setup 指令設定的，也有備份（這台電腦第一次設定就是這樣做的）。"""
    from arthur_drive_host.cli import main

    home = tmp_path / "home"
    assert main(["--home", str(home), "setup", "--data", str(data_dir)]) == 0
    latest = home / "backups" / "latest.db"
    assert latest.exists()
    db = Database(os.fspath(latest))
    try:
        assert Settings(db).data_root
    finally:
        db.close()


def test_setting_up_a_wiped_database_keeps_the_good_backup(tmp_path, data_dir, clock, disk, verifier):
    """資料庫被清空後在設定頁按了「開始」而不是「還原」：新資料庫存的備份不能蓋掉舊資料庫的。"""
    home = Home(tmp_path / "home")
    home.ensure()
    first = Service(home, power=ThreadPower(), clock=clock, disk_free=disk, google_verifier=verifier)
    first._requested_ports = (0, 0)
    try:
        call = make_caller(first)
        assert call("POST", "/admin/v1/setup", json={"data_root": str(data_dir)}).status_code == 200
        assert call("POST", "/admin/v1/apps", json={"name": "diary"}).status_code in (200, 201)
    finally:
        first.stop()

    wipe(home)
    second = Service(home, power=ThreadPower(), clock=clock, disk_free=disk, google_verifier=verifier)
    second._requested_ports = (0, 0)
    try:
        call = make_caller(second)
        assert call("POST", "/admin/v1/setup", json={"data_root": str(data_dir)}).status_code == 200
        names = os.listdir(backup_folder(second))
        kept = [name for name in names if name.startswith("kept-")]
        assert len(kept) == 1, names
        summary = {item["name"]: item for item in second.backups.candidates()}
        assert summary[kept[0]]["apps"] == 1, "舊資料庫的備份改名留著，還列得出來"
        assert summary["latest.db"]["apps"] == 0

        assert call("POST", "/admin/v1/apps", json={"name": "other"}).status_code in (200, 201)
        assert [name for name in os.listdir(backup_folder(second)) if name.startswith("kept-")] == kept, (
            "同一個資料庫之後的備份照常覆蓋 latest.db"
        )
    finally:
        second.stop()


def test_a_backup_from_a_newer_version_is_refused_before_anything_is_written(service, tmp_path):
    service.save_backup()
    latest = os.path.join(backup_folder(service), "latest.db")
    conn = sqlite3.connect(latest)
    conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    before = service.db.connection().execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    with pytest.raises(ValueError, match="較新版本"):
        service.backups.restore_into("latest.db")
    after = service.db.connection().execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]
    assert after == before, "拒絕之前不能先把備份寫進目前的資料庫"
