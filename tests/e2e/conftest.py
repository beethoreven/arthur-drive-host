"""端對端測試的 fixture：每個測試一套全新的阿舍雲，用 client 模組連進去。"""

from __future__ import annotations

import shutil

import pytest

from arthur_drive import Drive
from arthur_drive.transport import HttpTransport
from arthur_drive_host.core import rules as host_rules

from e2e_harness import APP, STALL_TIMEOUT, Cloud, FaultProxy, ServiceProcess


@pytest.fixture
def cloud(tmp_path):
    """照第一次設定的步驟（setup、serve、app add）建一套，測試結束時正常停止服務。"""
    if shutil.disk_usage(tmp_path).free < host_rules.MIN_FREE_DISK_BYTES + host_rules.GB:
        pytest.skip("暫存資料夾所在的硬碟剩不到 21 GB：服務會拒絕所有上傳")
    home = tmp_path / "host-home"
    cloud = Cloud(
        home=home,
        data=tmp_path / "data",
        key_file=tmp_path / f"{APP}.key",
        service=ServiceProcess(home, tmp_path / "service.log"),
    )
    cloud.host("setup", "--data", str(cloud.data))  # 服務還沒啟動：直接記下雲端資料夾
    cloud.service.start()
    try:
        cloud.host("app", "add", APP, "--key-file", str(cloud.key_file))  # 經過執行中服務的管理入口
        yield cloud
    finally:
        # 準備到一半失敗（例如 app add）也要停掉服務，不然它會一直在背景跑下去。
        cloud.service.stop()


@pytest.fixture
def proxy(cloud):
    """client 與服務之間的故障轉送站。服務重新啟動後沿用同一個埠號，轉送站不用換。"""
    relay = FaultProxy(cloud.service.port)
    yield relay
    relay.close()


@pytest.fixture
def make_drive(tmp_path):
    """建立 client。佇列放在這個測試的臨時資料夾；同一個 spool 名稱就是共用同一個佇列。"""
    drives: list[Drive] = []

    def build(url: str, key: str, *, spool: str = "spool") -> Drive:
        transport = HttpTransport(
            url, key, user_agent="arthur-drive-client/e2e", connect_timeout=5.0, stall_timeout=STALL_TIMEOUT
        )
        drive = Drive(url, key, spool_dir=tmp_path / spool, transport=transport)
        drives.append(drive)
        return drive

    yield build
    for drive in drives:
        drive.close()
