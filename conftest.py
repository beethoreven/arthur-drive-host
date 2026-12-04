"""測試共用的 fixture：臨時的雲端資料夾與資料庫、假的時鐘與假的硬碟剩餘空間、組好的服務。"""

from __future__ import annotations

import datetime as dt
import os
import sys

import pytest

from arthur_drive_host.auth_google import GoogleIdentity, LoginRejected
from arthur_drive_host.awake import ThreadPower
from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import DataRoot
from arthur_drive_host.db import Database, Events
from arthur_drive_host.home import Home
from arthur_drive_host.service import Service, configure_data_root
from arthur_drive_host.settings import Settings
from arthur_drive_host.storage import Storage
from arthur_drive_host.timeutil import UTC


def pytest_collection_modifyitems(config, items):
    if sys.platform == "win32":
        return
    skip = pytest.mark.skip(reason="只在 Windows 上跑")
    for item in items:
        if item.get_closest_marker("windows"):
            item.add_marker(skip)


class FakeClock:
    """可以手動往前撥的時鐘（UTC）。"""

    def __init__(self, now: dt.datetime) -> None:
        self.now = now

    def __call__(self) -> dt.datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += dt.timedelta(**delta)


class FakeDisk:
    """假的硬碟剩餘空間，預設很充裕。"""

    def __init__(self, free: int = 2000 * rules.GB) -> None:
        self.free = free

    def __call__(self, _path: str) -> int:
        return self.free


@pytest.fixture
def clock():
    return FakeClock(dt.datetime(2026, 12, 4, 3, 0, tzinfo=UTC))


@pytest.fixture
def disk():
    return FakeDisk()


@pytest.fixture
def data_dir(tmp_path):
    path = tmp_path / "data"
    path.mkdir()
    return path


@pytest.fixture
def db(tmp_path):
    database = Database(os.fspath(tmp_path / "arthur-drive.db"))
    yield database
    database.close()


@pytest.fixture
def settings(db):
    return Settings(db)


@pytest.fixture
def events(db, clock):
    return Events(db, clock=clock)


@pytest.fixture
def root(data_dir):
    return DataRoot(data_dir)


@pytest.fixture
def storage(root, db, settings, events, clock, disk):
    store = Storage(root, db, settings, events, disk_free=disk, clock=clock)
    store.prepare()
    return store


class FakeVerifier:
    """假的 Google 驗證：credential 寫成 "good:<email>" 就當作那個帳號（"good:<email>#<sub>" 指定 Google 的
    身分編號，模擬同一個地址換了人），其他一律拒絕。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, credential: str, client_id: str) -> GoogleIdentity:
        self.calls.append((credential, client_id))
        if not credential.startswith("good:"):
            raise LoginRejected("Google 的登入憑證無效")
        email, _, subject = credential[len("good:") :].lower().partition("#")
        return GoogleIdentity(email=email, name=email.split("@")[0], subject=subject or "sub-" + email)


@pytest.fixture
def verifier():
    return FakeVerifier()


@pytest.fixture
def service(tmp_path, data_dir, clock, disk, verifier):
    """設定好雲端資料夾、打開存放的服務（不開入口、不開執行緒）：用 Flask 的測試用戶端直接呼叫各入口。"""
    home = Home(tmp_path / "home")
    home.ensure()
    svc = Service(home, power=ThreadPower(), clock=clock, disk_free=disk, google_verifier=verifier)
    configure_data_root(svc.settings, str(data_dir), create=False)
    svc.open_storage()
    yield svc
    svc.stop()
