"""同一個項目、同一個權限的分享是一筆（一組、一條網址）；人員的名字。

每個人仍是一列：收回、停用個別生效；同一個人對同一個項目只會在一個權限裡。
"""

from __future__ import annotations

import json
import re
import sqlite3

import pytest

from arthur_drive_host.db import SCHEMA_VERSION

from arthur_drive_host.api_web import create_web_app
from arthur_drive_host.db import Database
from test_api_admin import make_caller

ORIGIN = "https://someone.github.io"
OWNER = "me@example.com"
A, B, C = "amy@gmail.com", "bob@gmail.com", "cat@gmail.com"


@pytest.fixture
def configured(service, data_dir):
    settings = service.settings
    settings.owner_email = OWNER
    settings.google_client_id = "123-abc.apps.googleusercontent.com"
    settings.web_url = ORIGIN + "/"
    settings.public_enabled = True
    (data_dir / "劇本" / "群組事件紀錄").mkdir(parents=True)
    (data_dir / "劇本" / "群組事件紀錄" / "a.txt").write_bytes(b"x")
    return service


@pytest.fixture
def admin(configured):
    return make_caller(configured)


@pytest.fixture
def web(configured):
    return create_web_app(configured).test_client()


def add(admin, email, role="editor", path="劇本/群組事件紀錄"):
    reply = admin("POST", "/admin/v1/shares", json={"path": path, "email": email, "role": role})
    assert reply.status_code == 201, reply.json
    return reply.json["share"]


def login(web, email):
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{email}"})
    assert reply.status_code == 200, reply.json
    return {"Authorization": f"Bearer {reply.json['token']}"}


def groups(admin):
    return admin("GET", "/admin/v1/shares").json["groups"]


def test_same_item_and_role_is_one_share_with_one_url(admin):
    first, second, third = add(admin, A), add(admin, B), add(admin, C, role="viewer")
    assert first["group_id"] == second["group_id"] != third["group_id"], "檢視與編輯分開成兩筆"
    assert re.fullmatch(rf"{re.escape(ORIGIN)}/#item=[A-Za-z0-9_-]{{22}}", first["url"])
    assert first["url"] == second["url"] == third["url"], "網址代表項目：同一個項目，檢視與編輯都是同一條網址"
    listed = groups(admin)
    assert len(listed) == 2
    editors = next(g for g in listed if g["role"] == "editor")
    assert [m["email"] for m in editors["members"]] == [A, B] and editors["members_text"] == "amy@gmail.com、bob@gmail.com"


def test_members_share_the_space_and_each_can_be_revoked(admin, web, configured):
    first, second = add(admin, A), add(admin, B)
    space = f"s{first['group_id']}"
    for email in (A, B):
        headers = login(web, email)
        assert [s["id"] for s in web.get("/web/v1/me", headers=headers).json["spaces"]] == [space]
        assert web.get(f"/web/v1/spaces/{space}/entries", headers=headers).status_code == 200
    bob = login(web, B)
    assert admin("DELETE", f"/admin/v1/shares/{second['id']}").status_code == 200
    assert web.get(f"/web/v1/spaces/{space}/entries", headers=bob).status_code == 403, "收回一個人只影響他"
    amy = login(web, A)
    assert web.get(f"/web/v1/spaces/{space}/entries", headers=amy).status_code == 200
    configured.people.set_disabled(A, True)
    assert web.get(f"/web/v1/spaces/{space}/entries", headers=amy).status_code == 403
    assert web.get(f"/web/v1/spaces/s{first['group_id'] + 999}/entries", headers=bob).status_code == 403


def test_removing_the_last_member_removes_the_share(admin):
    only = add(admin, A)
    assert admin("DELETE", f"/admin/v1/shares/{only['id']}").status_code == 200
    assert groups(admin) == []
    again = add(admin, A)
    assert again["group_id"] != only["group_id"], "組的編號不重用：舊網址不會打開新的分享"


def quota_rows(configured):
    return configured.db.connection().execute("SELECT group_id FROM share_quotas").fetchall()


