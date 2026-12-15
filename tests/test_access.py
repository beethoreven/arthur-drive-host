"""分享、公開連結、人員與授權（access.py）。網頁入口的整段流程在 test_api_web.py；這裡測規則本身。"""

from __future__ import annotations

import datetime as dt
import os
import shutil

import pytest

from arthur_drive_host.access import (
    DELETE,
    DELETED,
    MANAGE,
    MISSING,
    READ,
    REPLACED,
    WRITE,
    NoAccess,
    Principal,
    check_item,
)
from arthur_drive_host.storage import BadRequest, Forbidden, NotFound

OWNER = "me@example.com"
FRIEND = "friend@gmail.com"


@pytest.fixture
def svc(service, data_dir):
    service.settings.owner_email = OWNER
    (data_dir / "相片" / "2026").mkdir(parents=True)
    (data_dir / "相片" / "2026" / "a.jpg").write_bytes(b"x")
    (data_dir / "文件").mkdir()
    (data_dir / "文件" / "報告.docx").write_bytes(b"v1")
    return service


def friend(svc):
    return svc.access.user_principal(FRIEND)


# ---------------------------------------------------------------- 項目的身分


def test_folder_must_be_the_same_folder(svc, data_dir):
    share = svc.shares.create(("相片",), FRIEND, "viewer", actor="test")
    assert check_item(svc.root, ("相片",), "dir", share.item_id) is None
    os.rename(data_dir / "相片", data_dir / "相片-舊")
    assert check_item(svc.root, ("相片",), "dir", share.item_id) == MISSING
    (data_dir / "相片").mkdir()
    assert check_item(svc.root, ("相片",), "dir", share.item_id) == REPLACED, "後來新建的同名資料夾不算"
    [listed] = svc.shares.list()
    assert listed.active and listed.path == "相片-舊", "分享跟著改名後的資料夾走，不套到新建的同名資料夾"
    os.rename(data_dir / "相片-舊", data_dir / "相片" / "裡面")
    shutil.rmtree(data_dir / "相片")
    [listed] = svc.shares.list()
    assert not listed.active and listed.disabled_reason == MISSING
    [event] = svc.events.query(action="share_disabled")
    assert event["actor"] == "system" and event["detail"]["reason"] == MISSING


def test_file_saved_the_usual_way_still_matches(svc, data_dir):
    """單一檔案只看「那個位置還是一個檔案」：暫存檔＋換名的存檔方式會換掉檔案編號。"""
    share = svc.shares.create(("文件", "報告.docx"), FRIEND, "editor", actor="test")
    temp = data_dir / "文件" / "~報告.tmp"
    temp.write_bytes(b"v2")
    os.replace(temp, data_dir / "文件" / "報告.docx")
    assert check_item(svc.root, ("文件", "報告.docx"), "file", share.item_id) is None
    os.remove(data_dir / "文件" / "報告.docx")
    (data_dir / "文件" / "報告.docx").mkdir()
    assert check_item(svc.root, ("文件", "報告.docx"), "file", share.item_id) == REPLACED, "換成資料夾就不算"


def test_shares_follow_renames_and_moves_through_the_service(svc):
    svc.shares.create(("相片", "2026"), FRIEND, "viewer", actor="test")
    svc.links.create(("相片", "2026", "a.jpg"), expires_at=None, actor="test")
    svc.storage.rename(("相片",), "照片", "test")
    svc.storage.mkdir(("整理",), "test")
    svc.storage.move(("照片",), ("整理",), "test")
    [share] = svc.shares.list()
    [link] = svc.links.list()
    assert share.path == "整理/照片/2026" and share.active
    assert link.path == "整理/照片/2026/a.jpg" and link.usable(svc.clock())


def test_delete_and_restore_through_the_service(svc):
    svc.shares.create(("相片", "2026"), FRIEND, "viewer", actor="test")
    trash_id = svc.storage.delete(("相片",), "test")["trash_id"]
    [share] = svc.shares.list()
    assert not share.active and share.disabled_reason == DELETED
    svc.storage.trash_restore(trash_id, actor="test")
    assert svc.shares.list()[0].active, "救回原本的位置，身分對得上就恢復"


