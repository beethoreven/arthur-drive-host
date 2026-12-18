"""分享、連結與網址代號跟著檔案總管的改名、搬移走（access.follow、identity.locate），以及 #item= 的網址。

用編號找項目只在 Windows（NTFS）上做得到：其他平台這些測試略過，照舊是「對不上就停用」（test_access.py）。
"""

from __future__ import annotations

import os
import shutil
import sys

import pytest

from arthur_drive_host.access import MISSING, follow_explorer_change, looks_like_item_code
from arthur_drive_host.api_web import create_web_app

OWNER = "me@example.com"
FRIEND = "friend@gmail.com"
OTHER = "other@gmail.com"
ORIGIN = "https://arthur-drive.github.io"

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="用檔案編號找項目只在 Windows 上做得到")


@pytest.fixture
def svc(service, data_dir):
    settings = service.settings
    settings.owner_email = OWNER
    settings.google_client_id = "123-abc.apps.googleusercontent.com"
    settings.web_url = ORIGIN + "/"
    settings.public_enabled = True
    (data_dir / "A" / "B").mkdir(parents=True)
    (data_dir / "A" / "B" / "b.txt").write_bytes(b"b")
    (data_dir / "A" / "a.txt").write_bytes(b"a")
    return service


@pytest.fixture
def web(svc):
    return create_web_app(svc).test_client()


def login(web, email):
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{email}"})
    assert reply.status_code == 200, reply.json
    return {"Authorization": f"Bearer {reply.json['token']}"}


def share(svc, path, email=FRIEND, role="viewer"):
    return svc.shares.create(tuple(path.split("/")), email, role, actor="test")


def only(items):
    [item] = items
    return item


# ---------------------------------------------------------------- 分享與連結跟著走


@windows_only
def test_share_follows_a_folder_renamed_in_explorer(svc, data_dir):
    share(svc, "A/B")
    os.rename(data_dir / "A" / "B", data_dir / "A" / "改名後")
    listed = only(svc.shares.list())
    assert listed.active and listed.path == "A/改名後"
    event = only(svc.events.query(action="share_followed"))
    assert event["actor"] == "explorer" and event["path"] == "A/改名後" and event["detail"]["from"] == "A/B"


@windows_only
def test_renaming_a_parent_moves_everything_under_it(svc, data_dir):
    inner = share(svc, "A/B")
    top = share(svc, "A", email=OTHER)
    link = svc.links.create(("A", "B", "b.txt"), expires_at=None, actor="test")
    os.rename(data_dir / "A", data_dir / "Z")
    svc.shares.verify_all()  # 服務啟動時與監看到改動時做的
    by_id = {s.id: s for s in svc.shares.list()}
    assert by_id[top.id].path == "Z" and by_id[inner.id].path == "Z/B", "上層跟著走，底下的照前綴一起改"
    assert svc.links.get(link.id).path == "Z/B/b.txt" and svc.links.get(link.id).disabled_at is None


@windows_only
def test_file_share_follows_rename_and_survives_saves(svc, data_dir):
    created = share(svc, "A/a.txt", role="editor")
    temp = data_dir / "A" / "~a.tmp"
    temp.write_bytes(b"v2")
    os.replace(temp, data_dir / "A" / "a.txt")  # 存檔：編號換了
    saved = only(svc.shares.list())
    assert saved.active and saved.item_id != created.item_id, "位置上還是檔案：同一個，順手記下新的編號"
    os.rename(data_dir / "A" / "a.txt", data_dir / "A" / "B" / "改名.txt")
    moved = only(svc.shares.list())
    assert moved.active and moved.path == "A/B/改名.txt"


@windows_only
def test_saved_then_renamed_while_not_watching_is_lost(svc, data_dir):
    """服務沒在跑時先存檔又改名：記下的編號已經舊了，找不到（使用者接受的限制）。"""
    share(svc, "A/a.txt")
    temp = data_dir / "A" / "~a.tmp"
    temp.write_bytes(b"v2")
    os.replace(temp, data_dir / "A" / "a.txt")
    os.rename(data_dir / "A" / "a.txt", data_dir / "A" / "改名.txt")
    listed = only(svc.shares.list())
    assert not listed.active and listed.disabled_reason == MISSING


