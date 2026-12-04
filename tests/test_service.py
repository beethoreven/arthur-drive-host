"""服務的啟動與停止：三個入口、還沒設定資料夾、開不起來時只留管理入口、runtime.json。"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading

import pytest

from arthur_drive_host import service as service_module
from arthur_drive_host.awake import ThreadPower
from arthur_drive_host.home import Home
from arthur_drive_host.service import Service, configure_data_root


@pytest.fixture
def make_service(tmp_path, clock, disk, verifier):
    created: list[Service] = []

    def make(*, data_dir=None) -> Service:
        home = Home(tmp_path / "home")
        home.ensure()
        svc = Service(home, power=ThreadPower(), clock=clock, disk_free=disk, google_verifier=verifier)
        if data_dir is not None:
            configure_data_root(svc.settings, str(data_dir), create=False)
        created.append(svc)
        return svc

    yield make
    for svc in created:
        if svc.admin_server is not None:
            svc.stop()


def test_start_opens_three_entrances_and_writes_runtime(make_service, data_dir):
    svc = make_service(data_dir=data_dir)
    ports = svc.start(private_port=0, public_port=0)
    assert svc.state == "running"
    assert all(isinstance(port, int) and port > 0 for port in ports.values()), ports
    assert len(set(ports.values())) == 3, "三個入口各聽各的埠"
    with open(svc.home.runtime_path, encoding="utf-8") as handle:
        info = json.load(handle)
    assert info["admin_port"] == ports["admin"] and info["token"] == svc.admin_token
    assert info["pid"] == os.getpid() and info["state"] == "running"
    svc.stop()
    assert not os.path.exists(svc.home.runtime_path), "服務結束時刪掉 runtime.json"


def test_without_data_root_only_admin_entrance_runs(make_service, data_dir):
    svc = make_service()
    ports = svc.start(private_port=0, public_port=0)
    assert svc.state == "setup_required"
    assert ports["admin"] and ports["private"] is None and ports["public"] is None
    svc.setup(str(data_dir), create=False)
    assert svc.state == "running", "setup 之後開始存放與另外兩個入口"
    assert svc.ports()["private"] and svc.ports()["public"]
    with open(svc.home.runtime_path, encoding="utf-8") as handle:
        assert json.load(handle)["state"] == "running", "runtime.json 跟著更新"


def test_setup_tells_listeners_the_new_state(make_service, data_dir):
    svc = make_service()
    svc.start(private_port=0, public_port=0)
    seen: list[str] = []
    svc.state_listeners.append(lambda: seen.append(svc.state))
    svc.setup(str(data_dir), create=False)
    assert seen == ["running"], "設定完成後要通知：serve 再印一次狀態行，阿舍雲管理才知道雲端上線了"


def test_setup_that_cannot_start_still_reports_the_problem(make_service, data_dir):
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    try:
        svc = make_service()
        svc.start(private_port=blocker.getsockname()[1], public_port=0)
        seen: list[str] = []

        def broken() -> None:
            raise RuntimeError("輸出被關掉了")

        svc.state_listeners.extend([broken, lambda: seen.append(svc.state)])
        with pytest.raises(service_module.SetupRequired, match="開始服務失敗"):
            svc.setup(str(data_dir), create=False)
        assert seen == ["problem"], "失敗也是狀態改變；一個通知出錯不影響其他的"
        with open(svc.home.runtime_path, encoding="utf-8") as handle:
            assert json.load(handle)["state"] == "problem", "失敗時 runtime.json 也要更新"
    finally:
        blocker.close()


def test_port_in_use_keeps_admin_entrance_with_problem(make_service, data_dir):
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    try:
        svc = make_service(data_dir=data_dir)
        ports = svc.start(private_port=blocker.getsockname()[1], public_port=0)
        assert svc.state == "problem" and "埠號" in (svc.setup_problem or "")
        assert ports["admin"] and ports["private"] is None, "只留管理入口，讓阿舍雲管理說明原因"
        assert svc.storage is None and svc.awake is None, "開到一半的部分要收掉"
    finally:
        blocker.close()


def test_missing_data_root_is_a_problem_not_a_crash(make_service, data_dir, tmp_path):
    svc = make_service(data_dir=data_dir)
    svc.settings.data_root = str(tmp_path / "unplugged")
    svc.start(private_port=0, public_port=0)
    assert svc.state == "problem" and "找不到雲端資料夾" in svc.setup_problem


def test_admin_token_must_be_long_enough(tmp_path, verifier):
    home = Home(tmp_path / "home")
    home.ensure()
    with pytest.raises(ValueError, match="至少"):
        Service(home, power=ThreadPower(), google_verifier=verifier, admin_token="short")


def test_runtime_of_another_process_is_left_alone(make_service, data_dir):
    """runtime.json 已經被另一個服務（例如新啟動的那一個）改寫：結束時不能刪掉別人的。"""
    svc = make_service(data_dir=data_dir)
    svc.start(private_port=0, public_port=0)
    with open(svc.home.runtime_path, "w", encoding="utf-8") as handle:
        json.dump({"pid": os.getpid() + 1, "token": "x" * 64}, handle)
    svc.stop()
    assert os.path.exists(svc.home.runtime_path)


def test_stop_leaves_the_database_to_maintenance_still_running(make_service, data_dir, monkeypatch, caplog):
    """維護工作（例如很大的資料夾還在算用量）超過等待時間還沒結束：停止服務時不能把它正在用的連線關掉。"""
    svc = make_service(data_dir=data_dir)
    svc.open_storage()
    release = threading.Event()
    finished: list[bool] = []

    def slow_maintenance() -> dict[str, int]:
        conn = svc.db.connection()
        conn.execute("SELECT COUNT(*) FROM trash").fetchone()
        release.wait(10)
        conn.execute("SELECT COUNT(*) FROM trash").fetchone()  # 等完之後還在用同一條連線
        finished.append(True)
        return {}

    monkeypatch.setattr(svc.storage, "run_maintenance", slow_maintenance)
    monkeypatch.setattr(service_module, "MAINTENANCE_STOP_WAIT", 0.2)
    svc.start(private_port=0, public_port=0)
    with caplog.at_level(logging.WARNING, logger="arthur_drive_host.service"):
        svc.stop()
    release.set()
    assert svc.maintenance.join(5)
    assert finished == [True], "連線沒有被關掉，維護工作做得完"
    assert "維護工作" in caplog.text and "沒有結束" in caplog.text, "服務紀錄裡寫明為什麼沒關資料庫"
    svc.db.close()