def test_restore_does_not_revive_shares_disabled_for_other_reasons(svc, data_dir):
    share = svc.shares.create(("文件",), FRIEND, "viewer", actor="test")
    (data_dir / "文件" / "報告.docx").unlink()
    (data_dir / "文件").rmdir()
    (data_dir / "文件").mkdir()
    assert not svc.shares.get(share.id).active
    (data_dir / "文件" / "x.txt").write_bytes(b"x")
    trash_id = svc.storage.delete(("文件", "x.txt"), "test")["trash_id"]
    svc.storage.trash_restore(trash_id, actor="test")
    assert svc.shares.get(share.id).disabled_reason == REPLACED


def test_reapply_takes_the_item_now_at_that_path(svc, data_dir):
    share = svc.shares.create(("文件",), FRIEND, "viewer", actor="test")
    (data_dir / "文件" / "報告.docx").unlink()
    (data_dir / "文件").rmdir()
    (data_dir / "文件").mkdir()
    assert not svc.shares.get(share.id).active
    svc.shares.reapply(share.id, actor="admin")
    assert svc.shares.get(share.id).active
    (data_dir / "文件").rmdir()
    with pytest.raises(NotFound):
        svc.shares.reapply(share.id, actor="admin")


# ---------------------------------------------------------------- 分享與連結的資料


def test_sharing_the_same_item_again_updates_the_role(svc, data_dir):
    first = svc.shares.create(("相片",), "Friend@Gmail.com", "viewer", actor="test")
    second = svc.shares.create(("相片",), FRIEND, "editor", actor="test")
    assert first.id == second.id and second.role == "editor" and len(svc.shares.list()) == 1
    (data_dir / "Docs").mkdir()
    upper = svc.shares.create(("Docs",), FRIEND, "viewer", actor="test")
    assert svc.shares.create(("docs",), FRIEND, "editor", actor="test").id == upper.id, "路徑不分大小寫"


def test_share_rules(svc):
    with pytest.raises(ValueError):
        svc.shares.create(("相片",), FRIEND, "owner", actor="test")
    with pytest.raises(ValueError):
        svc.shares.create(("相片",), "not-an-email", "viewer", actor="test")
    with pytest.raises(NotFound):
        svc.shares.create(("沒有",), FRIEND, "viewer", actor="test")


def test_counts_skip_disabled_and_expired(svc, clock):
    svc.shares.create(("相片",), FRIEND, "viewer", actor="test")
    other = svc.shares.create(("相片",), "other@gmail.com", "viewer", actor="test")
    svc.shares.remove(other.id, actor="test")
    soon = svc.links.create(("相片",), expires_at=clock() + dt.timedelta(hours=1), actor="test")
    off = svc.links.create(("相片",), expires_at=None, actor="test")
    svc.links.set_enabled(off.id, False, actor="test")
    assert list(svc.shares.counts_by_path().values()) == [1]
    assert list(svc.links.counts_by_path().values()) == [1]
    clock.advance(hours=2)
    assert svc.links.counts_by_path() == {}
    assert svc.links.by_code(soon.code) is None


def test_link_codes(svc, clock):
    link = svc.links.create(("相片",), expires_at=None, actor="test")
    assert len(link.code) >= 43, "256 位元的隨機碼"
    assert svc.links.by_code(link.code).id == link.id
    assert svc.links.by_code("") is None and svc.links.by_code("x" * 101) is None
    with pytest.raises(BadRequest):
        svc.links.create(("相片",), expires_at=clock() - dt.timedelta(seconds=1), actor="test")


@pytest.mark.parametrize("code", ["guess", "x" * 42, "x" * 44, "x" * 42 + "=", "ads_" + "x" * 43])
def test_link_codes_in_the_wrong_format_never_reach_the_database(svc, monkeypatch, code):
    """連結碼是 secrets.token_urlsafe(32)（43 個 base64url 字元）：不是這個樣子的不查資料庫。"""
    link = svc.links.create(("相片",), expires_at=None, actor="test")
    assert svc.links.by_code(link.code).id == link.id, "真的連結碼照常查得到"

    def refuse():
        raise AssertionError("不該查資料庫")

    monkeypatch.setattr(svc.links.db, "connection", refuse)
    assert svc.links.by_code(code) is None


def test_link_open_time_is_written_at_most_once_a_minute(svc, clock):
    link = svc.links.create(("相片",), expires_at=None, actor="test")
    svc.links.opened(link)
    first = svc.links.get(link.id).last_opened_at
    clock.advance(seconds=30)
    svc.links.opened(svc.links.get(link.id))
    assert svc.links.get(link.id).last_opened_at == first
    clock.advance(seconds=31)
    svc.links.opened(svc.links.get(link.id))
    assert svc.links.get(link.id).last_opened_at != first


# ---------------------------------------------------------------- 授權