def test_moved_out_of_the_cloud_folder_is_gone(svc, data_dir, tmp_path):
    share(svc, "A/B")
    outside = tmp_path / "外面"
    shutil.move(str(data_dir / "A" / "B"), str(outside))
    listed = only(svc.shares.list())
    assert not listed.active and listed.disabled_reason == MISSING


def test_moved_into_the_internal_folder_is_gone(svc, data_dir):
    """阿舍雲自己的垃圾桶（.arthur-drive 底下）也算不見了：垃圾桶不對外。"""
    share(svc, "A/B")
    shutil.move(str(data_dir / "A" / "B"), str(data_dir / ".arthur-drive" / "trash" / "B"))
    assert not only(svc.shares.list()).active


@windows_only
def test_a_new_folder_with_the_old_name_does_not_take_the_share(svc, data_dir):
    share(svc, "A/B")
    os.rename(data_dir / "A" / "B", data_dir / "A" / "舊的")
    (data_dir / "A" / "B").mkdir()
    assert only(svc.shares.list()).path == "A/舊的"


@windows_only
def test_disabled_share_at_the_destination_gives_way(svc, data_dir):
    """新位置上同一個人有一筆早就停用的舊分享（唯一的鍵是位置＋信箱）：舊的那筆刪掉，跟過去的這筆照常用。"""
    (data_dir / "C").mkdir()
    old = share(svc, "C")
    os.rmdir(data_dir / "C")
    assert not only(svc.shares.list()).active
    moving = share(svc, "A/B")
    os.rename(data_dir / "A" / "B", data_dir / "C")
    listed = svc.shares.list()
    assert [(s.id, s.path, s.active) for s in listed] == [(moving.id, "C", True)]


def test_already_disabled_shares_are_not_revived(svc, data_dir):
    created = share(svc, "A/B")
    svc.shares.set_role(created.id, "viewer", actor="test")
    os.rename(data_dir / "A" / "B", data_dir / "A" / "X")
    os.rename(data_dir / "A" / "X", data_dir / "A" / "Y")
    svc.db.connection().execute("UPDATE shares SET disabled_at = '2026-01-01T00:00:00.000Z', disabled_reason = 'missing'")
    listed = only(svc.shares.list())
    assert not listed.active and listed.path == "A/B", "停用的不去找"


# ---------------------------------------------------------------- 監看到的改名


def test_case_only_rename_updates_the_recorded_case(svc, data_dir):
    share(svc, "A/B")
    os.rename(data_dir / "A" / "B", data_dir / "A" / "b")
    follow_explorer_change(svc.db, svc.root, svc.events, "rename", ("A", "B"), ("A", "b"))
    assert only(svc.shares.list()).path == "A/b"
    assert svc.events.query(action="share_followed") == [], "只改大小寫不另外記"


def test_explorer_rename_moves_items_whose_file_id_is_stale(svc, data_dir):
    """檔案存過檔（編號換了）、沒人打開過，之後上層在檔案總管改名：監看照前綴改，代號還打得開。"""
    code = svc.items.code_for(("A", "a.txt"))
    temp = data_dir / "A" / "~a.tmp"
    temp.write_bytes(b"v2")
    os.replace(temp, data_dir / "A" / "a.txt")
    os.rename(data_dir / "A", data_dir / "Z")
    follow_explorer_change(svc.db, svc.root, svc.events, "rename", ("A",), ("Z",))
    assert svc.items.find(code) == (("Z", "a.txt"), "file")


def test_save_that_renames_the_original_away_is_not_followed(svc, data_dir):
    """存檔軟體「原檔改名成暫存→寫新檔→刪暫存」：整理時原位置又有檔案，不跟去暫存檔。"""
    share(svc, "A/a.txt")
    os.rename(data_dir / "A" / "a.txt", data_dir / "A" / "~WRL0001.tmp")
    (data_dir / "A" / "a.txt").write_bytes(b"v2")
    follow_explorer_change(svc.db, svc.root, svc.events, "rename", ("A", "a.txt"), ("A", "~WRL0001.tmp"))
    os.remove(data_dir / "A" / "~WRL0001.tmp")
    listed = only(svc.shares.list())
    assert listed.active and listed.path == "A/a.txt"


