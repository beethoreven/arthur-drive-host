"""管理指令：在臨時的設定資料夾裡起一個服務（同一個行程裡），指令經過它的管理入口（真的 HTTP），看輸出與結果。"""

from __future__ import annotations

import json
import os
import re

import pytest

from arthur_drive_host.awake import ThreadPower
from arthur_drive_host.cli import main
from arthur_drive_host.db import Database
from arthur_drive_host.home import Home
from arthur_drive_host.service import Service, configure_data_root
from arthur_drive_host.settings import Settings


@pytest.fixture
def home(tmp_path):
    return Home(tmp_path / "home")


@pytest.fixture
def run(home, capsys):
    def run(*args: str) -> tuple[int, str, str]:
        code = main(["--home", home.path, *args])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run


@pytest.fixture
def start_service(home, disk, verifier):
    started: list[Service] = []

    def start(data_dir=None) -> Service:
        home.ensure()
        svc = Service(home, power=ThreadPower(), disk_free=disk, google_verifier=verifier)
        if data_dir is not None:
            configure_data_root(svc.settings, str(data_dir), create=False)
        svc.start(private_port=0, public_port=0)
        started.append(svc)
        return svc

    yield start
    for svc in started:
        if svc.admin_server is not None:
            svc.stop()


@pytest.fixture
def running(start_service, data_dir):
    return start_service(data_dir)


def stored_settings(home) -> tuple[Database, Settings]:
    db = Database(home.db_path)
    return db, Settings(db)


# ---------------------------------------------------------------- 服務沒在執行時


def test_setup_without_service_writes_settings_directly(run, tmp_path, home):
    target = tmp_path / "new-data"
    code, out, err = run("setup", "--data", str(target), "--port", "50000")
    assert code == 0, err
    assert "雲端資料夾" in out and "50000" in out
    assert (target / ".arthur-drive" / "trash").is_dir(), "資料夾不存在就建立，並建好阿舍雲自己用的資料夾"
    db, settings = stored_settings(home)
    try:
        assert settings.private_port == 50000
        assert os.path.normcase(settings.data_root) == os.path.normcase(os.path.realpath(target))
    finally:
        db.close()


def test_setup_rejects_folder_without_parent(run, tmp_path):
    code, _, err = run("setup", "--data", str(tmp_path / "missing" / "data"))
    assert code == 1 and "上一層資料夾不存在" in err


def test_status_without_service_reads_the_database(run, data_dir):
    run("setup", "--data", str(data_dir))
    code, out, _ = run("status")
    assert code == 0
    assert "沒有在執行" in out and "雲端資料夾" in out and "09:00–24:00" in out


def test_commands_that_change_things_need_the_service(run, data_dir):
    run("setup", "--data", str(data_dir))
    code, _, err = run("app", "add", "diary")
    assert code == 1 and "沒有在執行" in err and "serve" in err


def test_stale_runtime_file_counts_as_not_running(run, home, data_dir):
    run("setup", "--data", str(data_dir))
    with open(home.runtime_path, "w", encoding="utf-8") as handle:
        json.dump({"pid": 1, "admin_port": 9, "token": "x" * 64}, handle)  # 當掉的服務留下的
    code, out, _ = run("status")
    assert code == 0 and "沒有在執行" in out


# ---------------------------------------------------------------- 經過管理入口


def test_setup_through_a_waiting_service(run, start_service, data_dir):
    svc = start_service()
    assert svc.state == "setup_required"
    code, out, err = run("setup", "--data", str(data_dir))
    assert code == 0, err
    assert "服務已開始" in out and svc.state == "running", "服務在等設定時，setup 經過管理入口讓它開始"


def test_app_lifecycle(run, running):
    code, out, _ = run("app", "add", "diary")
    assert code == 0 and "apps/diary" in out
    key = re.search(r"^(ad_\S+)$", out, re.MULTILINE).group(1)
    code, out, _ = run("app", "list")
    assert "diary" in out and key[:7] in out and key not in out, "清單只顯示金鑰開頭"
    assert run("app", "disable", "diary")[0] == 0
    assert running.apps.authenticate(key) is None, "停用後下一個請求就被拒絕"
    code, _, err = run("app", "add", "diary")
    assert code == 1 and "已經有" in err, "服務的錯誤訊息原樣轉給使用者"
    code, _, err = run("app", "remove", "diary")
    assert code == 1 and "--yes" in err, "刪除要明確確認"
    assert run("app", "remove", "diary", "--yes")[0] == 0
    assert running.apps.list() == []


def test_app_key_file(run, running, tmp_path):
    key_file = tmp_path / "diary.key"
    code, out, _ = run("app", "add", "diary", "--key-file", str(key_file))
    assert code == 0 and "ad_" not in out, "寫進檔案時不要再印在畫面上"
    assert key_file.read_text(encoding="utf-8").startswith("ad_")
    code, _, err = run("app", "rotate-key", "diary", "--key-file", str(key_file))
    assert code == 1 and "不覆蓋" in err


def test_quota(run, running):
    code, _, err = run("quota", "99")
    assert code == 1 and "100 到 1000" in err
    code, out, _ = run("quota", "200")
    assert code == 0 and "200 GB" in out
    assert running.settings.quota_gb == 200


