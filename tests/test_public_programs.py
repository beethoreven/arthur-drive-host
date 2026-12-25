"""程式從公開入口（Funnel）連：程式的裝置不必裝 Tailscale，只要網址與金鑰。"""

from __future__ import annotations

import hashlib
import sqlite3

import pytest
from werkzeug.test import Client

from arthur_drive_host.api_admin import create_admin_app
from arthur_drive_host.api_program import create_program_app
from arthur_drive_host.api_web import create_web_app
from arthur_drive_host.authz import Apps
from arthur_drive_host.core import rules
from arthur_drive_host.db import SCHEMA_VERSION, Database
from arthur_drive_host.service import PublicEntrance
from arthur_drive_host.storage import trash_cost

ADMIN_PORT = 50125
QUOTA = rules.LINK_QUOTA_MIN_BYTES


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

    service.apps.set_public("diary", True, quota_bytes=QUOTA)
    reply = entrance.get("/api/v1/hello", headers=auth(key))
    assert reply.status_code == 200 and reply.json["entrance"] == "public" and reply.json["app"] == "diary"


def test_allowed_program_reads_and_writes_only_its_own_folder(entrance, key, service, data_dir):
    service.apps.set_public("diary", True, quota_bytes=QUOTA)
    assert put(entrance, key, "2026/12-04.json", b'{"mood": 5}').status_code == 201
    assert (data_dir / "apps" / "diary" / "2026" / "12-04.json").read_bytes() == b'{"mood": 5}'
    assert entrance.get("/api/v1/content/2026/12-04.json", headers=auth(key)).data == b'{"mood": 5}'
    assert entrance.get("/api/v1/entries/../other", headers=auth(key)).status_code == 400, "範圍跟私人入口一樣"


def test_turning_it_off_takes_effect_on_the_next_request(entrance, key, service):
    service.apps.set_public("diary", True, quota_bytes=QUOTA)
    assert entrance.get("/api/v1/hello", headers=auth(key)).status_code == 200
    service.apps.set_public("diary", False)
    assert entrance.get("/api/v1/hello", headers=auth(key)).status_code == 403


def test_public_switch_off_closes_programs_too(entrance, key, service):
    service.apps.set_public("diary", True, quota_bytes=QUOTA)
    service.settings.public_enabled = False
    reply = entrance.get("/api/v1/hello", headers=auth(key))
    assert reply.status_code == 503 and reply.json["error"] == "public_disabled"


def test_private_entrance_ignores_the_public_switch(service, key):
    """沒允許從網際網路連的程式，私人入口照常能用。"""
    private = create_program_app(service).test_client()
    reply = private.get("/api/v1/hello", headers=auth(key))
    assert reply.status_code == 200 and reply.json["entrance"] == "private"


def test_browser_pages_cannot_call_the_program_api(entrance, key, service):
    service.apps.set_public("diary", True, quota_bytes=QUOTA)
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

    def call(method, path, body=None):
        return admin.open(path, method=method, json=body, headers=headers, base_url=base)

    refused = call("POST", "/admin/v1/apps/diary/public-on")
    assert refused.status_code == 400 and "空間上限" in refused.json["message"], "金鑰會放到外面去的，一定要有上限"
    reply = call("POST", "/admin/v1/apps/diary/public-on", {"quota_bytes": QUOTA})
    assert reply.status_code == 200 and reply.json["app"]["public"] is True and reply.json["app"]["public_at"]
    assert reply.json["app"]["quota_bytes"] == QUOTA and reply.json["app"]["used_bytes"] == 0
    assert call("PUT", "/admin/v1/apps/diary/quota", {"quota_bytes": None}).status_code == 400, "允許時不能拿掉上限"
    assert call("PUT", "/admin/v1/apps/diary/quota", {"quota_bytes": 5}).status_code == 400, "太小"
    assert call("PUT", "/admin/v1/apps/diary/quota", {"quota_bytes": QUOTA * 2}).json["app"]["quota_bytes"] == QUOTA * 2
    assert call("GET", "/admin/v1/apps/diary/quota").json == {"quota_bytes": QUOTA * 2, "used_bytes": 0}
    reply = call("POST", "/admin/v1/apps/diary/public-off")
    assert reply.json["app"]["public"] is False
    assert call("POST", "/admin/v1/apps/diary/public-on").status_code == 200, "之前設過的上限還在"
    call("POST", "/admin/v1/apps/diary/public-off")
    assert call("PUT", "/admin/v1/apps/diary/quota", {"quota_bytes": None}).json["app"]["quota_bytes"] is None
    actions = [event["action"] for event in service.events.recent(5)]
    assert actions == ["app_quota", "app_public_off", "app_public_on", "app_public_off", "app_quota"]