def test_guessed_move_needs_the_same_item(svc, data_dir):
    """跨資料夾的搬移是監看從「同名的一刪一增」猜的：新位置的編號要對得上才改。"""
    share(svc, "A/B")
    (data_dir / "C").mkdir()
    shutil.rmtree(data_dir / "A" / "B")
    (data_dir / "C" / "B").mkdir()
    follow_explorer_change(svc.db, svc.root, svc.events, "move", ("A", "B"), ("C", "B"))
    assert only(svc.shares.list()).disabled_reason == MISSING, "同名但不是同一個資料夾"


# ---------------------------------------------------------------- 網址代號


def test_one_code_per_item(svc, data_dir):
    first = svc.items.code_for(("A", "B"))
    assert looks_like_item_code(first) and svc.items.code_for(("a", "b")) == first, "同一個位置（不分大小寫）同一個代號"
    assert svc.items.code_for(("A",)) != first
    assert svc.items.find(first) == (("A", "B"), "dir")
    assert svc.items.find("x" * 22) is None and svc.items.find("壞掉") is None


@windows_only
def test_code_follows_and_trash_hides_it(svc, data_dir):
    code = svc.items.code_for(("A", "B"))
    os.rename(data_dir / "A" / "B", data_dir / "A" / "C")
    assert svc.items.find(code) == (("A", "C"), "dir")
    svc.storage.delete(("A", "C"), actor="test")
    assert svc.items.find(code) is None, "在垃圾桶裡就是找不到，連擁有者也一樣"
    [entry] = svc.storage.trash_list()
    svc.storage.trash_restore(entry["id"], actor="test")
    assert svc.items.find(code) == (("A", "C"), "dir"), "救回原位後同一個代號又能用"


def test_a_new_folder_at_the_old_place_gets_a_new_code(svc, data_dir):
    old = svc.items.code_for(("A", "B"))
    shutil.rmtree(data_dir / "A" / "B")
    (data_dir / "A" / "B").mkdir()
    assert svc.items.code_for(("A", "B")) != old
    assert svc.items.find(old) is None


@windows_only
def test_saving_refreshes_the_code_so_a_later_move_is_followed(svc, data_dir):
    """沒有分享、只複製過網址的檔案：服務在跑時存檔（換了編號）再搬到別的資料夾，代號照樣跟上。"""
    from arthur_drive_host.explorer import Change

    code = svc.items.code_for(("A", "a.txt"))
    temp = data_dir / "A" / "~a.tmp"
    temp.write_bytes(b"v2")
    os.replace(temp, data_dir / "A" / "a.txt")
    svc._explorer_changes([Change("modify", ("A", "a.txt"), kind="file")])  # 監看看到存檔
    (data_dir / "C").mkdir()
    os.rename(data_dir / "A" / "a.txt", data_dir / "C" / "a.txt")
    svc._explorer_changes([Change("move", ("A", "a.txt"), to=("C", "a.txt"), kind="file")])
    assert svc.items.find(code) == (("C", "a.txt"), "file")


@windows_only
def test_late_follow_leaves_the_new_folder_with_the_old_name_alone(svc, data_dir):
    """服務沒在跑時 A 改名、又建了新的 A：之後才用到舊 A 的代號，新 A 裡的分享與代號留在原地。"""
    old_a = svc.items.code_for(("A",))
    os.rename(data_dir / "A", data_dir / "舊的")
    (data_dir / "A" / "X").mkdir(parents=True)
    new_x = svc.items.code_for(("A", "X"))
    share(svc, "A/X", email=OTHER)
    assert svc.items.find(old_a) == (("舊的",), "dir")
    rows = svc.db.connection().execute("SELECT path FROM shares").fetchall()
    assert [row["path"] for row in rows] == ["A/X"], "新 A 裡的分享不跟著舊 A 搬"
    assert svc.items.find(new_x) == (("A", "X"), "dir")