def test_schedule_and_awake(run, running):
    code, out, _ = run("schedule", "08:00-12:00", "13:00-23:00")
    assert code == 0 and "08:00–12:00、13:00–23:00" in out
    assert run("schedule", "25:00-26:00")[0] == 1
    assert run("awake", "until", "02:00")[0] == 0
    assert running.settings.keep_awake_until is not None and running.settings.skip_until is None
    assert run("awake", "sleep-now")[0] == 0
    assert running.settings.keep_awake_until is None
    assert run("awake", "clear")[0] == 0
    assert running.settings.keep_awake_until is None and running.settings.skip_until is None
    code, out, _ = run("schedule", "--none")
    assert code == 0 and "不會自動叫醒電腦" in out


def test_program_space_limit(run, running):
    run("app", "add", "diary")
    code, _, err = run("app", "public-on", "diary")
    assert code == 1 and "空間上限" in err
    code, out, _ = run("app", "public-on", "diary", "--quota-gb", "2")
    assert code == 0 and "2.0 GB" in out
    code, out, _ = run("app", "quota", "diary", "3")
    assert code == 0 and "3.0 GB" in out
    code, _, err = run("app", "quota", "diary", "--none")
    assert code == 1 and "一定要有空間上限" in err
    assert run("app", "public-off", "diary")[0] == 0
    code, out, _ = run("app", "quota", "diary", "--none")
    assert code == 0 and "不設上限" in out
    assert "不設上限" in run("app", "list")[1]


def test_trash_and_usage(run, running, data_dir):
    (data_dir / "keep.txt").write_bytes(b"x" * 10)
    trash_id = running.storage.delete(("keep.txt",), "test")["trash_id"]
    code, out, _ = run("trash", "list")
    assert code == 0 and trash_id in out and "keep.txt" in out
    assert run("trash", "restore", trash_id)[0] == 0
    assert (data_dir / "keep.txt").exists()
    code, out, _ = run("usage", "--rescan")
    assert code == 0 and "4,096 bytes" in out, "很小的檔案至少算一個叢集"
    code, _, err = run("trash", "empty")
    assert code == 1 and "--yes" in err


def test_status_and_events(run, running):
    run("app", "add", "diary")
    code, out, _ = run("status")
    assert code == 0 and "執行中" in out and "雲端資料夾" in out and "diary" in out
    code, out, _ = run("events", "--action", "app_add")
    assert code == 0 and "app_add" in out and "diary" in out
    code, out, _ = run("events", "--action", "nothing-like-this")
    assert code == 0 and "沒有符合的紀錄" in out


def test_settings_for_web_login(run, running):
    assert run("settings", "set", "owner_email", "Me@Example.com")[0] == 0
    assert run("settings", "set", "web_url", "https://someone.github.io/arthur-drive-web")[0] == 0
    assert run("settings", "set", "public_enabled", "on")[0] == 0
    assert running.settings.owner_email == "me@example.com", "電子郵件一律存小寫"
    assert running.settings.web_url == "https://someone.github.io/arthur-drive-web/", "網址補上結尾的 /"
    assert running.settings.public_enabled is True
    code, out, _ = run("settings")
    assert code == 0 and "me@example.com" in out and "public_enabled" in out
    code, _, err = run("settings", "set", "web_url", "http://example.com/")
    assert code == 1 and "https" in err, "網頁只能是 https（本機測試的 localhost 例外）"
    code, _, err = run("settings", "set", "nothing", "1")
    assert code == 1 and "不認得" in err
    code, out, _ = run("settings", "set", "private_port", "50001")
    assert code == 0 and "重新啟動" in out, "埠號改了要重新啟動服務"


def test_share_and_link(run, running, data_dir):
    (data_dir / "相片").mkdir()
    run("settings", "set", "web_url", "https://someone.github.io/arthur-drive-web/")
    code, out, err = run("share", "add", "相片", "Friend@Gmail.com", "--role", "editor")
    assert code == 0, err
    assert "friend@gmail.com" in out and "編輯" in out and "https://someone.github.io/arthur-drive-web/" in out
    code, out, _ = run("share", "list")
    assert "相片" in out and "使用中" in out
    code, _, err = run("share", "add", "", "friend@gmail.com")
    assert code == 1 and "要指定位置" in err, "不能把整個雲端硬碟開給別人"

    code, out, _ = run("link", "add", "相片", "--days", "7")
    assert code == 0 and "#link=" in out
    [link] = running.links.list()
    assert run("link", "disable", str(link.id))[0] == 0
    assert running.links.by_code(link.code) is None, "停用後連結就打不開"
    code, out, _ = run("link", "list")
    assert "已停用" in out

    [share] = running.shares.list()
    assert run("share", "remove", str(share.id))[0] == 0
    assert running.shares.list() == []


def test_stop_asks_the_service_to_stop(run, running):
    code, out, _ = run("stop")
    assert code == 0 and "已要求服務停止" in out
    assert running.stop_requested.is_set(), "serve 指令等的就是這個"
