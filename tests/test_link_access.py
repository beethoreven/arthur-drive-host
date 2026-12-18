"""公開／不公開／隱私三層的授權。

- 公開：有連結就能看，不用登入，一定只能檢視、下載。
- 不公開：要有連結、而且用任何 Google 帳號登入；沒有連結的人登入了也看不到。可以設編輯（一定要有資料夾上限）。
- 隱私：只有被分享的人（現在的分享）。被分享的人經由連結進來時，取兩者較高的權限。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from arthur_drive_host.api_web import create_web_app
from arthur_drive_host.core import rules
from arthur_drive_host.db import Database
from test_api_admin import make_caller

ORIGIN = "https://someone.github.io"
OWNER = "me@example.com"
STRANGER = "stranger@gmail.com"
FRIEND = "friend@gmail.com"
MB = 1024**2


@pytest.fixture
def configured(service, data_dir):
    settings = service.settings
    settings.owner_email = OWNER
    settings.google_client_id = "123-abc.apps.googleusercontent.com"
    settings.web_url = ORIGIN + "/"
    settings.public_enabled = True
    (data_dir / "專案").mkdir()
    (data_dir / "專案" / "a.txt").write_bytes(b"hello")
    return service


@pytest.fixture
def web(configured):
    return create_web_app(configured).test_client()


def login(web, email, link=None):
    headers = {"X-Arthur-Link": link.code} if link is not None else {}
    return web.post("/web/v1/auth/login", json={"credential": f"good:{email}"}, headers=headers)


def bearer(reply):
    assert reply.status_code == 200, reply.json
    return {"Authorization": f"Bearer {reply.json['token']}"}


def signed_in_link(service, role=rules.VIEWER, quota=None):
    return service.links.create(
        ("專案",), expires_at=None, actor="test", role=role, quota_bytes=quota, access=rules.LINK_SIGNED_IN
    )


def put(web, path, headers, data=b"x"):
    return web.put(f"/web/v1/spaces/link/content/{path}", data=data, headers=headers)


# ---------------------------------------------------------------- 授權矩陣


def test_public_link_needs_no_login_and_can_never_write(web, configured):
    link = configured.links.create(("專案",), expires_at=None, actor="test")
    headers = {"X-Arthur-Link": link.code}
    info = web.get("/web/v1/link", headers=headers).json
    assert info["access"] == "public" and info["role"] == "viewer" and info["email"] is None
    assert web.get("/web/v1/spaces/link/entries", headers=headers).status_code == 200
    assert put(web, "b.txt", headers).status_code == 403
    with pytest.raises(Exception, match="公開的連結"):
        configured.links.create(("專案",), expires_at=None, actor="test", role=rules.EDITOR, quota_bytes=20 * MB)


def test_signed_in_link_without_login_is_401_and_says_why(web, configured):
    link = signed_in_link(configured)
    reply = web.get("/web/v1/link", headers={"X-Arthur-Link": link.code})
    assert reply.status_code == 401 and reply.json["error"] == "login_required"
    assert "登入" in reply.json["message"]
    assert web.get("/web/v1/spaces/link/entries", headers={"X-Arthur-Link": link.code}).status_code == 401


def test_any_google_account_can_log_in_through_a_signed_in_link(web, configured):
    link = signed_in_link(configured)
    assert login(web, STRANGER).status_code == 403, "沒有連結的人登入了也看不到（沒被分享任何東西）"
    headers = bearer(login(web, STRANGER, link))
    headers["X-Arthur-Link"] = link.code
    info = web.get("/web/v1/link", headers=headers).json
    assert info["access"] == "signed_in" and info["email"] == STRANGER and info["role"] == "viewer"
    assert web.get("/web/v1/spaces/link/entries", headers=headers).json["entries"][0]["name"] == "a.txt"
    assert put(web, "b.txt", headers).status_code == 403, "檢視的不公開連結不能寫"

    plain = {"Authorization": headers["Authorization"]}
    assert web.get("/web/v1/me", headers=plain).status_code == 403, "登入憑證本身看不到連結以外的東西"
    assert web.get("/web/v1/spaces/drive/entries", headers=plain).status_code == 403


def test_logging_in_through_a_public_link_does_not_count(web, configured):
    link = configured.links.create(("專案",), expires_at=None, actor="test")
    assert login(web, STRANGER, link).status_code == 403, "公開的連結不用登入，也不能拿來讓沒被分享的帳號登入"


def test_signed_in_editor_link_writes_within_its_folder_quota(web, configured, data_dir):
    link = signed_in_link(configured, role=rules.EDITOR, quota=rules.LINK_QUOTA_MIN_BYTES)
    headers = {**bearer(login(web, STRANGER, link)), "X-Arthur-Link": link.code}
    assert put(web, "b.txt", headers).status_code == 201
    assert (data_dir / "專案" / "b.txt").exists()
    full = put(web, "big.bin", headers, b"x" * rules.LINK_QUOTA_MIN_BYTES)
    assert full.status_code == 507 and full.json["error"] == "folder_full"
    [event] = configured.events.query(action="upload")
    assert event["actor"] == f"link:{link.id}:{STRANGER}", "記下是誰經由這條連結上傳的"


def test_a_friend_coming_through_a_link_gets_the_higher_role(web, configured):
    """被分享的人（編輯）經由檢視的不公開連結進來：取較高的編輯，而且不受連結的資料夾上限限制（那是給連結的）。"""
    configured.shares.create(("專案",), FRIEND, rules.EDITOR, actor="test")
    link = signed_in_link(configured)
    headers = {**bearer(login(web, FRIEND, link)), "X-Arthur-Link": link.code}
    assert web.get("/web/v1/link", headers=headers).json["role"] == "editor"
    assert put(web, "from-friend.txt", headers).status_code == 201


def test_private_without_a_share_is_403(web, configured):
    headers = bearer(login(web, OWNER))
    configured.shares.create(("專案",), FRIEND, rules.VIEWER, actor="test")
    friend = bearer(login(web, FRIEND))
    me = web.get("/web/v1/me", headers=friend).json
    [space] = me["spaces"]
    assert web.get(f"/web/v1/spaces/{space['id']}/entries", headers=friend).status_code == 200
    assert web.get("/web/v1/spaces/drive/entries", headers=friend).status_code == 403
    assert web.get("/web/v1/spaces/drive/entries", headers=headers).status_code == 200


def test_disabled_account_cannot_use_a_signed_in_link(web, configured):
    link = signed_in_link(configured)
    headers = {**bearer(login(web, STRANGER, link)), "X-Arthur-Link": link.code}
    configured.people.set_disabled(STRANGER, True)
    assert web.get("/web/v1/link", headers=headers).status_code == 403
    assert login(web, STRANGER, link).status_code == 403


def test_tickets_for_a_signed_in_link_die_with_the_login(web, configured):
    link = signed_in_link(configured)
    headers = {**bearer(login(web, STRANGER, link)), "X-Arthur-Link": link.code}
    url = web.post("/web/v1/spaces/link/tickets", json={"path": "a.txt"}, headers=headers).json["url"]
    second = web.post("/web/v1/spaces/link/tickets", json={"path": "a.txt"}, headers=headers).json["url"]
    assert web.get(url).data == b"hello"
    web.post("/web/v1/auth/logout", headers=headers)
    assert web.get(second).status_code == 404, "登出之後，還沒用的票跟著失效"


def test_every_open_is_recorded_with_who_and_first_login_separately(web, configured):
    link = signed_in_link(configured)
    headers = {**bearer(login(web, STRANGER, link)), "X-Arthur-Link": link.code}
    web.get("/web/v1/link", headers=headers)
    web.get("/web/v1/link", headers=headers)
    opens = configured.events.query(action="link_open", actor=f"link:{link.id}")
    assert len(opens) == 1 and opens[0]["detail"]["email"] == STRANGER, "同一個人短時間內打開幾次併成一筆"
    assert opens[0]["detail"]["count"] == 2
    [first] = configured.events.query(action="first_login")
    assert first["actor"] == f"web:{STRANGER}" and first["detail"]["link"] == link.id
    bearer(login(web, STRANGER, link))
    assert len(configured.events.query(action="first_login")) == 1, "第一次登入只記一次"

    admin = make_caller(configured)
    visitors = admin("GET", f"/admin/v1/links/{link.id}/visitors").json["visitors"]
    assert visitors == [
        {"email": STRANGER, "name": "stranger", "first_at": opens[0]["at"], "last_at": opens[0]["detail"]["last_at"], "count": 2}
    ]


def test_admin_file_list_tells_public_from_signed_in(configured):
    admin = make_caller(configured)
    configured.links.create(("專案",), expires_at=None, actor="test")
    signed_in_link(configured)
    listing = admin("GET", "/admin/v1/files").json
    [entry] = [item for item in listing["entries"] if item["name"] == "專案"]
    assert (entry["links"], entry["public_links"], entry["signed_in_links"]) == (2, 1, 1)
    assert entry["type_name"] == "資料夾"


# ---------------------------------------------------------------- 升級到版本 6


def test_upgrade_downgrades_editable_public_links_and_stops_trash_purging(tmp_path):
    path = str(tmp_path / "v5.db")
    Database(path).close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE links DROP COLUMN access")
    conn.execute("ALTER TABLE links DROP COLUMN downgraded_at")
    conn.execute(
        "INSERT INTO links(code, path, path_key, kind, item_id, created_at, role, quota_bytes) "
        "VALUES('h1', '收件匣', '收件匣', 'dir', '1-2', 'x', 'editor', 1048576000)"
    )
    conn.execute(
        "INSERT INTO links(code, path, path_key, kind, item_id, created_at, role) VALUES('h2', 'b', 'b', 'dir', '1-3', 'x', 'viewer')"
    )
    conn.execute("INSERT INTO settings(key, value) VALUES('trash_retention_days', '30')")
    conn.execute("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    db = Database(path)
    try:
        rows = {row["code"]: row for row in db.connection().execute("SELECT * FROM links")}
        assert (rows["h1"]["role"], rows["h1"]["quota_bytes"], rows["h1"]["access"]) == ("viewer", None, "public")
        assert rows["h1"]["downgraded_at"] is not None, "阿舍雲管理照這個標出「升級時降成檢視」"
        assert rows["h2"]["downgraded_at"] is None
        [event] = db.connection().execute("SELECT * FROM events WHERE action = 'link_downgraded'").fetchall()
        assert event["path"] == "收件匣" and json.loads(event["detail"])["quota_bytes"] == 1048576000
        retention = db.connection().execute("SELECT value FROM settings WHERE key = 'trash_retention_days'").fetchone()
        assert json.loads(retention["value"]) == 0, "舊預設的 30 天改成不自動清"
    finally:
        db.close()


def test_upgrade_keeps_a_retention_the_owner_chose(tmp_path):
    path = str(tmp_path / "v5.db")
    Database(path).close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE links DROP COLUMN access")
    conn.execute("ALTER TABLE links DROP COLUMN downgraded_at")
    conn.execute("INSERT INTO settings(key, value) VALUES('trash_retention_days', '7')")
    conn.execute("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    db = Database(path)
    try:
        row = db.connection().execute("SELECT value FROM settings WHERE key = 'trash_retention_days'").fetchone()
        assert json.loads(row["value"]) == 7
    finally:
        db.close()


def test_a_visitor_opening_a_public_link_over_and_over_adds_one_record(web, configured, clock):
    """公開連結的訪客一直打開、一直預覽：10 分鐘內各併成一筆、記次數，紀錄不會一直變多（tells_check 2026-12-18）。"""
    import datetime as dt

    link = configured.links.create(("專案",), expires_at=None, actor="test")
    headers = {"X-Arthur-Link": link.code}
    before = configured.db.connection().execute("SELECT COUNT(*) FROM events").fetchone()[0]
    for _ in range(200):
        assert web.get("/web/v1/link", headers=headers).status_code == 200
        assert web.get("/web/v1/spaces/link/content/a.txt", headers=headers).status_code == 200
    added = configured.db.connection().execute("SELECT COUNT(*) FROM events").fetchone()[0] - before
    assert added <= 3, f"寫了 {added} 筆"
    clock.now += dt.timedelta(seconds=11)
    web.get("/web/v1/link", headers=headers)
    [opened] = configured.events.query(action="link_open", actor=f"link:{link.id}")
    assert opened["detail"]["count"] == 201, "過了節流的間隔，次數寫回去"
    clock.now += dt.timedelta(minutes=11)
    web.get("/web/v1/link", headers=headers)
    assert len(configured.events.query(action="link_open", actor=f"link:{link.id}")) == 2, "隔太久就是新的一筆"


def test_changing_a_downgraded_links_permission_clears_the_downgrade_mark(configured):
    """升級時降成檢視的連結，擁有者改過權限（例如改成不公開、可以編輯）之後，連結頁不再提示（tells_check 2026-12-18）。"""
    link = configured.links.create(("專案",), expires_at=None, actor="test")
    configured.db.connection().execute("UPDATE links SET downgraded_at = '2026-12-01T00:00:00.000Z' WHERE id = ?", (link.id,))
    admin = make_caller(configured)
    assert admin("GET", "/admin/v1/links").json["links"][0]["downgraded"] is True
    changed = admin("PATCH", f"/admin/v1/links/{link.id}",
                    json={"access": rules.LINK_SIGNED_IN, "role": rules.EDITOR, "quota_bytes": rules.LINK_QUOTA_MIN_BYTES})
    assert changed.status_code == 200, changed.json
    assert admin("GET", "/admin/v1/links").json["links"][0]["downgraded"] is False