def test_listing_does_not_look_up_old_codes(svc, data_dir, monkeypatch):
    """同一個位置刪了又建很多次：舊代號的列留著，但打開清單時不會一列一列用編號去找。"""
    from arthur_drive_host import access

    old = []
    for _ in range(3):
        old.append(svc.items.code_for(("A", "B")))
        shutil.rmtree(data_dir / "A" / "B")
        (data_dir / "A" / "B").mkdir()
    current = svc.items.code_for(("A", "B"))

    def no_lookup(*_args):
        raise AssertionError("code_for 不該用編號去找")

    monkeypatch.setattr(access, "locate", no_lookup)
    assert current not in old and svc.items.code_for(("A", "B")) == current


# ---------------------------------------------------------------- #item= 的網址（網頁入口）


def test_open_item_uses_each_persons_own_access(svc, web, data_dir):
    share(svc, "A", email=FRIEND)
    share(svc, "A/B", email=OTHER)
    code = svc.items.code_for(("A", "B"))
    owner = web.get(f"/web/v1/items/{code}", headers=login(web, OWNER)).json
    assert owner == {"space": "drive", "path": "A/B", "kind": "dir", "role": "owner"}
    friend = web.get(f"/web/v1/items/{code}", headers=login(web, FRIEND))
    a_space = f"s{svc.shares.list(email=FRIEND)[0].group_id}"
    assert friend.json == {"space": a_space, "path": "B", "kind": "dir", "role": "viewer"}, "X 打得開 Y 那筆 A/B 的網址"
    other = web.get(f"/web/v1/items/{code}", headers=login(web, OTHER)).json
    assert other["path"] == "" and other["space"] != a_space


def test_open_item_says_the_same_thing_when_it_cannot(svc, web, data_dir):
    share(svc, "A/B", email=FRIEND)
    code = svc.items.code_for(("A", "a.txt"))
    headers = login(web, FRIEND)
    no_access = web.get(f"/web/v1/items/{code}", headers=headers)
    missing = web.get("/web/v1/items/" + "x" * 22, headers=headers)
    garbage = web.get("/web/v1/items/壞掉", headers=headers)
    assert no_access.status_code == missing.status_code == garbage.status_code == 404
    assert no_access.json == missing.json == garbage.json
    assert no_access.json["message"] == "找不到這個項目，或你目前登入的帳號沒有權限"
    assert web.get(f"/web/v1/items/{code}").status_code == 401, "沒登入：先登入"
    svc.people.set_disabled(FRIEND, True)
    disabled = web.get(f"/web/v1/items/{code}", headers=headers)
    assert disabled.status_code in (401, 403) and "停用" in disabled.json["message"]


def test_listing_carries_the_code_of_the_current_folder(svc, web, data_dir):
    space = f"s{share(svc, 'A', email=FRIEND).group_id}"
    headers = login(web, FRIEND)
    listing = web.get(f"/web/v1/spaces/{space}/entries/B", headers=headers).json
    assert listing["item"] == svc.items.code_for(("A", "B"))
    file_code = web.post(f"/web/v1/spaces/{space}/item/B/b.txt", headers=headers).json["item"]
    assert svc.items.find(file_code) == (("A", "B", "b.txt"), "file")


def test_old_share_url_opens_for_someone_with_access_from_above(svc, web, data_dir):
    share(svc, "A", email=FRIEND)
    group = share(svc, "A/B", email=OTHER).group_id
    friend = web.get(f"/web/v1/shares/{group}/location", headers=login(web, FRIEND)).json
    assert friend["path"] == "B" and friend["space"].startswith("s")
    (data_dir / "別的").mkdir()
    share(svc, "別的", email="nobody@gmail.com")
    stranger = web.get(f"/web/v1/shares/{group}/location", headers=login(web, "nobody@gmail.com"))
    assert stranger.status_code == 404, "看不到的跟不存在同一句話"


