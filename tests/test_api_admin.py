"""管理入口（/admin/v1）：用 Flask 的測試用戶端直接呼叫，不開埠。

阿舍雲管理與管理指令都走這個入口。這裡測它的關卡（權杖、Host、瀏覽器發的請求），
以及阿舍雲管理各頁用到的 API。
"""

from __future__ import annotations

import datetime as dt
import os

import pytest

from arthur_drive_host.core import rules

from arthur_drive_host import tailscale
from arthur_drive_host.api_admin import ADMIN_REJECTIONS_PER_MINUTE, create_admin_app
from arthur_drive_host.awake import ThreadPower
from arthur_drive_host.home import Home
from arthur_drive_host.service import Service
from arthur_drive_host.timeutil import from_iso

PORT = 50123
FRIEND = "friend@gmail.com"


def make_caller(service):
    service.admin_port = PORT
    client = create_admin_app(service).test_client()

    def call(method, path, *, json=None, data=None, headers=None, token=True, host=f"127.0.0.1:{PORT}", query=None):
        sent = {}
        if token:
            sent["Authorization"] = f"Bearer {service.admin_token if token is True else token}"
        sent.update(headers or {})
        return client.open(
            path, method=method, json=json, data=data, headers=sent, query_string=query, base_url=f"http://{host}"
        )

    return call


@pytest.fixture
def admin(service):
    return make_caller(service)


@pytest.fixture
def photos(data_dir):
    (data_dir / "相片").mkdir()
    (data_dir / "相片" / "a.jpg").write_bytes(b"x")
    return data_dir / "相片"


def rejected(service, reason):
    return [event for event in service.events.query(action="rejected") if event["detail"].get("reason") == reason]


def share(admin, path="相片", email=FRIEND, role="viewer"):
    return admin("POST", "/admin/v1/shares", json={"path": path, "email": email, "role": role})


# ---------------------------------------------------------------- 關卡


def test_every_request_needs_the_token(admin, service):
    assert admin("GET", "/admin/v1/ping", token=False).status_code == 401
    assert admin("GET", "/admin/v1/ping", token="x" * 64).status_code == 401
    reply = admin("GET", "/admin/v1/ping")
    assert reply.status_code == 200 and reply.json["state"] == "running"
    assert len(rejected(service, "admin_token")) == 2, "被拒絕的請求寫進活動紀錄"


def test_only_loopback_names_with_this_port(admin):
    """擋 DNS rebinding：惡意網頁把自己的網域指到 127.0.0.1 時，Host 是它的網域。"""
    assert admin("GET", "/admin/v1/ping", host=f"localhost:{PORT}").status_code == 200
    assert admin("GET", "/admin/v1/ping", host=f"evil.example:{PORT}").status_code == 403
    assert admin("GET", "/admin/v1/ping", host="127.0.0.1:9").status_code == 403