def test_a_share_with_no_members_left_drops_its_quota(admin, configured):
    """最後一個人被移除（或改到別的權限）時，那一組的空間上限也刪掉；之後新開的那一組不帶舊的上限。"""
    only = add(admin, A)
    assert admin("PUT", f"/admin/v1/share-groups/{only['group_id']}/quota", json={"quota_bytes": 20 * 1024 * 1024}).status_code == 200
    assert admin("DELETE", f"/admin/v1/shares/{only['id']}").status_code == 200
    assert quota_rows(configured) == [], "沒有成員的組不留上限"
    again = add(admin, A)
    assert configured.shares.quota(again["group_id"]) is None

    admin("PUT", f"/admin/v1/share-groups/{again['group_id']}/quota", json={"quota_bytes": 20 * 1024 * 1024})
    moved = admin("PATCH", f"/admin/v1/shares/{again['id']}", json={"role": "viewer"}).json["share"]
    assert moved["group_id"] != again["group_id"] and quota_rows(configured) == [], "改權限移走最後一個人也一樣"


def test_a_share_that_still_has_members_keeps_its_quota(admin, configured):
    first, second = add(admin, A), add(admin, B)
    admin("PUT", f"/admin/v1/share-groups/{first['group_id']}/quota", json={"quota_bytes": 20 * 1024 * 1024})
    admin("DELETE", f"/admin/v1/shares/{second['id']}")
    assert configured.shares.quota(first["group_id"]) == 20 * 1024 * 1024


def test_changing_a_role_moves_the_person_to_the_other_share(admin):
    add(admin, A)
    viewer = add(admin, B, role="viewer")
    moved = admin("PATCH", f"/admin/v1/shares/{viewer['id']}", json={"role": "editor"}).json["share"]
    [editors] = groups(admin)
    assert moved["group_id"] == editors["id"] and {m["email"] for m in editors["members"]} == {A, B}
    again = add(admin, B, role="viewer")
    assert again["id"] == viewer["id"], "同一個人對同一個項目只有一列（一種權限）"
    assert {g["role"] for g in groups(admin)} == {"editor", "viewer"}


def test_owner_location_uses_the_group_number(admin, web):
    first = add(admin, A)
    add(admin, B)
    reply = web.get(f"/web/v1/shares/{first['group_id']}/location", headers=login(web, OWNER))
    assert reply.status_code == 200 and reply.json["path"] == "劇本/群組事件紀錄"


def test_names_prefer_the_owners_then_googles_then_email(admin, web, configured):
    add(admin, A)
    add(admin, B)
    login(web, B)  # Google 給的名字是 "bob"
    names = {g["email"]: g["person_name"] for g in admin("GET", "/admin/v1/shares").json["shares"]}
    assert names == {A: A, B: "bob"}
    assert admin("PATCH", f"/admin/v1/people/{A}", json={"display_name": "  小艾 "}).json["label"] == "小艾"
    assert admin("PATCH", f"/admin/v1/people/{B}", json={"display_name": "鮑伯"}).json["label"] == "鮑伯"
    [group] = groups(admin)
    assert group["members_text"] == "小艾、鮑伯"
    people = {p["email"]: p for p in admin("GET", "/admin/v1/people").json["people"]}
    assert people[A]["label"] == "小艾" and people[B]["name"] == "bob" and people[B]["display_name"] == "鮑伯"
    assert admin("PATCH", f"/admin/v1/people/{B}", json={"display_name": ""}).json["label"] == "bob", "清空＝回到 Google 的名字"
    files = admin("GET", "/admin/v1/files", query={"path": "劇本"}).json["entries"]
    assert files[0]["share_names"] == ["bob", "小艾"]
    events = admin("GET", "/admin/v1/events").json["events"]
    login_event = next(e for e in events if e["action"] == "login")
    assert login_event["actor_name"] == "bob"


def test_upgrade_merges_rows_of_the_same_item_and_role(tmp_path):
    path = str(tmp_path / "v6.db")
    Database(path).close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE shares DROP COLUMN group_id")
    conn.execute("ALTER TABLE people DROP COLUMN display_name")
    rows = [
        ("p", "p", "1-1", A, "editor"), ("p", "p", "1-1", B, "editor"), ("p", "p", "1-1", C, "viewer"),
        ("q", "q", "1-2", A, "editor"),
    ]
    for p, key, item, email, role in rows:
        conn.execute(
            "INSERT INTO shares(path, path_key, kind, item_id, email, role, created_at) VALUES(?, ?, 'dir', ?, ?, ?, 'x')",
            (p, key, item, email, role),
        )
    conn.execute("UPDATE meta SET value = '6' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    db = Database(path)
    try:
        got = {(r["path_key"], r["email"]): r["group_id"] for r in db.connection().execute("SELECT * FROM shares")}
        assert got[("p", A)] == got[("p", B)]
        assert len({got[("p", A)], got[("p", C)], got[("q", A)]}) == 3
        columns = {c["name"] for c in db.connection().execute("PRAGMA table_info(people)")}
        assert "display_name" in columns
        counter = db.connection().execute("SELECT value FROM counters WHERE name = 'share_group_id'").fetchone()[0]
        assert counter == 3, "之後新開的組從下一個編號起算"
        assert SCHEMA_VERSION == int(db.connection().execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0])
    finally:
        db.close()