def test_owner(svc):
    owner = svc.access.user_principal(OWNER)
    assert owner.kind == "owner" and svc.access.has_any_access(OWNER), "擁有者不需要任何分享"
    grant = svc.access.authorize(owner, "drive", ("相片", "2026"), MANAGE)
    assert grant.segments == ("相片", "2026") and grant.role == "owner"
    with pytest.raises(NoAccess):
        svc.access.authorize(owner, "s1", (), READ)


def test_user_spaces_and_roles(svc):
    folder = svc.shares.create(("相片",), FRIEND, "viewer", actor="test")
    inner = svc.shares.create(("相片", "2026"), FRIEND, "editor", actor="test")
    spaces = svc.access.spaces(friend(svc))
    assert [(space["name"], space["role"]) for space in spaces] == [("相片", "viewer"), ("2026", "editor")]
    grant = svc.access.authorize(friend(svc), f"s{folder.id}", ("2026", "a.jpg"), WRITE)
    assert grant.segments == ("相片", "2026", "a.jpg") and grant.relative == ("2026", "a.jpg")
    assert grant.role == "editor", "同一個位置有好幾筆分享時取最高的"
    with pytest.raises(NoAccess):
        svc.access.authorize(friend(svc), f"s{folder.id}", ("x.txt",), WRITE)
    managed = svc.access.authorize(friend(svc), f"s{inner.id}", ("a.jpg",), MANAGE)
    assert managed.role == "editor", "可以編輯的人也能新增資料夾、改名、搬移"
    with pytest.raises(NoAccess):
        svc.access.authorize(friend(svc), f"s{folder.id}", ("x",), MANAGE)


def test_the_start_of_a_share_cannot_be_deleted_or_written_as_a_file(svc):
    share = svc.shares.create(("相片",), FRIEND, "editor", actor="test")
    with pytest.raises(Forbidden):
        svc.access.authorize(friend(svc), f"s{share.id}", (), DELETE)
    with pytest.raises(BadRequest):
        svc.access.authorize(friend(svc), f"s{share.id}", (), WRITE)


def test_single_file_share_has_nothing_below_it(svc):
    share = svc.shares.create(("文件", "報告.docx"), FRIEND, "editor", actor="test")
    grant = svc.access.authorize(friend(svc), f"s{share.id}", (), WRITE)
    assert grant.kind == "file" and grant.segments == ("文件", "報告.docx")
    with pytest.raises(NoAccess):
        svc.access.authorize(friend(svc), f"s{share.id}", ("x",), READ)


def test_disabled_people_lose_everything(svc):
    share = svc.shares.create(("相片",), FRIEND, "viewer", actor="test")
    svc.people.set_disabled(FRIEND, True)
    assert not svc.access.has_any_access(FRIEND) and svc.access.spaces(friend(svc)) == []
    with pytest.raises(NoAccess):
        svc.access.authorize(friend(svc), f"s{share.id}", (), READ)
    svc.people.set_disabled(FRIEND, False)
    assert svc.access.has_any_access(FRIEND)


def test_public_link_is_read_only_even_if_the_database_says_editor(svc):
    """公開連結只能檢視：就算資料庫裡的 role 是 editor（舊資料、從備份還原），授權時照樣只給讀。"""
    link = svc.links.create(("相片",), expires_at=None, actor="test")
    svc.db.connection().execute("UPDATE links SET role = 'editor', quota_bytes = ? WHERE id = ?", (10**9, link.id))
    link = svc.links.get(link.id)
    assert link.role == "editor" and not link.signed_in
    principal = Principal("link", link=link)
    assert svc.access.authorize(principal, "link", ("2026", "a.jpg"), READ)
    for action in (WRITE, DELETE):
        with pytest.raises(NoAccess):
            svc.access.authorize(principal, "link", ("2026", "a.jpg"), action)


def test_link_principal_reads_only_its_item(svc):
    link = svc.links.create(("相片",), expires_at=None, actor="test")
    principal = Principal("link", link=link)
    assert principal.actor == f"link:{link.id}" and svc.access.spaces(principal) == []
    assert svc.access.authorize(principal, "link", ("2026", "a.jpg"), READ).segments == ("相片", "2026", "a.jpg")
    for action in (WRITE, DELETE, MANAGE):
        with pytest.raises(NoAccess):
            svc.access.authorize(principal, "link", ("2026", "a.jpg"), action)
    with pytest.raises(NoAccess):
        svc.access.authorize(principal, "drive", (), READ)
