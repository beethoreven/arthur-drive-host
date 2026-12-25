"""可以編輯的連結：只有不公開（拿到連結、再用任何 Google 帳號登入）的資料夾連結可以編輯，
拿到的人能上傳、覆蓋、刪除，受資料夾的上限限制。公開（不用登入）的連結一定只能檢視。

上限一定要有（任何 Google 帳號都能登入，不然能把整個阿舍雲灌滿）；刪掉、蓋掉的舊檔進垃圾桶後也算在上限裡，
一直上傳再刪除也繞不過去。
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from arthur_drive_host.api_web import create_web_app
from arthur_drive_host.core import rules
from arthur_drive_host.db import SCHEMA_VERSION, Database
from arthur_drive_host.storage import BadRequest
from test_api_admin import make_caller

ORIGIN = "https://someone.github.io"
MB = 1024**2
ITEM = rules.item_cost()
"""一個很小的檔案或一個資料夾在上限裡算多少。"""
EXISTING = 2 * ITEM
"""收件匣裡原本就有的（見 inbox：一個很小的檔案與一個空資料夾）。"""


@pytest.fixture
def configured(service):
    settings = service.settings
    settings.owner_email = "me@example.com"
    settings.google_client_id = "123-abc.apps.googleusercontent.com"
    settings.web_url = ORIGIN + "/"
    settings.public_enabled = True
    return service


@pytest.fixture
def web(configured):
    return create_web_app(configured).test_client()


@pytest.fixture
def inbox(data_dir):
    folder = data_dir / "收件匣"
    folder.mkdir()
    (folder / "old.txt").write_bytes(b"0123456789")
    (folder / "sub").mkdir()
    return folder


VISITOR = "visitor@gmail.com"


def link_headers(service, link, email=VISITOR):
    """經由不公開連結的請求：同時帶連結的隨機碼與登入憑證（登入的流程見 test_link_access.py）。"""
    _, token = service.sessions.create(email, "test")
    return {"X-Arthur-Link": link.code, "Authorization": f"Bearer {token}"}


def signed_in_editor(service, path=("收件匣",), quota=10 * MB):
    return service.links.create(
        path, expires_at=None, actor="test", role=rules.EDITOR, quota_bytes=quota, access=rules.LINK_SIGNED_IN
    )


def editable(service, quota=10 * MB):
    link = signed_in_editor(service, quota=quota)
    return link, link_headers(service, link)


@pytest.fixture
def admin(service):
    return make_caller(service)


def put(web, path, data, headers, *, overwrite=False):
    extra = {"X-Arthur-Overwrite": "1"} if overwrite else {}
    return web.put(f"/web/v1/spaces/link/content/{path}", data=data, headers={**headers, **extra})


def test_editable_link_uploads_overwrites_and_deletes(web, configured, inbox):
    link, headers = editable(configured)
    info = web.get("/web/v1/link", headers=headers).json
    assert info["role"] == "editor"
    assert info["quota"] == {"limit": 10 * MB, "used": EXISTING}

    assert put(web, "new.txt", b"hello", headers).status_code == 201
    assert (inbox / "new.txt").read_bytes() == b"hello"
    assert put(web, "sub/deep.txt", b"x", headers).status_code == 201, "可以放進已經有的子資料夾"
    assert put(web, "old.txt", b"changed", headers).status_code == 409, "同名的檔案要明說覆蓋"
    assert put(web, "old.txt", b"changed", headers, overwrite=True).status_code == 200
    assert web.delete("/web/v1/spaces/link/entries/new.txt", headers=headers).status_code == 200
    assert not (inbox / "new.txt").exists()

    found = configured.events.query(actor=f"link:{link.id}")
    actions = [event["action"] for event in found]
    assert "upload" in actions and "delete" in actions, "拿到連結的人做的事都記在這條連結名下"
    assert {event["actor"] for event in found} == {f"link:{link.id}:{VISITOR}"}, "也記下是誰（登入的帳號）"
    listing = web.get("/web/v1/spaces/link/entries", headers=headers).json
    assert listing["role"] == "editor" and listing["quota"]["limit"] == 10 * MB


def test_editable_link_organizes_but_cannot_leave_its_folder(web, configured, inbox):
    _, headers = editable(configured)
    assert put(web, "nofolder/a.txt", b"x", headers).status_code == 201, "上傳資料夾會順便建子資料夾"
    assert web.post("/web/v1/spaces/link/folders", json={"path": "x"}, headers=headers).status_code == 201
    assert web.post("/web/v1/spaces/link/rename", json={"path": "nofolder", "name": "y"}, headers=headers).status_code == 200
    assert web.post("/web/v1/spaces/link/move", json={"path": "y", "to": "x"}, headers=headers).status_code == 200
    root = web.post("/web/v1/spaces/link/rename", json={"path": "/", "name": "z"}, headers=headers)
    assert root.status_code in (400, 403), "連結的起點本身不能改名"
    assert web.delete("/web/v1/spaces/link/entries/", headers=headers).status_code in (403, 404, 405)
    assert put(web, "../escape.txt", b"x", headers).status_code == 400
    assert web.get("/web/v1/spaces/drive/entries", headers=headers).status_code == 403


def test_folder_quota_counts_the_folder_and_its_trash(web, configured, inbox):
    _, headers = editable(configured, quota=rules.LINK_QUOTA_MIN_BYTES)
    limit = rules.LINK_QUOTA_MIN_BYTES
    big = b"a" * (limit - EXISTING - ITEM)
    assert put(web, "big.bin", big, headers).status_code == 201

    check = web.post("/web/v1/spaces/link/uploads", json={"path": "more.bin", "size": 5000}, headers=headers)
    assert check.status_code == 507 and check.json["error"] == "folder_full", "上傳前就先擋，不用等內容送完"
    assert put(web, "more.bin", b"b" * 5000, headers).status_code == 507
    assert put(web, "fits.bin", b"c" * 100, headers).status_code == 201, "剛好到上限還可以"

    assert web.delete("/web/v1/spaces/link/entries/big.bin", headers=headers).status_code == 200
    again = put(web, "again.bin", b"d" * 200, headers)
    assert again.status_code == 507, "刪掉的檔案還在垃圾桶裡，照樣算在上限裡（一直上傳再刪除繞不過去）"

    [item] = [row for row in configured.require_storage().trash_list() if row["original_path"] == "收件匣/big.bin"]
    configured.require_storage().trash_remove(item["id"], actor="admin")
    assert put(web, "again.bin", b"d" * 200, headers).status_code == 201, "擁有者清掉垃圾桶就空出來"


def test_owner_and_viewer_links_are_not_limited_by_folder_quota(web, configured, inbox):
    viewer = configured.links.create(("收件匣",), expires_at=None, actor="test")
    assert viewer.role == "viewer" and viewer.quota_bytes is None
    headers = {"X-Arthur-Link": viewer.code}
    assert web.get("/web/v1/link", headers=headers).json["quota"] is None
    assert put(web, "x.txt", b"x", headers).status_code == 403, "檢視的連結照舊不能寫"


def test_editable_link_needs_a_folder_and_a_quota(configured, inbox):
    signed_in = {"access": rules.LINK_SIGNED_IN}
    with pytest.raises(BadRequest, match="上限"):
        configured.links.create(("收件匣",), expires_at=None, actor="test", role=rules.EDITOR, **signed_in)
    with pytest.raises(BadRequest, match="資料夾"):
        configured.links.create(
            ("收件匣", "old.txt"), expires_at=None, actor="test", role=rules.EDITOR, quota_bytes=MB * 20, **signed_in
        )
    for quota in (rules.LINK_QUOTA_MIN_BYTES - 1, rules.LINK_QUOTA_MAX_BYTES + 1, True, "10"):
        with pytest.raises(ValueError):
            configured.links.create(("收件匣",), expires_at=None, actor="test", role=rules.EDITOR, quota_bytes=quota, **signed_in)
    with pytest.raises(BadRequest, match="公開的連結"):
        configured.links.create(("收件匣",), expires_at=None, actor="test", role=rules.EDITOR, quota_bytes=MB * 20)
    link = configured.links.create(("收件匣",), expires_at=None, actor="test", role=rules.VIEWER, quota_bytes=MB * 20)
    assert link.quota_bytes is None, "檢視的連結不帶上限"


def test_changing_a_link_to_view_only_takes_effect_on_the_next_request(web, configured, inbox):
    link, headers = editable(configured)
    assert put(web, "a.txt", b"a", headers).status_code == 201
    configured.links.update(link.id, permission=(rules.VIEWER, None), actor="test")
    assert put(web, "b.txt", b"b", headers).status_code == 403
    configured.links.update(link.id, permission=(rules.EDITOR, 20 * MB), actor="test")
    assert put(web, "b.txt", b"b", headers).status_code == 201


def test_admin_creates_and_changes_editable_links(admin, service, inbox):
    signed_in = {"access": "signed_in"}
    created = admin("POST", "/admin/v1/links", json={"path": "收件匣", "role": "editor", "quota_bytes": 20 * MB, **signed_in})
    assert created.status_code == 201, created.json
    link = created.json["link"]
    assert link["role"] == "editor" and link["quota_bytes"] == 20 * MB and link["used_bytes"] == EXISTING
    assert link["access"] == "signed_in"
    assert admin("POST", "/admin/v1/links", json={"path": "收件匣", "role": "editor", **signed_in}).status_code == 400
    assert admin("POST", "/admin/v1/links", json={"path": "收件匣", "role": "owner", "quota_bytes": 20 * MB, **signed_in}).status_code == 400
    public_editor = admin("POST", "/admin/v1/links", json={"path": "收件匣", "role": "editor", "quota_bytes": 20 * MB})
    assert public_editor.status_code == 400, "公開的連結不能編輯"
    to_public = admin("PATCH", f"/admin/v1/links/{link['id']}", json={"access": "public"})
    assert to_public.status_code == 400, "可以編輯的連結不能直接改成公開（要先改成檢視）"
    changed = admin("PATCH", f"/admin/v1/links/{link['id']}", json={"role": "viewer"}).json["link"]
    assert changed["role"] == "viewer" and changed["quota_bytes"] is None and changed["used_bytes"] is None
    viewer = admin("POST", "/admin/v1/links", json={"path": "收件匣"}).json["link"]
    assert viewer["role"] == "viewer", "沒給權限時是檢視（跟以前一樣）"


def test_older_database_gets_link_permission_columns(tmp_path):
    """版本 3 的資料庫（連結沒有 role、quota_bytes、code_secret）打開時補上欄位：原本的連結都是檢視、沒有上限，
    明文的隨機碼換成雜湊與加密過的值，原本的連結照樣打得開。"""
    from arthur_drive_host.access import Links
    from arthur_drive_host.core.paths import DataRoot
    from arthur_drive_host.db import Events, link_code_hash
    from arthur_drive_host.protect import unprotect

    path = str(tmp_path / "old.db")
    db = Database(path)
    db.close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE links DROP COLUMN role")
    conn.execute("ALTER TABLE links DROP COLUMN quota_bytes")
    conn.execute("ALTER TABLE links DROP COLUMN code_secret")
    conn.execute("ALTER TABLE links DROP COLUMN access")
    conn.execute("ALTER TABLE links DROP COLUMN downgraded_at")
    conn.execute(
        "INSERT INTO links(code, path, path_key, kind, item_id, created_at) VALUES('old-code', 'a', 'a', 'dir', '1-2', 'x')"
    )
    conn.execute("UPDATE meta SET value = '3' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    db = Database(path)
    try:
        row = db.connection().execute("SELECT * FROM links").fetchone()
        assert (row["role"], row["quota_bytes"], row["access"]) == ("viewer", None, "public")
        assert row["code"] == link_code_hash("old-code")
        assert unprotect(row["code_secret"]) == "old-code", "隨機碼轉成 protect() 存的值"
        if os.name == "nt":  # 只有 Windows 用 DPAPI 加密；其他系統的 protect() 原樣存（protect.py）
            assert "old-code" not in row["code_secret"]
        version = db.connection().execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        assert int(version["value"]) == SCHEMA_VERSION, "升到最新版"
        root = tmp_path / "root"
        (root / "a").mkdir(parents=True)
        links = Links(db, DataRoot(str(root)), Events(db))
        [link] = [item for item in links.list()]
        assert link.code == "old-code", "阿舍雲管理照樣顯示得出網址"
    finally:
        db.close()


def test_link_codes_are_not_stored_in_plain_text(configured, inbox):
    """資料庫（與備份）被複製走時，裡面的連結不能直接用：只存雜湊與加密過的隨機碼。"""
    link = configured.links.create(("收件匣",), expires_at=None, actor="test")
    row = configured.db.connection().execute("SELECT * FROM links WHERE id = ?", (link.id,)).fetchone()
    assert link.code not in tuple(str(value) for value in row)
    assert configured.links.by_code(link.code).id == link.id
    assert configured.links.by_code(row["code"]) is None, "拿資料庫裡的雜湊當隨機碼用不行"



# ---------------------------------------------------------------- 涵蓋同一個資料夾的好幾條連結


def test_a_second_link_to_the_same_folder_shares_its_usage(web, configured, inbox):
    """同一個資料夾開兩條連結，每條各自的上限都看整個資料夾的用量，換一條連結繞不過去。"""
    limit = rules.LINK_QUOTA_MIN_BYTES
    _, first = editable(configured, quota=limit)
    _, second = editable(configured, quota=limit)
    assert put(web, "big.bin", b"a" * (limit - EXISTING - ITEM), first).status_code == 201
    assert put(web, "more.bin", b"b" * 5000, second).status_code == 507


def test_a_link_inside_another_link_is_held_to_both_quotas(web, configured, inbox):
    """資料夾裡面又開一條上限比較大的連結：放進裡面的東西照樣算進外面那條的上限。"""
    limit = rules.LINK_QUOTA_MIN_BYTES
    editable(configured, quota=limit)
    inner = signed_in_editor(configured, ("收件匣", "sub"), quota=limit * 10)
    headers = link_headers(configured, inner)
    assert put(web, "a.bin", b"a" * (limit - EXISTING - ITEM), headers).status_code == 201
    check = web.post("/web/v1/spaces/link/uploads", json={"path": "b.bin", "size": 5000}, headers=headers)
    assert check.status_code == 507, "外面那條連結的上限也要守住"
    assert put(web, "b.bin", b"b" * 5000, headers).status_code == 507


def test_disabled_links_do_not_hold_back_uploads(web, configured, inbox):
    limit = rules.LINK_QUOTA_MIN_BYTES
    outer, _ = editable(configured, quota=limit)
    configured.links.set_enabled(outer.id, False, actor="test")
    inner = signed_in_editor(configured, ("收件匣", "sub"), quota=limit * 10)
    assert put(web, "a.bin", b"a" * limit, link_headers(configured, inner)).status_code == 201


def test_identical_reupload_near_the_quota_is_allowed_with_a_checksum(web, configured, inbox):
    """內容完全一樣的檔案再傳一次不會多用空間：帶了檢查碼就不擋。沒帶檢查碼（網頁）的照大小算。"""
    import hashlib

    limit = rules.LINK_QUOTA_MIN_BYTES
    _, headers = editable(configured, quota=limit)
    data = b"a" * (limit - EXISTING - ITEM)
    assert put(web, "big.bin", data, headers).status_code == 201
    assert put(web, "big.bin", data, headers, overwrite=True).status_code == 507
    with_digest = {**headers, "X-Arthur-Sha256": hashlib.sha256(data).hexdigest()}
    response = put(web, "big.bin", data, with_digest, overwrite=True)
    assert response.status_code == 200 and response.json["state"] == "unchanged"


def test_identical_upload_that_becomes_a_new_file_is_still_held_to_the_quota(web, configured, inbox, monkeypatch):
    """「內容相同」是開始時的判斷：慢的上傳期間原檔被刪掉（或換掉），存進去時就會增加用量，要照上限擋下。

    tells_check（2026-12-18）：先送內容相同的上傳（不預留上限），收內容期間另一個請求刪掉原檔，
    提交時變成新建、整份算進用量，重複幾次就超過上限（上限 10 MB 用到 35 MB）。
    """
    import hashlib

    limit = rules.LINK_QUOTA_MIN_BYTES
    _, headers = editable(configured, quota=limit)
    data = b"z" * (limit // 2)
    with_digest = {**headers, "X-Arthur-Sha256": hashlib.sha256(data).hexdigest()}
    assert put(web, "a.bin", data, headers).status_code == 201
    store = configured.require_storage()
    other = create_web_app(configured).test_client()
    commit = store._commit

    def delete_first(upload, digest):
        # 內容已經收完、還沒存進去：這時原檔被刪掉（進垃圾桶，仍算在上限裡）。
        assert other.delete("/web/v1/spaces/link/entries/a.bin", headers=headers).status_code == 200
        return commit(upload, digest)

    monkeypatch.setattr(store, "_commit", delete_first)
    response = put(web, "a.bin", data, with_digest, overwrite=True)
    assert response.status_code == 507
    monkeypatch.setattr(store, "_commit", commit)
    configured.require_folder_quotas().invalidate()
    used = web.get("/web/v1/link", headers=headers).json["quota"]["used"]
    assert used <= limit
    assert not os.path.exists(os.path.join(inbox, "a.bin")), "被擋下的上傳沒有存進去"


def test_folder_usage_is_remembered_and_follows_changes(configured, inbox, data_dir):
    """用量算一次之後記下來；經過阿舍雲的上傳即時加上去，清垃圾桶後重算，直接放進去的過期後才算進來。"""
    quotas = configured.require_folder_quotas()
    now = [0.0]
    quotas._monotonic = lambda: now[0]
    assert quotas.usage(("收件匣",)) == EXISTING
    (inbox / "direct.bin").write_bytes(b"d" * 7)
    assert quotas.usage(("收件匣",)) == EXISTING, "記下來的還沒過期"
    storage = configured.require_storage()
    upload = storage.begin_upload(("收件匣", "via.bin"), 5000, None, "test")
    upload.write(b"v" * 5000)
    upload.commit()
    assert quotas.usage(("收件匣",)) == EXISTING + 5000, "經過阿舍雲的上傳即時加上去"
    storage.delete(("收件匣", "via.bin"), "test")
    assert quotas.usage(("收件匣",)) == EXISTING + 5000, "刪掉的進垃圾桶，照樣算"
    [item] = storage.trash_list()
    storage.trash_remove(item["id"], actor="test")
    assert quotas.usage(("收件匣",)) == EXISTING + ITEM, "清垃圾桶之後重算（直接放進去的也一起算到）"
    (inbox / "direct2.bin").write_bytes(b"e" * 5)
    now[0] += rules.FOLDER_USAGE_TTL.total_seconds()
    assert quotas.usage(("收件匣",)) == EXISTING + 2 * ITEM


def test_a_rejected_patch_changes_nothing(admin, service, inbox):
    """權限與到期時間一起改、其中一項不合時，兩項都不改（不會只改到一半）。"""
    link = admin("POST", "/admin/v1/links", json={"path": "收件匣", "expires_days": 30, "access": "signed_in"}).json["link"]
    reply = admin("PATCH", f"/admin/v1/links/{link['id']}", json={"role": "editor", "quota_bytes": 20 * MB, "expires_days": 0})
    assert reply.status_code == 400
    after = service.links.get(link["id"])
    assert after.role == "viewer" and after.quota_bytes is None
    assert after.expires_at == link["expires_at"]
    reply = admin("PATCH", f"/admin/v1/links/{link['id']}", json={"role": "editor", "expires_days": None})
    assert reply.status_code == 400, "可以編輯卻沒給上限"
    assert service.links.get(link["id"]).expires_at == link["expires_at"]


def test_link_ids_are_never_reused(configured, inbox):
    """刪掉最新的一條再建，不會拿到同一個編號：活動紀錄的 link:<編號> 才不會把兩條連結混在一起。"""
    first = configured.links.create(("收件匣",), expires_at=None, actor="test")
    second = configured.links.create(("收件匣",), expires_at=None, actor="test")
    configured.links.remove(second.id, actor="test")
    third = configured.links.create(("收件匣",), expires_at=None, actor="test")
    assert third.id > second.id > first.id


def test_links_cannot_upload_shortcuts_or_programs(web, configured, inbox):
    """經由連結的人不能放捷徑、程式這類檔案：檔案總管打開資料夾就會去讀捷徑的圖示，打開程式就會執行。"""
    _, headers = editable(configured)
    for name in ("x.url", "Report.PDF.lnk", "a.library-ms", "setup.exe", "run.BAT", "desktop.ini", "disk.ISO", "help.chm", "app.msix"):
        check = web.post("/web/v1/spaces/link/uploads", json={"path": name, "size": 1}, headers=headers)
        assert check.status_code == 415 and check.json["error"] == "blocked_type", name
        assert put(web, name, b"x", headers).status_code == 415, name
        assert not (inbox / name).exists()
    assert put(web, "archive.exe.zip", b"x", headers).status_code == 201, "只看最後的副檔名"


def test_each_link_has_its_own_request_limit(configured, inbox):
    """拿著有效連結的請求也有每分鐘的上限（每條連結各自算），用完不影響別條連結。"""
    web = create_web_app(configured, link_per_minute=5).test_client()
    _, first = editable(configured)
    _, second = editable(configured)
    codes = [web.get("/web/v1/link", headers=first).status_code for _ in range(7)]
    assert codes[:5] == [200] * 5 and codes[5:] == [429, 429]
    assert web.get("/web/v1/link", headers=second).status_code == 200


def test_resumable_uploads_reserve_the_folder_quota_when_they_open(web, configured, inbox):
    """續傳的上傳在開的時候就預留資料夾上限：同時開很多個再一起傳完，總量也不會超過上限。"""
    import hashlib

    limit = rules.LINK_QUOTA_MIN_BYTES
    _, headers = editable(configured, quota=limit)
    piece = (limit - EXISTING) // 3  # 扣掉資料夾裡原本有的，放得下 3 個
    data = b"r" * piece

    def start(name):
        return web.post(
            "/web/v1/spaces/link/resumable",
            json={"path": name, "size": piece, "sha256": hashlib.sha256(data).hexdigest()},
            headers=headers,
        )

    opened = [start(f"{n}.bin") for n in range(5)]
    assert [reply.status_code for reply in opened] == [201, 201, 201, 507, 507]
    assert opened[3].json["error"] == "folder_full"
    ids = [reply.json["id"] for reply in opened[:3]]
    assert web.delete(f"/web/v1/resumable/{ids[2]}", headers=headers).status_code == 200
    assert start("again.bin").status_code == 201, "取消的上傳放掉預留"
    first = web.patch(
        f"/web/v1/resumable/{ids[0]}", data=data,
        headers={**headers, "Upload-Offset": "0", "Content-Type": "application/offset+octet-stream"},
    )
    assert first.status_code == 200 and first.json["done"] is True, "傳完時不會把自己的預留算兩次"
    assert (inbox / "0.bin").stat().st_size == piece
    assert start("more.bin").status_code == 507, "傳完的已經算進用量"


def test_resumable_limit_per_person_holds_when_opened_at_once(configured, inbox, monkeypatch):
    import threading

    resumable = configured.resumable
    storage = configured.require_storage()
    monkeypatch.setattr(rules, "RESUMABLE_PER_OWNER", 2)
    real_check = storage.check_destination
    gate = threading.Barrier(2)

    def slow_check(*args, **kwargs):
        # 數完之後在這裡等到有兩個才往下：舊的寫法（數完沒佔位）8 個全都會走到這裡、全部成功。
        gate.wait(timeout=5)
        return real_check(*args, **kwargs)

    monkeypatch.setattr(storage, "check_destination", slow_check)
    results = []

    def open_one(n):
        try:
            resumable.create(
                owner="user:a@example.com", actor="a", space="drive", path=f"收件匣/{n}.bin",
                segments=("收件匣", f"{n}.bin"), size=1, sha256="0" * 64, overwrite=False, make_parents=True,
            )
            results.append("ok")
        except Exception as exc:  # noqa: BLE001
            results.append(type(exc).__name__)

    threads = [threading.Thread(target=open_one, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert sorted(results) == ["TooManyUploads"] * 6 + ["ok"] * 2, results


# ---------------------------------------------------------------- 項目的個數（空的檔案與資料夾）


def mkdir(web, path, headers, space="link"):
    return web.post(f"/web/v1/spaces/{space}/folders", json={"path": path}, headers=headers)


def test_empty_files_and_folders_use_up_the_quota(web, configured, inbox):
    """空的檔案與資料夾也占硬碟、也要掃描與備份：內容是 0 也照樣算，個數就不會沒有上限。"""
    limit = rules.LINK_QUOTA_MIN_BYTES
    _, headers = editable(configured, quota=limit)
    for index in range((limit - EXISTING) // ITEM - 2):
        (inbox / f"空的 {index}").touch()

    def put_empty(name):
        # 測試用戶端沒有內容時不會自己帶長度（瀏覽器與 App 會帶 Content-Length: 0）。
        return web.put(
            f"/web/v1/spaces/link/content/{name}", headers=headers, environ_overrides={"CONTENT_LENGTH": "0"}
        )

    assert put_empty("a").status_code == 201 and mkdir(web, "b", headers).status_code == 201, "剛好滿"
    full = put_empty("c")
    assert full.status_code == 507 and full.json["error"] == "folder_full"
    full = mkdir(web, "c", headers)
    assert full.status_code == 507 and full.json["error"] == "folder_full"
    assert mkdir(web, "b", headers).status_code == 200, "已經有的資料夾不用建"


def test_folders_created_at_once_must_all_fit(web, configured, inbox):
    limit = rules.LINK_QUOTA_MIN_BYTES
    _, headers = editable(configured, quota=limit)
    assert put(web, "big.bin", b"a" * (limit - EXISTING - 3 * ITEM), headers).status_code == 201
    assert mkdir(web, "1/2/3/4", headers).status_code == 507, "一次要建四層，只放得下三層"
    assert mkdir(web, "1/2/3", headers).status_code == 201
    assert not (inbox / "1" / "2" / "3" / "4").exists()


def test_folders_are_not_created_when_the_disk_is_low(web, configured, inbox, disk):
    _, headers = editable(configured)
    disk.free = rules.MIN_FREE_DISK_BYTES + ITEM - 1
    low = mkdir(web, "x", headers)
    assert low.status_code == 507 and low.json["error"] == "disk_full"
    _, token = configured.sessions.create("me@example.com", "test")
    owner = {"Authorization": f"Bearer {token}"}
    assert mkdir(web, "擁有者的", owner, space="drive").status_code == 201, "擁有者要能建資料夾來整理"
