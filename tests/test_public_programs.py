"""程式從公開入口（Funnel）連：程式的裝置不必裝 Tailscale，只要網址與金鑰。"""

from __future__ import annotations

import hashlib
import sqlite3

import pytest
from werkzeug.test import Client

from arthur_drive_host.api_admin import create_admin_app
from arthur_drive_host.api_program import create_program_app
from arthur_drive_host.api_web import create_web_app
from arthur_drive_host.db import SCHEMA_VERSION, Database
from arthur_drive_host.service import PublicEntrance

ADMIN_PORT = 50125


@pytest.fixture
def key(service):
    _, key = service.apps.create("diary")
    return key


@pytest.fixture
def entrance(service):
    """跟服務實際開在公開埠上的同一個組合。"""
    service.settings.public_enabled = True
    return Client(PublicEntrance(create_web_app(service), create_program_app(service, public=True)))


def auth(key):
    return {"Authorization": f"Bearer {key}", "User-Agent": "my-script/1.0"}


def put(entrance, key, path, data):
    headers = {**auth(key), "X-Arthur-Sha256": hashlib.sha256(data).hexdigest()}
    return entrance.put(f"/api/v1/content/{path}", data=data, headers=headers)


def test_program_must_be_allowed_before_it_can_use_the_public_entrance(entrance, key, service):
    reply = entrance.get("/api/v1/hello", headers=auth(key))
    assert reply.status_code == 403 and reply.json["error"] == "public_not_allowed", "預設只能走私人入口"
    event = service.events.recent(1)[0]
    assert event["action"] == "rejected" and event["actor"] == "app:diary"
    assert event["detail"]["reason"] == "public_not_allowed"

    service.apps.set_public("diary", True)
    reply = entrance.get("/api/v1/hello", headers=auth(key))
    assert reply.status_code == 200 and reply.json["entrance"] == "public" and reply.json["app"] == "diary"


def test_allowed_program_reads_and_writes_only_its_own_folder(entrance, key, service, data_dir):
    service.apps.set_public("diary", True)
    assert put(entrance, key, "2026/12-04.json", b'{"mood": 5}').status_code == 201
    assert (data_dir / "apps" / "diary" / "2026" / "12-04.json").read_bytes() == b'{"mood": 5}'
    assert entrance.get("/api/v1/content/2026/12-04.json", headers=auth(key)).data == b'{"mood": 5}'
    assert entrance.get("/api/v1/entries/../other", headers=auth(key)).status_code == 400, "範圍跟私人入口一樣"


def test_turning_it_off_takes_effect_on_the_next_request(entrance, key, service):
    service.apps.set_public("diary", True)
    assert entrance.get("/api/v1/hello", headers=auth(key)).status_code == 200
    service.apps.set_public("diary", False)
    assert entrance.get("/api/v1/hello", headers=auth(key)).status_code == 403


def test_public_switch_off_closes_programs_too(entrance, key, service):
    service.apps.set_public("diary", True)
    service.settings.public_enabled = False
    reply = entrance.get("/api/v1/hello", headers=auth(key))
    assert reply.status_code == 503 and reply.json["error"] == "public_disabled"


def test_private_entrance_ignores_the_public_switch(service, key):
    """沒允許從網際網路連的程式，私人入口照常能用。"""
    private = create_program_app(service).test_client()
    reply = private.get("/api/v1/hello", headers=auth(key))
    assert reply.status_code == 200 and reply.json["entrance"] == "private"


def test_browser_pages_cannot_call_the_program_api(entrance, key, service):
    service.apps.set_public("diary", True)
    reply = entrance.get("/api/v1/hello", headers={**auth(key), "Origin": "https://evil.example"})
    assert reply.status_code == 403 and reply.json["error"] == "origin_not_allowed", "外流的金鑰不能被網頁拿去用"


def test_bad_keys_are_limited_and_their_upload_is_not_read(service):
    service.settings.public_enabled = True
    entrance = Client(
        PublicEntrance(create_web_app(service), create_program_app(service, public=True, anonymous_per_minute=2))
    )
    bad = {"Authorization": "Bearer ad_wrong"}
    assert entrance.get("/api/v1/hello", headers=bad).status_code == 401
    reply = entrance.put("/api/v1/content/x.bin", data=b"x" * 1000, headers={**bad, "X-Arthur-Sha256": "0" * 64})
    assert reply.status_code == 401 and reply.headers["Connection"] == "close", "沒讀內容就拒絕"
    assert entrance.get("/api/v1/hello", headers=bad).status_code == 429, "沒帶有效金鑰的請求有每分鐘的上限"
    rejected = [event for event in service.events.recent(10) if event["action"] == "rejected"]
    assert rejected and all(event["detail"]["entrance"] == "public" for event in rejected)
    assert all("tailnet_user" not in event["detail"] for event in rejected), "公開入口不記轉送來的身分標頭"


def test_web_requests_still_reach_the_web_api(entrance):
    reply = entrance.get("/web/v1/ping")
    assert reply.status_code == 200 and reply.json["service"] == "arthur-drive"


def test_manager_turns_it_on_and_off(service, key):
    service.admin_port = ADMIN_PORT
    admin = create_admin_app(service).test_client()
    headers = {"Authorization": f"Bearer {service.admin_token}"}
    base = f"http://127.0.0.1:{ADMIN_PORT}"
    assert admin.get("/admin/v1/apps", headers=headers, base_url=base).json["apps"][0]["public"] is False
    reply = admin.post("/admin/v1/apps/diary/public-on", headers=headers, base_url=base)
    assert reply.status_code == 200 and reply.json["app"]["public"] is True and reply.json["app"]["public_at"]
    reply = admin.post("/admin/v1/apps/diary/public-off", headers=headers, base_url=base)
    assert reply.json["app"]["public"] is False
    actions = [event["action"] for event in service.events.recent(2)]
    assert actions == ["app_public_off", "app_public_on"]


def test_older_database_gets_the_new_column(tmp_path):
    """舊版的資料庫（版本 2，沒有 public_at）打開時補上欄位，原本的程式都是「不允許」。"""
    path = str(tmp_path / "old.db")
    db = Database(path)
    db.connection().execute(
        "INSERT INTO apps(name, root, key_hash, key_hint, created_at) VALUES('old', 'apps/old', 'h', 'ad_1234', 'x')"
    )
    db.close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE apps DROP COLUMN public_at")
    conn.execute("UPDATE meta SET value = '2' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    db = Database(path)
    try:
        row = db.connection().execute("SELECT public_at FROM apps WHERE name = 'old'").fetchone()
        assert row["public_at"] is None
        version = db.connection().execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        assert int(version["value"]) == SCHEMA_VERSION
    finally:
        db.close()
