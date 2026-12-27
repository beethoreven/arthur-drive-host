"""網頁的打包下載：413 不做事、409 同時只一個、zip 的 UTF-8 旗標與相對路徑、ZIP64、暫存清理、紀錄一筆。"""

from __future__ import annotations

import io
import os
import zipfile
from urllib.parse import quote

import pytest

from arthur_drive_host import archives as archives_module
from arthur_drive_host.core import rules
from test_api_web import FRIEND, OWNER, configured, events, login, share, web  # noqa: F401  (fixtures)


@pytest.fixture
def folder(data_dir):
    base = data_dir / "旅行"
    (base / "日本" / "空的").mkdir(parents=True)
    (base / "日本" / "京都.txt").write_text("寺廟" * 100, encoding="utf-8")
    (base / "相片.jpg").write_bytes(b"\xff\xd8jpeg" * 50)
    (base / "不要.txt").write_text("skip")
    return base


@pytest.fixture
def sync(configured, monkeypatch):
    """打包直接在請求裡做完（不開執行緒），測試好判斷。"""
    configured.archives._start_thread = False
    return configured


def start(web, headers, base, names, space="drive"):
    return web.post(f"/web/v1/spaces/{space}/archives", json={"base": base, "names": names}, headers=headers)


def fetch(web, headers, archive_id):
    ticket = web.post(f"/web/v1/archives/{archive_id}/ticket", headers=headers)
    assert ticket.status_code == 200, ticket.json
    return web.get(ticket.json["url"])


def test_pack_download_and_check_the_zip(web, sync, folder):
    headers = login(web, OWNER)
    reply = start(web, headers, "旅行", ["日本", "相片.jpg"])
    assert reply.status_code == 202
    archive_id = reply.json["id"]
    status = web.get(f"/web/v1/archives/{archive_id}", headers=headers).json
    assert status["state"] == "ready" and status["done"] == status["total"]
    download = fetch(web, headers, archive_id)
    assert download.status_code == 200 and download.mimetype == "application/zip"
    assert "filename*=UTF-8''%E6%97%85%E8%A1%8C.zip" in download.headers["Content-Disposition"]
    with zipfile.ZipFile(io.BytesIO(download.data)) as zf:
        names = sorted(zf.namelist())
        assert names == ["日本/京都.txt", "日本/空的/", "相片.jpg"]
        info = {item.filename: item for item in zf.infolist()}
        assert info["日本/京都.txt"].flag_bits & 0x800, "中文檔名要有 UTF-8 旗標"
        assert info["相片.jpg"].compress_type == zipfile.ZIP_STORED
        assert info["日本/京都.txt"].compress_type == zipfile.ZIP_DEFLATED
        assert zf.read("日本/京都.txt").decode("utf-8") == "寺廟" * 100
    download.close()  # 伺服器送完會關閉回應；測試用戶端要自己關
    logged = events(sync, "download_archive")
    assert len(logged) == 1 and logged[0]["path"] == "旅行"
    assert logged[0]["detail"]["count"] == 2 and logged[0]["detail"]["size"] == status["total"]
    assert os.listdir(sync.archives.directory) == [], "下載完就刪掉暫存"
    assert sync.storage._scratch == 0, "預留的硬碟空間放掉了"
    assert web.get(f"/web/v1/archives/{archive_id}", headers=headers).json["state"] == "taken"


@pytest.mark.parametrize(
    ("base", "names", "expected"),
    [
        ("旅行", ["日本"], "日本.zip"),  # 只有一個資料夾：用它自己的名稱
        ("", ["旅行"], "旅行.zip"),
        ("旅行", ["日本", "相片.jpg"], "旅行.zip"),  # 好幾個：用所在資料夾的名稱
        ("旅行", ["相片.jpg"], "旅行.zip"),
        ("", ["旅行", "文件"], "阿舍雲.zip"),
    ],
)
def test_archive_names(web, sync, folder, base, names, expected):
    """換票時回的 name 就是存下來的檔名：畫面照它說，兩邊才會一樣。"""
    (folder.parent / "文件").mkdir()
    headers = login(web, OWNER)
    archive_id = start(web, headers, base, names).json["id"]
    ticket = web.post(f"/web/v1/archives/{archive_id}/ticket", headers=headers).json
    assert ticket["name"] == expected
    assert f"UTF-8''{quote(expected)}" in web.get(ticket["url"], buffered=True).headers["Content-Disposition"]