@pytest.mark.parametrize(
    "header", [{"Origin": "https://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}]
)
def test_requests_from_browser_pages_are_refused_even_with_the_token(admin, service, header):
    reply = admin("POST", "/admin/v1/shutdown", headers=header)
    assert reply.status_code == 403 and reply.json["error"] == "forbidden"
    assert not service.stop_requested.is_set()


def test_shutdown(admin, service):
    assert admin("POST", "/admin/v1/shutdown").status_code == 202
    assert service.stop_requested.is_set(), "serve 指令等的就是這個"


def test_rejections_written_to_the_log_are_capped(admin, service):
    for _ in range(ADMIN_REJECTIONS_PER_MINUTE * 3):
        admin("GET", "/admin/v1/ping", token=False)
    assert len(rejected(service, "admin_token")) <= ADMIN_REJECTIONS_PER_MINUTE + 1, "不能靠亂送請求讓這台一直寫磁碟"


def test_unknown_routes_and_bad_values(admin):
    assert admin("GET", "/admin/v1/nothing").json["error"] == "no_route"
    reply = admin("PUT", "/admin/v1/schedule", json={"windows": ["25:00-26:00"]})
    assert reply.status_code == 400 and reply.json["error"] == "bad_request", "填的值不對回 400，不是 500"


def test_pages_that_need_the_cloud_folder_say_so(tmp_path, verifier):
    home = Home(tmp_path / "waiting")
    home.ensure()
    waiting = Service(home, power=ThreadPower(), google_verifier=verifier)
    try:
        call = make_caller(waiting)
        assert call("GET", "/admin/v1/overview").json["state"] == "setup_required"
        for path in ("/admin/v1/files", "/admin/v1/people", "/admin/v1/shares", "/admin/v1/trash"):
            reply = call("GET", path)
            assert reply.status_code == 409 and reply.json["error"] == "setup_required", path
    finally:
        waiting.stop()


# ---------------------------------------------------------------- 設定


def test_settings_report_values_and_ranges(admin):
    reply = admin("GET", "/admin/v1/settings").json
    assert reply["values"]["quota_gb"] == 500 and reply["values"]["public_enabled"] is False
    assert reply["limits"]["quota_gb"] == {"min": 100, "max": 1000, "default": 500, "label": "空間上限（GB）"}
    assert set(reply["restart_settings"]) == {"data_root", "private_port", "public_port"}


def test_settings_patch_changes_nothing_when_one_value_is_bad(admin, service):
    reply = admin("PATCH", "/admin/v1/settings", json={"quota_gb": 200, "web_url": "http://example.com/"})
    assert reply.status_code == 400 and "https" in reply.json["message"]
    assert service.settings.quota_gb == 500, "有一項不對就一項都不改"
    for bad in ({"nothing": 1}, {"public_enabled": "yes"}, {"web_origins": "http://localhost:8000"}, {"quota_gb": 99}):
        assert admin("PATCH", "/admin/v1/settings", json=bad).status_code == 400, bad


def test_settings_patch(admin, service):
    reply = admin(
        "PATCH",
        "/admin/v1/settings",
        json={
            "quota_gb": 200,
            "owner_email": " Me@Example.com ",
            "google_client_id": "123-abc.apps.googleusercontent.com",
            "web_url": "https://someone.github.io/arthur-drive-web",
            "web_origins": ["http://localhost:8000", "http://localhost:8000/"],
            "public_enabled": True,
        },
    )
    assert reply.status_code == 200, reply.json
    assert reply.json["restart_required"] == [] and len(reply.json["changed"]) == 6
    settings = service.settings
    assert settings.quota_gb == 200 and settings.owner_email == "me@example.com" and settings.public_enabled
    assert settings.web_url == "https://someone.github.io/arthur-drive-web/"
    assert settings.allowed_origins == ["https://someone.github.io", "http://localhost:8000"]
    assert admin("PATCH", "/admin/v1/settings", json={"owner_email": None}).status_code == 200
    assert settings.owner_email is None, "給 null 就清掉"
    [event] = service.events.query(action="settings", limit=1)
    assert event["actor"] == "admin"


def test_port_changes_need_a_restart(admin):
    reply = admin("PATCH", "/admin/v1/settings", json={"private_port": 50001})
    assert reply.json["restart_required"] == ["private_port"]
    reply = admin("PATCH", "/admin/v1/settings", json={"private_port": 50001})
    assert reply.json["restart_required"] == [], "值沒變就不用重新啟動"
    assert admin("PATCH", "/admin/v1/settings", json={"public_port": 80}).status_code == 400


def test_both_entrances_cannot_share_a_port(admin, service):
    """同一個埠號的話，重新啟動後第二個入口一定綁不上：存的時候就擋下。"""
    reply = admin("PATCH", "/admin/v1/settings", json={"public_port": service.settings.private_port})
    assert reply.status_code == 400 and "同一個埠號" in reply.json["message"]
    assert admin("PATCH", "/admin/v1/settings", json={"private_port": 50002, "public_port": 50002}).status_code == 400
    assert service.settings.private_port != 50002, "有一項不對就一項都不改"
    assert admin("PATCH", "/admin/v1/settings", json={"private_port": 50002, "public_port": 50003}).status_code == 200


def test_moving_the_cloud_folder_explains_what_happens(admin, service, tmp_path):
    assert admin("PUT", "/admin/v1/content/a.txt", data=b"hello").status_code == 201
    hashes = "SELECT COUNT(*) FROM hashes"
    assert service.db.connection().execute(hashes).fetchone()[0] == 1
    assert admin("PATCH", "/admin/v1/settings", json={"data_root": str(tmp_path / "missing")}).status_code == 400
    other = tmp_path / "other"
    other.mkdir()
    reply = admin("PATCH", "/admin/v1/settings", json={"data_root": str(other)}).json
    assert reply["restart_required"] == ["data_root"]
    assert "不會搬動" in reply["notes"][0] and "垃圾桶" in reply["notes"][0]
    assert os.path.samefile(service.settings.data_root, other)
    assert service.db.connection().execute(hashes).fetchone()[0] == 0, "檢查碼的快取以位置為準，不能沿用"


# ---------------------------------------------------------------- 檔案


def test_files_page_lists_entries_with_share_and_link_counts(admin, data_dir, photos):
    (data_dir / "note.txt").write_bytes(b"hi")
    assert share(admin).status_code == 201
    assert admin("POST", "/admin/v1/links", json={"path": "相片"}).status_code == 201
    top = admin("GET", "/admin/v1/files").json
    assert top["type"] == "dir" and top["path"] == "" and os.path.samefile(top["local_path"], data_dir)
    entries = {entry["name"]: entry for entry in top["entries"]}
    assert set(entries) == {"相片", "note.txt"}, "阿舍雲自己的 .arthur-drive 不列出來"
    assert entries["相片"]["shares"] == 1 and entries["相片"]["links"] == 1
    assert entries["note.txt"]["shares"] == 0 and entries["note.txt"]["size"] == 2
    inside = admin("GET", "/admin/v1/files", query={"path": "相片"}).json
    assert inside["shares"] == 1 and [entry["name"] for entry in inside["entries"]] == ["a.jpg"]
    one = admin("GET", "/admin/v1/files", query={"path": "note.txt"}).json
    assert one["type"] == "file" and one["entries"] is None and one["size"] == 2
    assert admin("GET", "/admin/v1/files", query={"path": "沒有"}).status_code == 404
    assert admin("GET", "/admin/v1/files", query={"path": "../外面"}).status_code == 400


def test_file_actions_keep_shares_and_trash_in_step(admin, service, data_dir, photos):
    share(admin)
    assert admin("POST", "/admin/v1/files/mkdir", json={"path": "整理/2026"}).json["created"] is True
    assert admin("POST", "/admin/v1/files/rename", json={"path": "相片", "name": "照片"}).status_code == 200
    assert admin("POST", "/admin/v1/files/move", json={"path": "照片", "to": "整理"}).status_code == 200
    assert (data_dir / "整理" / "照片" / "a.jpg").is_file()
    [moved] = service.shares.list()
    assert moved.path == "整理/照片" and moved.active, "分享跟著改名與搬動"

    deleted = admin("POST", "/admin/v1/files/delete", json={"path": "整理/照片"}).json
    assert not (data_dir / "整理" / "照片").exists()
    assert not service.shares.list()[0].active, "經過阿舍雲刪掉的項目，分享跟著停用"
    trash = admin("GET", "/admin/v1/trash").json
    assert [item["id"] for item in trash["items"]] == [deleted["trash_id"]] and trash["retention_days"] == 0, "預設不自動清"
    assert admin("POST", f"/admin/v1/trash/{deleted['trash_id']}/restore").status_code == 409, "會恢復分享：先問"
    restore = admin("POST", f"/admin/v1/trash/{deleted['trash_id']}/restore", json={"restore_access": True})
    assert restore.status_code == 200
    assert (data_dir / "整理" / "照片" / "a.jpg").is_file()
    assert service.shares.list()[0].active, "從垃圾桶救回，選了一起恢復，分享跟著恢復"

    assert admin("POST", "/admin/v1/files/delete", json={"path": ""}).status_code == 400, "不能刪根目錄"
    assert admin("POST", "/admin/v1/files/nothing", json={}).status_code == 404


def test_drag_and_drop_upload(admin, data_dir):
    reply = admin("PUT", "/admin/v1/content/新資料夾/a.txt", data=b"hello")
    assert reply.status_code == 201 and reply.json["state"] == "created" and reply.json["size"] == 5
    assert (data_dir / "新資料夾" / "a.txt").read_bytes() == b"hello"
    reply = admin("PUT", "/admin/v1/content/新資料夾/a.txt", data=b"again")
    assert reply.status_code == 409 and reply.json["error"] == "exists", "沒說要覆蓋就不蓋掉"
    reply = admin("PUT", "/admin/v1/content/新資料夾/a.txt", data=b"again", headers={"X-Arthur-Overwrite": "1"})
    assert reply.status_code == 200 and (data_dir / "新資料夾" / "a.txt").read_bytes() == b"again"
    assert len(admin("GET", "/admin/v1/trash").json["items"]) == 1, "被蓋掉的舊檔進垃圾桶"
    bad = admin("PUT", "/admin/v1/content/b.txt", data=b"x", headers={"X-Arthur-Sha256": "0" * 64})
    assert bad.status_code == 422 and not (data_dir / "b.txt").exists()


def test_trash_purge_and_empty(admin, data_dir):
    for name in ("a.txt", "b.txt"):
        (data_dir / name).write_bytes(b"x")
        admin("POST", "/admin/v1/files/delete", json={"path": name})
    first, second = (item["id"] for item in admin("GET", "/admin/v1/trash").json["items"])
    assert admin("DELETE", f"/admin/v1/trash/{first}").status_code == 200
    assert admin("DELETE", f"/admin/v1/trash/{first}").status_code == 404
    assert admin("POST", "/admin/v1/trash/empty").json == {"removed": 1}
    assert admin("GET", "/admin/v1/trash").json["items"] == []
    assert admin("POST", f"/admin/v1/trash/{second}/restore").status_code == 404


@pytest.mark.parametrize("keep", [True, False])
def test_restoring_a_shared_folder_asks_before_its_shares_come_back(admin, service, photos, keep):
    """刪掉分享的資料夾再救回：分享會跟著恢復，所以先問（用刪除來收回權限的話，救回時權限會悄悄回來）。"""
    service.shares.create(("相片",), FRIEND, "viewer", actor="test")
    admin("POST", "/admin/v1/files/delete", json={"path": "相片"})
    [item] = admin("GET", "/admin/v1/deleted").json["items"]
    asked = admin("POST", "/admin/v1/deleted/restore", json={"id": item["id"]})
    assert asked.status_code == 409 and asked.json["error"] == "access_will_return"
    assert asked.json["shares"] == 1 and asked.json["links"] == 0 and "1 筆分享" in asked.json["message"]
    assert not (photos / "a.jpg").exists(), "還沒救回"
    done = admin("POST", "/admin/v1/deleted/restore", json={"id": item["id"], "restore_access": keep})
    assert done.status_code == 200 and (photos / "a.jpg").exists()
    assert bool(service.shares.active_for(FRIEND)) is keep


@pytest.mark.parametrize("route", ["trash", "deleted"])
def test_declining_access_takes_effect_only_when_the_restore_succeeds(admin, service, data_dir, route):
    """選了「不要一起恢復」但救回失敗（原位置已經有同名的）：分享不能先被改成手動停用，下次救回照樣要問。"""
    (data_dir / "X").mkdir()
    (data_dir / "X" / "a.txt").write_bytes(b"a")
    share = service.shares.create(("X",), FRIEND, "viewer", actor="test")
    admin("POST", "/admin/v1/files/delete", json={"path": "X"})
    [item] = admin("GET", "/admin/v1/trash").json["items"]
    (data_dir / "X").mkdir()  # 同名的占住原位置

    def restore(**extra):
        if route == "trash":
            return admin("POST", f"/admin/v1/trash/{item['id']}/restore", json=extra)
        return admin("POST", "/admin/v1/deleted/restore", json={"id": f"trash:{item['id']}", **extra})

    failed = restore(restore_access=False)
    assert failed.status_code == 409 and failed.json["error"] == "exists"
    assert service.shares.get(share.id).disabled_reason == "deleted", "救回失敗時分享的狀態不動"
    assert not service.events.query(action="share_kept_closed")
    (data_dir / "X").rmdir()
    asked = restore()
    assert asked.status_code == 409 and asked.json["error"] == "access_will_return", "下次救回照樣先問"
    done = restore(restore_access=False)
    assert done.status_code == 200 and (data_dir / "X" / "a.txt").exists()
    assert service.shares.get(share.id).disabled_reason == "manual" and not service.shares.active_for(FRIEND)


def test_restoring_elsewhere_asks_about_what_comes_back_there(admin, service, data_dir):
    """救回到別的位置：跟著恢復的是那個位置底下的，原位置的分享不會回來，所以不問、原位置的分享維持停用。"""
    (data_dir / "X").mkdir()
    share = service.shares.create(("X",), FRIEND, "viewer", actor="test")
    admin("POST", "/admin/v1/files/delete", json={"path": "X"})
    [item] = admin("GET", "/admin/v1/trash").json["items"]
    done = admin("POST", f"/admin/v1/trash/{item['id']}/restore", json={"to": "Y"})
    assert done.status_code == 200 and (data_dir / "Y").is_dir()
    assert service.shares.get(share.id).disabled_reason == "deleted" and not service.shares.active_for(FRIEND)


def test_restoring_without_shares_does_not_ask(admin, data_dir):
    (data_dir / "a.txt").write_bytes(b"x")
    admin("POST", "/admin/v1/files/delete", json={"path": "a.txt"})
    [item] = admin("GET", "/admin/v1/trash").json["items"]
    assert admin("POST", f"/admin/v1/trash/{item['id']}/restore").status_code == 200


# ---------------------------------------------------------------- 分享、人員、公開連結


def test_share_group_quota_set_list_and_clear(admin, service, photos):
    created = share(admin, role="editor").json["share"]
    group = created["group_id"]
    [listed] = admin("GET", "/admin/v1/shares").json["groups"]
    assert listed["quota_bytes"] is None and listed["used_bytes"] is None, "預設不設上限"
    limit = rules.LINK_QUOTA_MIN_BYTES
    reply = admin("PUT", f"/admin/v1/share-groups/{group}/quota", json={"quota_bytes": limit})
    assert reply.status_code == 200 and reply.json["quota_bytes"] == limit
    [listed] = admin("GET", "/admin/v1/shares").json["groups"]
    assert listed["quota_bytes"] == limit and listed["used_bytes"] == rules.item_cost(1)
    assert admin("PUT", f"/admin/v1/share-groups/{group}/quota", json={"quota_bytes": 5}).status_code == 400, "太小"
    assert admin("PUT", f"/admin/v1/share-groups/{group}/quota", json={}).status_code == 400
    assert admin("PUT", "/admin/v1/share-groups/999/quota", json={"quota_bytes": None}).status_code == 404
    assert admin("PUT", f"/admin/v1/share-groups/{group}/quota", json={"quota_bytes": None}).json["quota_bytes"] is None


def test_shares(admin, service, photos):
    admin("PATCH", "/admin/v1/settings", json={"web_url": "https://someone.github.io/"})
    created = share(admin, email="Friend@Gmail.com").json["share"]
    assert created["email"] == FRIEND and created["url"].startswith("https://someone.github.io/#item="), "那個項目的網址"
    assert share(admin, path="").status_code == 400, "不能把整個雲端硬碟開給別人"
    assert share(admin, role="owner").status_code == 400
    assert share(admin, email="not-an-email").status_code == 400
    assert share(admin, path="沒有").status_code == 404
    changed = admin("PATCH", f"/admin/v1/shares/{created['id']}", json={"role": "editor"}).json["share"]
    assert changed["role"] == "editor"
    assert admin("DELETE", f"/admin/v1/shares/{created['id']}").status_code == 200
    assert service.shares.list() == []
    assert admin("DELETE", f"/admin/v1/shares/{created['id']}").status_code == 404


def test_share_on_a_replaced_folder_is_disabled_until_reapplied(admin, photos):
    created = share(admin).json["share"]
    (photos / "a.jpg").unlink()
    photos.rmdir()
    photos.mkdir()  # 刪掉再建同名的：是另一個資料夾
    [listed] = admin("GET", "/admin/v1/shares").json["shares"]
    assert listed["active"] is False and listed["disabled_reason_text"] == "換成了另一個項目"
    assert admin("POST", f"/admin/v1/shares/{created['id']}/reapply").json["share"]["active"] is True


def test_people(admin, service, photos):
    admin("PATCH", "/admin/v1/settings", json={"owner_email": "me@example.com"})
    share(admin, role="editor")
    service.sessions.create(FRIEND, "phone")
    people = admin("GET", "/admin/v1/people").json["people"]
    assert [person["email"] for person in people] == ["me@example.com", FRIEND], "擁有者排第一"
    assert people[0]["owner"] is True and people[0]["shares"] == []
    assert people[1]["shares"][0]["role"] == "editor" and len(people[1]["sessions"]) == 1

    assert admin("POST", f"/admin/v1/people/{FRIEND}/disable").status_code == 200
    assert service.people.disabled(FRIEND)
    assert service.sessions.list(FRIEND) == [], "停用時登出他所有的裝置"
    assert admin("POST", "/admin/v1/people/me@example.com/disable").status_code == 400, "不能停用擁有者"
    assert admin("POST", f"/admin/v1/people/{FRIEND}/enable").status_code == 200
    assert not service.people.disabled(FRIEND)

    session, _token = service.sessions.create(FRIEND, "laptop")
    service.sessions.create(FRIEND, "tablet")
    assert admin("DELETE", f"/admin/v1/sessions/{session.id}").status_code == 200
    assert admin("DELETE", f"/admin/v1/sessions/{session.id}").status_code == 404
    assert admin("DELETE", f"/admin/v1/people/{FRIEND}/sessions").json == {"removed": 1}


def test_links(admin, service, clock, photos):
    admin("PATCH", "/admin/v1/settings", json={"web_url": "https://someone.github.io/web/"})
    link = admin("POST", "/admin/v1/links", json={"path": "相片"}).json["link"]
    assert link["url"] == f"https://someone.github.io/web/#link={link['code']}"
    assert from_iso(link["expires_at"]) == clock() + dt.timedelta(days=30), "預設 30 天後到期"
    forever = admin("POST", "/admin/v1/links", json={"path": "相片", "expires_days": None}).json["link"]
    assert forever["expires_at"] is None
    for bad in (
        {"expires_days": 0},
        {"expires_days": True},
        {"expires_at": "2026-12-01T00:00:00Z"},  # 已經過了
        {"expires_at": "2027-01-01T00:00:00"},  # 沒有時區
    ):
        assert admin("POST", "/admin/v1/links", json={"path": "相片", **bad}).status_code == 400, bad
    assert admin("POST", "/admin/v1/links", json={"path": ""}).status_code == 400

    assert admin("POST", f"/admin/v1/links/{link['id']}/disable").json["link"]["active"] is False
    assert service.links.by_code(link["code"]) is None, "停用後連結就打不開"
    assert admin("POST", f"/admin/v1/links/{link['id']}/enable").json["link"]["active"] is True
    changed = admin("PATCH", f"/admin/v1/links/{link['id']}", json={"expires_days": 7}).json["link"]
    assert from_iso(changed["expires_at"]) == clock() + dt.timedelta(days=7)
    assert admin("PATCH", f"/admin/v1/links/{link['id']}", json={}).status_code == 400
    assert admin("DELETE", f"/admin/v1/links/{link['id']}").status_code == 200
    assert [item.id for item in service.links.list()] == [forever["id"]]


# ---------------------------------------------------------------- 總覽、紀錄、檢查


def test_overview(admin, service, photos):
    share(admin)
    admin("POST", "/admin/v1/links", json={"path": "相片"})
    admin("POST", "/admin/v1/apps", json={"name": "diary"})
    info = admin("GET", "/admin/v1/overview").json
    assert info["state"] == "running" and info["data_root"] == service.settings.data_root
    assert info["counts"] == {"apps": 1, "apps_enabled": 1, "shares": 1, "shares_disabled": 0, "links": 1, "people": 1}
    assert info["usage"]["quota_gb"] == 500 and info["usage"]["trash_count"] == 0
    assert info["public"] == {"enabled": False, "google_client_id": False, "owner_email": None, "web_url": None}
    assert info["recent_events"][0]["action"] == "app_add"


def test_events_filters(admin):
    admin("POST", "/admin/v1/apps", json={"name": "diary"})
    events = admin("GET", "/admin/v1/events", query={"action": "app_add"}).json["events"]
    assert [event["detail"]["app"] for event in events] == ["diary"] and events[0]["actor"] == "admin"
    assert admin("GET", "/admin/v1/events", query={"q": "diary"}).json["events"]
    assert admin("GET", "/admin/v1/events", query={"q": "nothing-like-this"}).json["events"] == []
    assert admin("GET", "/admin/v1/events", query={"limit": "abc"}).status_code == 400


def test_checks_page(admin, monkeypatch):
    def fake_checks(port, *, public_port=None, public_enabled=False):
        return [tailscale.Check("安裝", False, "找不到 tailscale 指令", "到官網安裝")]

    monkeypatch.setattr(tailscale, "run_checks", fake_checks)
    result = admin("GET", "/admin/v1/checks").json
    items = {item["name"]: item for item in result["items"]}
    assert items["雲端資料夾"]["ok"] is True
    assert items["Tailscale：安裝"]["ok"] is False and items["Tailscale：安裝"]["fix"] == "到官網安裝"
    assert items["網頁登入的設定"]["ok"] is False and "你的 Google 帳號" in items["網頁登入的設定"]["detail"]
    assert items["Windows 更新後自動登入"]["ok"] is None, "查不到這台的設定，只提醒"
    assert admin("GET", "/admin/v1/overview").json["last_checks"] == result, "總覽頁顯示最近一次的檢查結果"


def test_checking_a_new_programs_folder_before_creating_it(admin, data_dir):
    """新增程式前先看：資料夾裡已經有東西（例如刪掉的程式留下的）、或跟別的程式重疊時，阿舍雲管理會先問。"""
    fresh = admin("GET", "/admin/v1/apps/check?name=diary").json
    assert fresh == {"root": "apps/diary", "items": 0, "overlaps": []}

    assert admin("POST", "/admin/v1/apps", json={"name": "diary"}).status_code == 201
    (data_dir / "apps" / "diary").mkdir(parents=True, exist_ok=True)
    (data_dir / "apps" / "diary" / "old.txt").write_bytes(b"x")
    admin("DELETE", "/admin/v1/apps/diary")
    again = admin("GET", "/admin/v1/apps/check?name=diary").json
    assert again["items"] == 1 and again["overlaps"] == [], "刪掉的程式留下的檔案，新的程式會讀得到"

    assert admin("POST", "/admin/v1/apps", json={"name": "photos", "root": "Apps/Photos"}).status_code == 201
    inside = admin("GET", "/admin/v1/apps/check?name=x&root=apps/photos/sub").json
    assert inside["overlaps"] == [{"name": "photos", "root": "Apps/Photos"}], "不分大小寫"
    whole = admin("GET", "/admin/v1/apps/check?name=x&root=").json
    assert [item["name"] for item in whole["overlaps"]] == ["photos"], "根資料夾是整個雲端硬碟的話包住所有程式"
    assert admin("GET", "/admin/v1/apps/check?name=x&root=../x").status_code == 400
    assert admin("GET", "/admin/v1/apps/check?name=x&root=apps/other").json["overlaps"] == []


# ---------------------------------------------------------------- 救回時跟著恢復的分享（tells_check 2026-12-18）


def _upload(store, segments, data: bytes) -> None:
    with store.begin_upload(segments, len(data), None, "owner", overwrite=True) as job:
        job.write(data)
        job.commit()


def test_a_file_share_does_not_come_back_on_another_file(admin, service, data_dir):
    """用刪除收回單一檔案的分享，之後同一個位置放了另一份同名檔案、也刪掉：救回的是另一份內容，分享不恢復，也不用問。"""
    store = service.require_storage()
    (data_dir / "報告.txt").write_bytes(b"old")
    share = service.shares.create(("報告.txt",), "bob@example.com", "viewer", actor="test")
    store.delete(("報告.txt",), "owner")
    (data_dir / "報告.txt").write_bytes(b"another file")
    second = store.delete(("報告.txt",), "owner")["trash_id"]
    restored = admin("POST", f"/admin/v1/trash/{second}/restore", json={})
    assert restored.status_code == 200, "沒有會恢復的分享，不用問"
    assert not service.shares.get(share.id).active
    assert (data_dir / "報告.txt").read_bytes() == b"another file"


def test_a_file_share_comes_back_with_its_file_even_after_a_new_version(admin, service, data_dir):
    """經過阿舍雲上傳新版本（換了檔案編號）之後才刪掉：救回的就是那個檔案，分享照樣問、照樣恢復。"""
    store = service.require_storage()
    (data_dir / "報告.txt").write_bytes(b"v1")
    share = service.shares.create(("報告.txt",), "bob@example.com", "viewer", actor="test")
    _upload(store, ("報告.txt",), b"version 2")
    deleted = store.delete(("報告.txt",), "owner")["trash_id"]
    asked = admin("POST", f"/admin/v1/trash/{deleted}/restore", json={})
    assert asked.status_code == 409 and asked.json["shares"] == 1
    assert admin("POST", f"/admin/v1/trash/{deleted}/restore", json={"restore_access": True}).status_code == 200
    assert service.shares.get(share.id).active


def test_an_explorer_copy_does_not_ask_about_shares_it_cannot_bring_back(admin, service, data_dir, tmp_path):
    """在檔案總管刪掉、阿舍雲留的是一份複本（新的編號）：救回複本不會讓分享恢復，所以也不問「會一起恢復」。"""
    import shutil

    (data_dir / "家").mkdir()
    (data_dir / "家" / "a.txt").write_bytes(b"x")
    share = service.shares.create(("家",), "bob@example.com", "viewer", actor="test")
    service.require_storage().delete(("家",), "owner")
    first = admin("GET", "/admin/v1/trash").json["items"][0]["id"]
    admin("DELETE", f"/admin/v1/trash/{first}")
    recycle = tmp_path / "recycle"
    recycle.mkdir()
    (recycle / "家").mkdir()
    (recycle / "家" / "a.txt").write_bytes(b"x")
    copy = service.require_storage().keep_copy(
        ("家",), str(recycle / "家"), deleted_at=service.clock(), actor="explorer", reason="explorer"
    )
    restored = admin("POST", f"/admin/v1/trash/{copy}/restore", json={})
    assert restored.status_code == 200, "複本是新的編號，分享不會恢復，不用問"
    assert not service.shares.get(share.id).active


def test_file_list_says_which_files_should_not_be_opened_directly(admin, data_dir):
    """阿舍雲管理照這個欄位決定按「開啟」要不要直接打開，自己不另外寫一份清單。"""
    for name in ("相片.jpg", "工具.exe", "網頁.html"):
        (data_dir / name).write_bytes(b"x")
    (data_dir / "資料夾.exe").mkdir()
    entries = {entry["name"]: entry["risky"] for entry in admin("GET", "/admin/v1/files").json["entries"]}
    assert entries == {"相片.jpg": False, "工具.exe": True, "網頁.html": True, "資料夾.exe": False}