# ---------------------------------------------------------------- 一次加好幾個人


def batch(admin, emails, role="editor", dry_run=False, path="劇本/群組事件紀錄"):
    reply = admin("POST", "/admin/v1/shares/batch", json={"path": path, "emails": emails, "role": role, "dry_run": dry_run})
    assert reply.status_code == 200, reply.json
    return reply.json


def test_batch_format_duplicates_and_existing_members(admin, configured):
    add(admin, A)  # 已經在編輯那一筆
    add(admin, C, role="viewer")  # 在同一個項目的檢視那一筆
    text = " b1@gmail.com,\n B2@Gmail.com , not-an-email, b1@gmail.com, amy@gmail.com, cat@gmail.com, , has space@x.com"
    preview = batch(admin, text, dry_run=True)
    assert preview["added"] == ["b1@gmail.com", "b2@gmail.com"]
    assert preview["invalid"] == ["not-an-email", "has space@x.com"]
    assert preview["duplicates"] == ["b1@gmail.com"]
    assert preview["already"] == [A]
    assert preview["moved"] == [{"email": C, "from_role": "viewer", "to_role": "editor"}]
    assert len(groups(admin)) == 2 and preview["url"], "預覽不寫入；網址是既有那一筆的"

    done = batch(admin, text)
    assert done["added"] == preview["added"] and done["moved"] == preview["moved"]
    [editors] = groups(admin)
    assert {m["email"] for m in editors["members"]} == {A, C, "b1@gmail.com", "b2@gmail.com"}
    assert done["url"] == preview["url"] == editors["url"]
    actions = [(e["action"], e["detail"]["email"]) for e in configured.events.query(limit=20) if e["action"].startswith("share_")]
    assert ("share_add", "b1@gmail.com") in actions and ("share_add", "b2@gmail.com") in actions
    assert ("share_role", C) in actions, "活動紀錄每個人一筆"


def test_a_failing_batch_writes_nothing(admin, configured, monkeypatch):
    original = configured.events.record
    calls = []

    def flaky(actor, action, path=None, **detail):
        calls.append(action)
        if len(calls) == 2:
            raise RuntimeError("寫到一半壞掉")
        return original(actor, action, path, **detail)

    monkeypatch.setattr(configured.shares.events, "record", flaky)
    with pytest.raises(RuntimeError):
        configured.shares.create_many(("劇本", "群組事件紀錄"), "x1@gmail.com, x2@gmail.com, x3@gmail.com", "viewer", actor="admin")
    monkeypatch.setattr(configured.shares.events, "record", original)
    assert configured.shares.list() == [], "整批失敗時一個人都沒加"


def test_batch_url_is_the_share_people_were_added_to(admin, configured, data_dir):
    """同一個位置還留著舊項目（檔案總管刪掉再建同名的）那一組停用的分享：回傳的是真的加進去的那一組。"""
    (data_dir / "X").mkdir()
    old = add(admin, A, path="X")
    (data_dir / "X").rmdir()
    (data_dir / "X").mkdir()
    configured.shares.list()  # 比對項目：舊的那一組停用
    preview = batch(admin, B, path="X", dry_run=True)
    assert preview["group_id"] is None and preview["url"] is None, "預覽時沒有使用中的那一組，不給舊組的網址"
    done = batch(admin, B, path="X")
    bob = next(s for s in configured.shares.list() if s.email == B)
    assert bob.group_id != old["group_id"]
    assert done["group_id"] == bob.group_id and done["url"].startswith(f"{ORIGIN}/#item=")
    again = batch(admin, B, path="X")
    assert again["added"] == [] and again["group_id"] == bob.group_id, "沒加任何人時照使用中的那一組"


def test_batch_with_nothing_to_add_writes_nothing(admin):
    add(admin, A)
    result = batch(admin, "amy@gmail.com, nope")
    assert result["added"] == [] and result["moved"] == [] and result["invalid"] == ["nope"]
    assert len(groups(admin)[0]["members"]) == 1