def test_too_large_is_refused_before_anything_happens(web, sync, folder):
    headers = login(web, OWNER)
    original = sync.archives._limit_bytes
    sync.archives._limit_bytes = lambda: 100
    try:
        reply = start(web, headers, "旅行", ["日本", "相片.jpg"])
    finally:
        sync.archives._limit_bytes = original
    assert reply.status_code == 413 and reply.json["error"] == "archive_too_large"
    assert reply.json["limit"] == 100 and reply.json["size"] > 100
    assert not os.path.exists(sync.archives.directory) or os.listdir(sync.archives.directory) == []
    assert sync.storage._scratch == 0


def test_one_archive_at_a_time_per_person(web, configured, folder, monkeypatch):
    configured.archives._start_thread = False
    monkeypatch.setattr(configured.archives, "_build", lambda archive, files: None)  # 一直停在打包中
    headers = login(web, OWNER)
    assert start(web, headers, "旅行", ["日本"]).status_code == 202
    busy = start(web, headers, "旅行", ["相片.jpg"])
    assert busy.status_code == 409 and busy.json["error"] == "archive_busy"


def test_disk_full_is_reported_like_uploads(web, sync, folder, disk):
    headers = login(web, OWNER)
    disk.free = sync.settings.min_free_disk_bytes + 10
    reply = start(web, headers, "旅行", ["日本", "相片.jpg"])
    assert reply.status_code == 507 and reply.json["error"] == "disk_full"


def test_only_the_starter_sees_and_downloads_it(web, sync, folder):
    space = share(sync, "旅行")
    friend = login(web, FRIEND)
    owner = login(web, OWNER)
    archive_id = start(web, owner, "旅行", ["日本"]).json["id"]
    assert web.get(f"/web/v1/archives/{archive_id}", headers=friend).status_code == 404
    assert web.post(f"/web/v1/archives/{archive_id}/ticket", headers=friend).status_code == 404
    mine = start(web, friend, "", ["日本"], space=space)
    assert mine.status_code == 202
    assert fetch(web, friend, mine.json["id"]).status_code == 200


def test_bad_names_are_refused(web, sync, folder):
    headers = login(web, OWNER)
    assert start(web, headers, "旅行", []).status_code == 400
    assert start(web, headers, "旅行", ["../x"]).status_code == 400
    assert start(web, headers, "旅行", ["不存在"]).status_code == 404
    assert start(web, headers, "", [".arthur-drive"]).status_code in (400, 403)
    assert start(web, headers, "旅行/相片.jpg", ["x"]).status_code == 409


def test_unclaimed_archive_expires_and_tmp_cleanup_keeps_active_ones(web, sync, folder, monkeypatch):
    headers = login(web, OWNER)
    archive_id = start(web, headers, "旅行", ["日本"]).json["id"]
    archive = sync.archives.get(archive_id, f"user:{OWNER}")
    assert sync.storage.cleanup_tmp() == 0 and os.path.exists(archive.path), "做好還沒拿的不被清暫存刪掉"
    leftover = os.path.join(sync.archives.directory, "old.zip")
    open(leftover, "wb").close()
    assert sync.storage.cleanup_tmp() == 1 and not os.path.exists(leftover), "上次留下的會清掉"
    now = archives_module.time.monotonic() + archives_module.READY_TTL + 10
    monkeypatch.setattr(sync.archives, "_monotonic", lambda: now)
    assert sync.archives.purge() == 1 and not os.path.exists(archive.path)
    assert web.post(f"/web/v1/archives/{archive_id}/ticket", headers=headers).status_code == 409