def test_quota_hint_follows_the_current_folder(svc, web, data_dir):
    share(svc, "A", email=FRIEND, role="viewer")
    inner = share(svc, "A/B", email=FRIEND, role="editor")
    svc.shares.set_quota(inner.group_id, 50 * 1024 * 1024, actor="test")
    headers = login(web, FRIEND)
    space = f"s{svc.shares.list(email=FRIEND)[0].group_id}"
    assert "quota" not in web.get(f"/web/v1/spaces/{space}/entries", headers=headers).json
    inside = web.get(f"/web/v1/spaces/{space}/entries/B", headers=headers).json
    assert inside["quota"]["limit"] == 50 * 1024 * 1024, "從上層的分享進到 B，也看得到 B 的上限"


# ---------------------------------------------------------------- 接上真的監看


@pytest.mark.windows
def test_watching_follows_renames_right_away(svc, data_dir, monkeypatch):
    import time

    from arthur_drive_host import explorer

    monkeypatch.setattr(explorer, "MERGE_WINDOW", 0.5)
    share(svc, "A/B")
    code = svc.items.code_for(("A", "a.txt"))
    temp = data_dir / "A" / "~a.tmp"
    temp.write_bytes(b"v2")
    os.replace(temp, data_dir / "A" / "a.txt")  # 存檔：代號記下的編號舊了
    watch = explorer.ExplorerWatcher(
        svc.root, svc.events, svc.require_storage().own_writes, svc.settings, on_changes=svc._explorer_changes,
    )
    watch._aggregator._window = 0.5
    watch.start()
    try:
        os.rename(data_dir / "A", data_dir / "Z")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not svc.events.query(action="share_followed"):
            time.sleep(0.1)
    finally:
        watch.stop()
    rows = svc.db.connection().execute("SELECT path FROM shares").fetchall()
    assert [row["path"] for row in rows] == ["Z/B"], "監看到就改，不用等有人用到"
    assert svc.items.find(code) == (("Z", "a.txt"), "file"), "編號舊了的代號也照前綴跟上"


# ---------------------------------------------------------------- 經過阿舍雲刪掉的檔案（tells_check 2026-12-18）


def test_old_item_link_does_not_open_a_new_file_put_in_the_same_place(svc, web, data_dir):
    """檔案經過阿舍雲刪掉，之後同一個位置放了另一份同名檔案：舊網址回「找不到」，新檔案拿到新的代號。"""
    store = svc.require_storage()
    owner = login(web, OWNER)
    old_code = svc.items.code_for(("A", "a.txt"))
    store.delete(("A", "a.txt"), "owner")
    (data_dir / "A" / "a.txt").write_bytes(b"another file")
    assert web.get(f"/web/v1/items/{old_code}", headers=owner).status_code == 404
    new_code = svc.items.code_for(("A", "a.txt"))
    assert new_code != old_code
    assert web.get(f"/web/v1/items/{new_code}", headers=owner).json["path"] == "A/a.txt"


def test_item_link_works_again_when_its_own_file_is_restored(svc, web, data_dir):
    """刪掉再從垃圾桶救回原本那一份（包括刪之前上傳過新版本）：舊網址又能用；救回的是資料夾時，裡面的檔案也一樣。"""
    store = svc.require_storage()
    owner = login(web, OWNER)
    code = svc.items.code_for(("A", "a.txt"))
    with store.begin_upload(("A", "a.txt"), 9, None, "owner", overwrite=True) as job:
        job.write(b"version 2")
        job.commit()
    trash_id = store.delete(("A", "a.txt"), "owner")["trash_id"]
    assert web.get(f"/web/v1/items/{code}", headers=owner).status_code == 404, "在垃圾桶裡：找不到"
    store.trash_restore(trash_id, actor="owner")
    assert web.get(f"/web/v1/items/{code}", headers=owner).json["path"] == "A/a.txt"

    folder_trash = store.delete(("A",), "owner")["trash_id"]
    assert web.get(f"/web/v1/items/{code}", headers=owner).status_code == 404
    store.trash_restore(folder_trash, actor="owner")
    assert web.get(f"/web/v1/items/{code}", headers=owner).json["path"] == "A/a.txt"