def test_a_program_stops_at_its_own_limit(entrance, key, service, data_dir):
    """程式用完自己的上限時，只有它不能再上傳；別的程式與擁有者照常。兩個入口都算。"""
    _, other = service.apps.create("other")
    service.apps.set_public("diary", True, quota_bytes=QUOTA)
    service.apps.set_public("other", True, quota_bytes=QUOTA)
    (data_dir / "apps" / "diary").mkdir(parents=True)  # 第一次上傳時要順便建的資料夾也會先算進去
    big = b"a" * (QUOTA - rules.item_cost())
    assert put(entrance, key, "big.bin", big).status_code == 201

    asked = entrance.post("/api/v1/uploads", headers=auth(key), json={"path": "b.bin", "size": 5000, "sha256": "0" * 64})
    assert asked.status_code == 507 and asked.json["error"] == "folder_full", "送內容之前先問就知道"
    full = put(entrance, key, "b.bin", b"b" * 5000)
    assert full.status_code == 507 and full.json["error"] == "folder_full" and full.headers["Connection"] == "close"
    private = create_program_app(service).test_client()
    assert put(private, key, "b.bin", b"b" * 5000).status_code == 507, "私人入口也一樣"
    assert put(entrance, key, "big.bin", big).json["state"] == "unchanged", "內容一樣的不會多用空間"

    assert entrance.delete("/api/v1/entries/big.bin", headers=auth(key)).status_code == 200
    assert put(entrance, key, "b.bin", b"b" * 5000).status_code == 507, "刪掉的還在垃圾桶，照樣算"
    assert put(entrance, other, "b.bin", b"b" * 5000).status_code == 201
    [item] = service.storage.trash_list()
    service.storage.trash_remove(item["id"], actor="admin")
    assert put(entrance, key, "b.bin", b"b" * 5000).status_code == 201, "清掉垃圾桶就空出來"


def test_each_key_has_a_request_limit_on_the_public_entrance(service, key):
    _, other = service.apps.create("other")
    service.settings.public_enabled = True
    for name in ("diary", "other"):
        service.apps.set_public(name, True, quota_bytes=QUOTA)
    entrance = create_program_app(service, public=True, key_per_minute=3).test_client()
    codes = [entrance.get("/api/v1/hello", headers=auth(key)).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    assert entrance.get("/api/v1/hello", headers=auth(other)).status_code == 200, "每一把金鑰各算各的"
    private = create_program_app(service, key_per_minute=3).test_client()
    assert [private.get("/api/v1/hello", headers=auth(key)).status_code for _ in range(5)] == [200] * 5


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
    conn.execute("ALTER TABLE apps DROP COLUMN quota_bytes")
    conn.execute("ALTER TABLE trash DROP COLUMN cost")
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


def test_programs_share_the_public_threads_with_the_web(entrance, key, service, monkeypatch):
    """公開入口的執行緒是網頁與程式共用的：滿的時候程式也拿到 busy，留在佇列稍後再試；私人入口不受影響。"""
    service.apps.set_public("diary", True, quota_bytes=QUOTA)
    monkeypatch.setattr(rules, "OTHERS_CONCURRENT", 0)
    busy = entrance.get("/api/v1/entries", headers=auth(key))
    assert busy.status_code == 503 and busy.json["error"] == "busy" and busy.headers["Retry-After"]
    assert entrance.get("/api/v1/hello", headers=auth(key)).status_code == 200, "問狀態不占名額"
    private = create_program_app(service).test_client()
    assert private.get("/api/v1/entries", headers=auth(key)).status_code == 200


def test_programs_already_allowed_keep_working_after_the_upgrade(tmp_path):
    """版本 9 的資料庫裡已經允許從網際網路連、沒有上限的程式：升級後照常能用，之後再由擁有者設上限。"""
    path = str(tmp_path / "old.db")
    db = Database(path)
    apps = Apps(db)
    _, key = apps.create("diary")
    apps.set_public("diary", True, quota_bytes=QUOTA)
    db.connection().execute(
        "INSERT INTO trash(id, original_path, kind, size, deleted_at, deleted_by, reason) VALUES('t', 'a', 'file', 9000, 'x', 'x', 'delete')"
    )
    db.close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE apps DROP COLUMN quota_bytes")
    conn.execute("ALTER TABLE trash DROP COLUMN cost")
    conn.execute("UPDATE meta SET value = '9' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    db = Database(path)
    app = Apps(db).authenticate(key)
    assert app.public and app.quota_bytes is None
    [row] = db.connection().execute("SELECT * FROM trash").fetchall()
    assert row["cost"] is None and trash_cost(row) == 9000, "舊的垃圾桶紀錄照大小算"
    db.close()