def test_a_person_keeps_at_most_two_unclaimed_archives(web, sync, folder):
    """一個接一個打包、都不拿：只留最新的兩個，更舊的刪掉、還回預留的空間（tells_check 2026-12-18）。"""
    headers = login(web, OWNER)
    ids = [start(web, headers, "旅行", ["日本"]).json["id"] for _ in range(5)]
    owner = f"user:{OWNER}"
    states = [sync.archives.get(archive_id, owner).state for archive_id in ids]
    assert states == ["expired", "expired", "expired", "ready", "ready"]
    zips = [name for name in os.listdir(sync.archives.directory) if name.endswith(".zip")]
    assert len(zips) == archives_module.READY_PER_OWNER, "硬碟上只留兩個"
    assert sync.storage._scratch == 2 * sync.archives.get(ids[-1], owner).total, "刪掉的還回預留的空間"
    assert web.post(f"/web/v1/archives/{ids[0]}/ticket", headers=headers).status_code == 409, "被刪掉的拿不到"
    assert web.post(f"/web/v1/archives/{ids[-1]}/ticket", headers=headers).status_code == 200


def test_zip64_for_big_entries(tmp_path):
    """超過 4 GB 的檔案要用 ZIP64：用稀疏檔測寫出來的 zip 讀得回來（不真的寫 4 GB）。"""
    pytest.importorskip("zipfile")
    path = tmp_path / "out.zip"
    with zipfile.ZipFile(path, "w", allowZip64=True) as zf:
        info = zipfile.ZipInfo("大.bin")
        with zf.open(info, "w", force_zip64=True) as target:
            target.write(b"x" * 10)
    with zipfile.ZipFile(path) as zf:
        assert zf.read("大.bin") == b"x" * 10


def test_archive_limit_setting(configured):
    assert configured.settings.archive_limit_bytes == 2 * rules.GB
    assert rules.SETTING_NAMES["archive_limit_gb"] == "網頁打包下載的上限（GB，壓縮前）"
    with pytest.raises(ValueError):
        rules.validate_setting_int("archive_limit_gb", 101)


def test_refused_range_still_frees_the_archive(web, sync, folder):
    headers = login(web, OWNER)
    archive_id = start(web, headers, "旅行", ["日本"]).json["id"]
    ticket = web.post(f"/web/v1/archives/{archive_id}/ticket", headers=headers).json
    reply = web.get(ticket["url"], headers={"Range": "bytes=999999999-"})
    assert reply.status_code == 416
    assert os.listdir(sync.archives.directory) == [] and sync.storage._scratch == 0


def test_only_a_few_archives_are_built_at_once_for_other_people(web, configured, folder, monkeypatch):
    """打包很吃這台電腦：擁有者以外的人加起來同時只有幾個；擁有者不受影響。"""
    configured.archives._start_thread = False
    monkeypatch.setattr(configured.archives, "_build", lambda archive, files: None)  # 一直停在打包中
    people = [f"friend{n}@gmail.com" for n in range(archives_module.MAX_BUILDING + 1)]
    space = [share(configured, "旅行", email=email) for email in people][0]  # 同一個項目的分享是同一個空間
    replies = [start(web, login(web, email), "", ["日本"], space=space) for email in people]
    assert [reply.status_code for reply in replies] == [202] * archives_module.MAX_BUILDING + [503]
    assert replies[-1].json["error"] == "busy" and replies[-1].headers["Retry-After"]
    assert start(web, login(web, OWNER), "旅行", ["日本"]).status_code == 202


def test_too_many_files_are_refused_and_the_next_try_works(web, sync, folder, monkeypatch):
    headers = login(web, OWNER)
    monkeypatch.setattr(archives_module, "MAX_FILES", 1)
    reply = start(web, headers, "旅行", ["日本", "相片.jpg"])
    assert reply.status_code == 413 and reply.json["error"] == "archive_too_large" and "太多" in reply.json["message"]
    assert sync.storage._scratch == 0
    monkeypatch.undo()
    assert start(web, headers, "旅行", ["日本", "相片.jpg"]).status_code == 202, "沒開成的不會一直算在「正在打包」"


def test_walking_the_folders_has_a_time_limit(web, sync, folder, monkeypatch):
    headers = login(web, OWNER)
    clock = iter(range(0, 10_000, 10))
    monkeypatch.setattr(sync.archives, "_monotonic", lambda: float(next(clock)))
    reply = start(web, headers, "旅行", ["日本", "相片.jpg"])
    assert reply.status_code == 413 and "太多" in reply.json["message"]
