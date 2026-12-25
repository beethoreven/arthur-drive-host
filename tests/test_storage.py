"""存檔、垃圾桶、空間上限。用臨時的雲端資料夾與資料庫，時鐘與硬碟剩餘空間是假的。"""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import logging
import os
import re
import shutil
import stat
import threading

import pytest

from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import PathError, split_path
from arthur_drive_host.storage import (
    Busy,
    ChecksumMismatch,
    Conflict,
    DiskFull,
    Exists,
    Forbidden,
    Incomplete,
    NotFound,
    Listener,
    QuotaExceeded,
)

GB = rules.GB
ITEM = rules.item_cost()
"""一個很小的檔案或一個資料夾在用量裡算多少。"""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def put(storage, path: str, data: bytes, *, actor: str = "test", digest: str | None = None) -> dict:
    with storage.begin_upload(split_path(path), len(data), digest or sha(data), actor) as upload:
        upload.write(data)
        return upload.commit()


def trash_content(root, item: dict) -> bytes:
    slot = os.path.join(root.trash_dir, item["id"])
    (name,) = os.listdir(slot)
    with open(os.path.join(slot, name), "rb") as handle:
        return handle.read()


def assert_no_leftovers(storage):
    assert os.listdir(storage.root.tmp_dir) == [], "暫存區不應該留下任何東西"
    assert storage.usage_report()["reserved"] == 0, "預留的空間要還回去"


# ---------------------------------------------------------------- 上傳


def test_upload_creates_file_and_parent_dirs(storage, data_dir, settings):
    result = put(storage, "a/b/c.txt", b"hello")
    assert result["state"] == "created" and result["sha256"] == sha(b"hello")
    assert (data_dir / "a" / "b" / "c.txt").read_bytes() == b"hello"
    assert settings.usage_bytes == 3 * ITEM, "檔案與順便建的兩層資料夾，每個至少算一個叢集"
    assert_no_leftovers(storage)


def test_same_content_is_unchanged(storage, settings):
    put(storage, "x.txt", b"same")
    assert storage.precheck(("x.txt",), 4, sha(b"same")) == "identical", "內容相同，不用再傳"
    assert put(storage, "x.txt", b"same")["state"] == "unchanged"
    assert settings.usage_bytes == ITEM
    assert storage.trash_list() == [], "內容沒變就不進垃圾桶"


def test_overwrite_moves_old_version_to_trash(storage, root, data_dir, settings):
    old, new = b"1" * 5000, b"2" * 8000
    put(storage, "doc.txt", old)
    result = put(storage, "doc.txt", new)
    assert result["state"] == "replaced" and result["trash_id"]
    assert (data_dir / "doc.txt").read_bytes() == new
    (item,) = storage.trash_list()
    assert item["reason"] == "overwrite" and item["original_path"] == "doc.txt" and item["size"] == 5000
    assert trash_content(root, item) == old
    assert settings.usage_bytes == 5000 + 8000, "舊版在垃圾桶裡，也算在用量裡"


def test_overwrite_falls_back_when_hard_link_fails(storage, root, data_dir, monkeypatch):
    put(storage, "doc.txt", b"v1")

    def no_link(*_args, **_kwargs):
        raise OSError("這個磁碟不支援硬連結")

    monkeypatch.setattr(os, "link", no_link)
    assert put(storage, "doc.txt", b"v2")["state"] == "replaced"
    assert (data_dir / "doc.txt").read_bytes() == b"v2"
    (item,) = storage.trash_list()
    assert trash_content(root, item) == b"v1"


def test_checksum_mismatch_stores_nothing(storage, data_dir, settings):
    with pytest.raises(ChecksumMismatch):
        put(storage, "bad.txt", b"content", digest=sha(b"other"))
    assert not (data_dir / "bad.txt").exists()
    assert settings.usage_bytes == 0
    assert_no_leftovers(storage)


def test_short_upload_is_incomplete(storage, data_dir):
    with pytest.raises(Incomplete):
        with storage.begin_upload(("short.txt",), 10, None, "test") as upload:
            upload.write(b"12345")
            upload.commit()
    assert not (data_dir / "short.txt").exists()
    assert_no_leftovers(storage)


def test_extra_bytes_are_rejected(storage, data_dir):
    with pytest.raises(Incomplete):
        with storage.begin_upload(("long.txt",), 3, None, "test") as upload:
            upload.write(b"12345")
    assert not (data_dir / "long.txt").exists()
    assert_no_leftovers(storage)


def test_disconnect_midway_leaves_no_trace(storage, data_dir):
    with pytest.raises(ConnectionError):
        with storage.begin_upload(("half.bin",), 100, None, "test") as upload:
            upload.write(b"x" * 50)
            raise ConnectionError("用戶端斷線")
    assert not (data_dir / "half.bin").exists(), "正式位置不能出現半個檔案"
    assert_no_leftovers(storage)


def test_upload_refuses_internal_dir(storage):
    with pytest.raises(PathError) as caught:
        storage.begin_upload((".arthur-drive", "trash", "x"), 1, None, "test")
    assert caught.value.code == "forbidden"


def test_upload_onto_directory_or_under_file_is_conflict(storage, data_dir):
    (data_dir / "folder").mkdir()
    with pytest.raises(Conflict):
        storage.begin_upload(("folder",), 1, None, "test")
    (data_dir / "file.txt").write_bytes(b"x")
    with pytest.raises(PathError) as caught:
        storage.begin_upload(("file.txt", "inner.txt"), 1, None, "test")
    assert caught.value.code == "conflict"


def test_file_placed_directly_before_commit_goes_to_trash(storage, root, data_dir):
    with storage.begin_upload(("race.txt",), 3, sha(b"new"), "test") as upload:
        upload.write(b"new")
        (data_dir / "race.txt").write_bytes(b"from explorer")
        result = upload.commit()
    assert result["state"] == "replaced"
    assert (data_dir / "race.txt").read_bytes() == b"new"
    (item,) = storage.trash_list()
    assert trash_content(root, item) == b"from explorer", "被蓋掉的那份要救得回來"


def windows_rename(real_rename, source, destination):
    """os.rename 照 Windows 的語意：目標已經存在就丟 FileExistsError，不蓋掉。

    storage 靠這個語意發現「上傳期間有人用檔案總管放了同名的檔案」（正式的服務只跑在 Windows 上）；
    macOS／Linux 的 os.rename 會直接蓋掉，所以測試在每個系統上都用 Windows 的語意，測的是 storage 收到
    FileExistsError 之後怎麼處理。
    """
    if os.path.exists(destination):
        raise FileExistsError(errno.EEXIST, "目標已經存在", destination)
    return real_rename(source, destination)


def test_file_appearing_during_rename_goes_to_trash(storage, root, data_dir, monkeypatch):
    real_rename = os.rename
    target = os.path.join(root.path, "race.txt")

    def racing_rename(src, dst):
        if dst == target and not os.path.exists(target):
            with open(target, "wb") as handle:
                handle.write(b"from explorer")
        return windows_rename(real_rename, src, dst)

    monkeypatch.setattr(os, "rename", racing_rename)
    result = put(storage, "race.txt", b"new")
    assert result["state"] == "replaced"
    assert (data_dir / "race.txt").read_bytes() == b"new"
    (item,) = storage.trash_list()
    assert trash_content(root, item) == b"from explorer"


def test_concurrent_uploads_to_same_path(storage, data_dir, settings):
    first, second = b"a" * 5000, b"b" * 8000
    errors: list[BaseException] = []

    def upload(data):
        try:
            put(storage, "same.bin", data)
        except BaseException as exc:  # 交給主執行緒判斷
            errors.append(exc)

    threads = [threading.Thread(target=upload, args=(data,)) for data in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert (data_dir / "same.bin").read_bytes() in (first, second)
    assert len(storage.trash_list()) == 1, "先完成的那份被後完成的蓋掉，進垃圾桶"
    assert settings.usage_bytes == len(first) + len(second)


# ---------------------------------------------------------------- 下載中的檔案


@pytest.mark.windows
def test_overwrite_while_reader_is_open(storage, root, data_dir):
    old = b"old!" * 100_000
    put(storage, "movie.bin", old)
    reader = storage.open_read(storage.resolve(("movie.bin",)))
    try:
        head = reader.read(10)
        result = put(storage, "movie.bin", b"new!" * 1000)
        assert result["state"] == "replaced", "下載中的檔案不能擋住覆蓋"
        rest = reader.read()
    finally:
        reader.close()
    assert head + rest == old, "已經開始的下載要拿到完整的舊版"
    assert (data_dir / "movie.bin").read_bytes() == b"new!" * 1000


@pytest.mark.windows
def test_overwrite_while_reader_is_open_without_posix_rename(storage, data_dir, monkeypatch):
    def unsupported(*_args):
        raise OSError("這個磁碟不支援 POSIX 語意的改名")

    monkeypatch.setattr("arthur_drive_host.storage._replace_posix", unsupported)
    old = b"old!" * 100_000
    put(storage, "movie.bin", old)
    reader = storage.open_read(storage.resolve(("movie.bin",)))
    try:
        head = reader.read(10)
        assert put(storage, "movie.bin", b"new")["state"] == "replaced", "退回「先搬走舊檔」也要成功"
        rest = reader.read()
    finally:
        reader.close()
    assert head + rest == old
    assert (data_dir / "movie.bin").read_bytes() == b"new"


@pytest.mark.windows
def test_delete_while_reader_is_open(storage, data_dir):
    put(storage, "movie.bin", b"data" * 1000)
    reader = storage.open_read(storage.resolve(("movie.bin",)))
    try:
        storage.delete(("movie.bin",), "test")
        assert reader.read() == b"data" * 1000
    finally:
        reader.close()
    assert not (data_dir / "movie.bin").exists()


# ---------------------------------------------------------------- 空間上限


def test_quota_rejects_before_reading_content(storage, settings):
    settings.quota_gb = 100
    settings.add_usage(100 * GB - 10_000)
    with pytest.raises(QuotaExceeded) as caught:
        storage.precheck(("big.bin",), 10_001, None)
    assert "空間已滿" in caught.value.message
    with pytest.raises(QuotaExceeded):
        storage.begin_upload(("big.bin",), 10_001, None, "test")
    storage.begin_upload(("fits.bin",), 10_000, None, "test").abort()
    with pytest.raises(QuotaExceeded):
        storage.begin_upload(("新的", "fits.bin"), 10_000, None, "test")  # 順便要建的資料夾也要放得下
    assert_no_leftovers(storage)


def test_quota_counts_uploads_in_progress(storage, settings):
    settings.quota_gb = 100
    settings.add_usage(100 * GB - 10_000)
    first = storage.begin_upload(("one.bin",), 6000, None, "test")
    with pytest.raises(QuotaExceeded):
        storage.begin_upload(("two.bin",), 6000, None, "test")
    first.abort()
    storage.begin_upload(("two.bin",), 6000, None, "test").abort()
    assert_no_leftovers(storage)


def test_disk_nearly_full_is_rejected(storage, disk):
    disk.free = rules.MIN_FREE_DISK_BYTES + 5
    with pytest.raises(DiskFull):
        storage.begin_upload(("x.bin",), 6, None, "test")


def test_quota_setting_range(settings):
    for bad in (99, 1001):
        with pytest.raises(ValueError):
            settings.quota_gb = bad
    settings.quota_gb = 1000
    assert settings.quota_bytes == 1000 * GB


def test_over_quota_is_flagged_and_nothing_is_removed(storage, settings, data_dir, clock):
    (data_dir / "direct.bin").write_bytes(b"x" * 100)
    settings.quota_gb = 100
    settings.set_usage(150 * GB, clock())  # 等同你用檔案總管放進 150 GB
    report = storage.usage_report()
    assert report["over_quota"], "超過上限要標出來"
    with pytest.raises(QuotaExceeded):
        storage.precheck(("new.bin",), 1, None)
    assert (data_dir / "direct.bin").exists(), "超過上限不能自動刪任何東西"
    assert storage.trash_list() == []


def test_files_placed_directly_are_visible_and_counted_after_scan(storage, root, data_dir, settings):
    (data_dir / "direct.bin").write_bytes(b"x" * 10_000)
    (data_dir / "photos").mkdir()
    (data_dir / "photos" / "p.jpg").write_bytes(b"y" * 500)
    names = [entry["name"] for entry in storage.list_dir(storage.resolve(()))]
    assert names == ["photos", "direct.bin"], "不用任何步驟就列得出來，資料夾排前面"
    with storage.open_read(storage.resolve(("direct.bin",))) as handle:
        assert handle.read() == b"x" * 10_000
    assert settings.usage_bytes == 0, "還沒重新計算前，計數器不知道直接放進來的檔案"

    with open(os.path.join(root.tmp_dir, "leftover.part"), "wb") as handle:
        handle.write(b"z" * 300)  # 暫存區不算
    put(storage, "via-drive.txt", b"abc")
    storage.delete(("via-drive.txt",), "test")  # 垃圾桶要算
    assert storage.scan_usage() == 10_000 + 3 * ITEM, "photos、p.jpg 與垃圾桶裡的那一個各算一個叢集"
    assert settings.usage_bytes == 10_000 + 3 * ITEM
    assert storage.usage_report()["scanned_at"] is not None


def test_scan_logs_file_count_and_duration(storage, data_dir, caplog):
    """資料夾很大時掃一次要多久，看服務紀錄就知道。"""
    (data_dir / "a.bin").write_bytes(b"x" * 10)
    (data_dir / "d").mkdir()
    (data_dir / "d" / "b.bin").write_bytes(b"y" * 5)
    with caplog.at_level(logging.INFO, logger="arthur_drive_host.storage"):
        storage.scan_usage()
    assert re.search(r"用量掃描完成：2 個檔案，12\.0 KB，花了 \d+\.\d 秒", caplog.text), caplog.text


def test_uploads_during_a_scan_are_not_overwritten_by_its_result(storage, data_dir, settings, monkeypatch):
    """掃描要整個走過資料夾，期間經過阿舍雲的上傳不能被掃完的結果蓋掉（不然用量少算，上限就擋不住）。"""
    from arthur_drive_host import storage as storage_module

    (data_dir / "a.bin").write_bytes(b"x" * 10)
    real = storage_module.tree_stats

    def slow_scan(*args, **kwargs):
        result = real(*args, **kwargs)
        put(storage, "during.txt", b"12345")  # 掃描已經走過、還沒寫回之前存進來的
        return result

    monkeypatch.setattr(storage_module, "tree_stats", slow_scan)
    storage.scan_usage()
    assert settings.usage_bytes == 2 * ITEM
    monkeypatch.setattr(storage_module, "tree_stats", real)
    put(storage, "after.txt", b"123")
    assert settings.usage_bytes == 3 * ITEM, "掃描結束之後的增減照常加上去"


# ---------------------------------------------------------------- 刪除與垃圾桶


def test_delete_file_and_restore(storage, data_dir, settings):
    put(storage, "x/y.txt", b"keep me")
    result = storage.delete(("x", "y.txt"), "test")
    assert result["kind"] == "file" and result["size"] == 7
    assert not (data_dir / "x" / "y.txt").exists()
    (item,) = storage.trash_list()
    assert item["reason"] == "delete" and item["deleted_by"] == "test"
    assert settings.usage_bytes == 2 * ITEM, "刪除只是搬進垃圾桶，用量不變（資料夾 x 還在）"

    restored = storage.trash_restore(item["id"], actor="test")
    assert restored["path"] == "x/y.txt"
    assert (data_dir / "x" / "y.txt").read_bytes() == b"keep me"
    assert storage.trash_list() == []


def test_delete_directory_records_tree_size(storage):
    put(storage, "d/a.txt", b"abc")
    put(storage, "d/sub/b.txt", b"defg")
    result = storage.delete(("d",), "test")
    assert result["kind"] == "dir" and result["size"] == 7
    (item,) = storage.trash_list()
    assert item["size"] == 7 and item["kind"] == "dir"


def test_delete_errors(storage):
    with pytest.raises(Forbidden):
        storage.delete((), "test")
    with pytest.raises(NotFound):
        storage.delete(("missing.txt",), "test")


def test_restore_conflict_and_alternate_location(storage, data_dir):
    put(storage, "a.txt", b"v1")
    storage.delete(("a.txt",), "test")
    put(storage, "a.txt", b"v2")
    (item,) = storage.trash_list()
    with pytest.raises(Exists):
        storage.trash_restore(item["id"], actor="test")
    assert storage.trash_list() == [item], "救不回來時垃圾桶裡的那一項不動"
    storage.trash_restore(item["id"], ("a (old).txt",), actor="test")
    assert (data_dir / "a (old).txt").read_bytes() == b"v1"
    assert (data_dir / "a.txt").read_bytes() == b"v2"


def test_trash_is_kept_forever_by_default(storage, settings, clock):
    """預設 0 天＝不自動清：擁有者自己清。仍然算進用量。"""
    assert settings.trash_retention is None
    put(storage, "f.bin", b"x" * 10)
    storage.delete(("f.bin",), "test")
    clock.advance(days=3650)
    assert storage.trash_purge_expired() == 0
    assert len(storage.trash_list()) == 1 and settings.usage_bytes == ITEM


def test_trash_purges_after_retention(storage, root, settings, clock):
    settings.set_int("trash_retention_days", 30)
    put(storage, "f.bin", b"x" * 10)
    storage.delete(("f.bin",), "test")
    clock.advance(days=29)
    assert storage.trash_purge_expired() == 0
    clock.advance(days=2)
    assert storage.trash_purge_expired() == 1
    assert storage.trash_list() == []
    assert os.listdir(root.trash_dir) == []
    assert settings.usage_bytes == 0


def test_trash_empty(storage, settings):
    put(storage, "a.txt", b"aa")
    put(storage, "b.txt", b"bbb")
    storage.delete(("a.txt",), "test")
    storage.delete(("b.txt",), "test")
    assert storage.trash_empty(actor="test") == 2
    assert settings.usage_bytes == 0


def test_trash_item_removed_by_both_sides_is_subtracted_once(storage, settings):
    """你清空垃圾桶時，維護工作剛好在清過期的：兩邊都列到同一筆，用量只能扣一次。"""
    put(storage, "keep.txt", b"12345")
    put(storage, "a.txt", b"aa")
    storage.delete(("a.txt",), "test")
    stale = storage.db.connection().execute("SELECT id FROM trash").fetchone()["id"]  # 另一邊也列到這一筆
    assert storage.trash_empty(actor="test") == 1
    assert storage._remove_trash_item(stale) is False, "另一邊晚一步：這一筆已經被清掉了"
    assert settings.usage_bytes == ITEM, "只扣一次"


def test_restore_and_purge_of_the_same_item_do_not_both_happen(storage, data_dir, monkeypatch):
    """救回與清除同一項時用垃圾桶項目的編號互相鎖住：救回拿到鎖之後，清除只能等它做完、再發現已經沒有這一項。"""
    put(storage, "a.txt", b"aa")
    trash_id = storage.delete(("a.txt",), "test")["trash_id"]
    inside, release = threading.Event(), threading.Event()
    original = storage._ensure_parent_dirs

    def slow_parents(segments):
        inside.set()
        release.wait(5)
        return original(segments)

    monkeypatch.setattr(storage, "_ensure_parent_dirs", slow_parents)
    restored: list[dict] = []
    worker = threading.Thread(target=lambda: restored.append(storage.trash_restore(trash_id, actor="test")))
    worker.start()
    assert inside.wait(5), "救回已經拿到鎖、正在搬"
    purged: list[bool] = []
    purger = threading.Thread(target=lambda: purged.append(storage._remove_trash_item(trash_id)))
    purger.start()
    purger.join(0.3)
    assert purger.is_alive(), "清除要等救回做完"
    release.set()
    worker.join(5)
    purger.join(5)
    assert restored and (data_dir / "a.txt").read_bytes() == b"aa"
    assert purged == [False], "救回之後就沒有這一項可以清了"


def test_trash_removes_read_only_files(storage, root, data_dir):
    put(storage, "ro.txt", b"x")
    os.chmod(data_dir / "ro.txt", stat.S_IREAD)
    storage.delete(("ro.txt",), "test")
    assert storage.trash_empty(actor="test") == 1, "唯讀檔也要清得掉"
    assert os.listdir(root.trash_dir) == []


def test_reconcile_drops_rows_whose_items_are_gone(storage, root, clock):
    put(storage, "gone.txt", b"x")
    storage.delete(("gone.txt",), "test")
    (item,) = storage.trash_list()
    shutil.rmtree(os.path.join(root.trash_dir, item["id"]))  # 你直接在檔案總管刪掉
    storage.reconcile_trash()
    assert len(storage.trash_list()) == 1, "剛刪除的可能還在進行中，先不處理"
    clock.advance(minutes=11)
    storage.reconcile_trash()
    assert storage.trash_list() == []


def test_reconcile_removes_empty_orphan_slots(storage, root, clock):
    os.mkdir(os.path.join(root.trash_dir, "orphan"))
    # 資料夾的建立時間是真的時間，假時鐘要撥到它之後，不然測試結果會隨當天的時刻改變。
    clock.now = dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=1)
    storage.reconcile_trash(grace=dt.timedelta(0))
    assert os.listdir(root.trash_dir) == []


# ---------------------------------------------------------------- 維護


def test_cleanup_tmp_keeps_active_uploads(storage, root, data_dir):
    with open(os.path.join(root.tmp_dir, "old.part"), "wb") as handle:
        handle.write(b"left from a crash")
    with storage.begin_upload(("live.txt",), 4, sha(b"live"), "test") as upload:
        upload.write(b"li")
        assert storage.cleanup_tmp() == 1, "只清上次留下的"
        upload.write(b"ve")
        upload.commit()
    assert (data_dir / "live.txt").read_bytes() == b"live"


def test_run_maintenance(storage, root, clock, settings):
    settings.set_int("trash_retention_days", 30)
    put(storage, "old.txt", b"x" * 10)
    put(storage, "keep.txt", b"y" * 20)
    storage.delete(("old.txt",), "test")
    with open(os.path.join(root.tmp_dir, "old.part"), "wb") as handle:
        handle.write(b"leftover")
    clock.advance(days=31)
    summary = storage.run_maintenance()
    assert summary["tmp_removed"] == 1 and summary["trash_purged"] == 1
    assert summary["usage_bytes"] == ITEM and settings.usage_bytes == ITEM


def test_hash_cache_notices_changes_made_directly(storage, data_dir):
    put(storage, "f.txt", b"aaa")
    path = data_dir / "f.txt"
    path.write_bytes(b"bbb")
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert storage.precheck(("f.txt",), 3, sha(b"aaa")) == "upload", "你用檔案總管改過，內容就不再相同"


def test_events_are_recorded(storage, events):
    put(storage, "e.txt", b"x")
    storage.delete(("e.txt",), "someone")
    actions = [(event["action"], event["actor"], event["path"]) for event in events.recent()]
    assert actions == [("delete", "someone", "e.txt"), ("upload", "test", "e.txt")]


# ---------------------------------------------------------------- 清單


def test_list_dir_hides_internal_and_unaddressable_names(storage, root, data_dir, tmp_path):
    (data_dir / "normal.txt").write_bytes(b"x")
    (data_dir / "B folder").mkdir()
    (data_dir / "a folder").mkdir()
    hidden: list[str] = []
    if os.name == "nt":
        import _winapi

        outside = tmp_path / "outside"
        outside.mkdir()
        _winapi.CreateJunction(str(outside), str(data_dir / "link"))
        # 只有不經正規化的長路徑寫法建得出來（一般寫法會吃掉結尾的句點），阿舍雲定址不到
        with open("\\\\?\\" + os.path.join(root.path, "bad."), "wb") as handle:
            handle.write(b"x")
        hidden = ["link", "bad."]
    names = [entry["name"] for entry in storage.list_dir(storage.resolve(()))]
    assert names == ["a folder", "B folder", "normal.txt"]
    for name in [".arthur-drive", *hidden]:
        assert name not in names


def test_list_dir_errors(storage, data_dir):
    with pytest.raises(NotFound):
        storage.list_dir(storage.resolve(("missing",)))
    (data_dir / "f.txt").write_bytes(b"x")
    with pytest.raises(Conflict):
        storage.list_dir(storage.resolve(("f.txt",)))
    with pytest.raises(Conflict):
        storage.open_read(storage.resolve(()))


@pytest.mark.windows
def test_internal_dir_is_hidden(root, storage):
    attributes = os.stat(root.internal).st_file_attributes
    assert attributes & stat.FILE_ATTRIBUTE_HIDDEN, ".arthur-drive 在檔案總管裡要是隱藏的"


def test_busy_maps_to_retry_later():
    error = Busy("檔案正在被其他程式使用")
    assert error.status == 503 and error.retry_after == 30


# ---------------------------------------------------------------- 網頁與阿舍雲管理的上傳選項、整理


def test_upload_without_overwrite_refuses_existing_file(storage, data_dir):
    put(storage, "a.txt", b"v1")
    with pytest.raises(Exists):
        storage.begin_upload(("a.txt",), 2, None, "test", overwrite=False)
    assert (data_dir / "a.txt").read_bytes() == b"v1"
    assert_no_leftovers(storage)


def test_upload_without_make_parents_needs_the_folder(storage, data_dir):
    with pytest.raises(NotFound):
        storage.begin_upload(("new", "a.txt"), 1, None, "test", make_parents=False)
    assert not (data_dir / "new").exists(), "被分享的人不能順便建資料夾"
    (data_dir / "shared").mkdir()
    with storage.begin_upload(("shared", "a.txt"), 1, None, "test", make_parents=False) as upload:
        upload.write(b"x")
        assert upload.commit()["state"] == "created"


def test_folder_removed_while_uploading_without_make_parents(storage, data_dir):
    (data_dir / "shared").mkdir()
    with pytest.raises(NotFound):
        with storage.begin_upload(("shared", "a.txt"), 1, None, "test", make_parents=False) as upload:
            upload.write(b"x")
            shutil.rmtree(data_dir / "shared")
            upload.commit()
    assert not (data_dir / "shared").exists(), "上傳期間資料夾被刪了，也不能替對方建回來"
    assert_no_leftovers(storage)


def test_file_appearing_during_upload_without_overwrite(storage, data_dir, monkeypatch):
    """不覆蓋的上傳：上傳期間有人用檔案總管放了同名的檔案，也不能蓋掉它。"""
    real_rename = os.rename

    def explorer_wins(source, destination):
        if str(destination).endswith("a.txt") and not os.path.exists(destination):
            (data_dir / "a.txt").write_bytes(b"from explorer")
        return windows_rename(real_rename, source, destination)

    with pytest.raises(Exists):
        with storage.begin_upload(("a.txt",), 1, None, "test", overwrite=False) as upload:
            upload.write(b"x")
            monkeypatch.setattr(os, "rename", explorer_wins)
            upload.commit()
    assert (data_dir / "a.txt").read_bytes() == b"from explorer"
    assert_no_leftovers(storage)


def test_mkdir(storage, data_dir, events):
    assert storage.mkdir(("a", "b"), "test") == {"path": "a/b", "created": True}
    assert (data_dir / "a" / "b").is_dir()
    assert storage.mkdir(("a", "b"), "test")["created"] is False, "已經有同名的資料夾不算錯"
    (data_dir / "f.txt").write_bytes(b"x")
    with pytest.raises(Conflict):
        storage.mkdir(("f.txt",), "test")
    with pytest.raises(PathError):
        storage.mkdir((".arthur-drive", "x"), "test")
    assert events.recent(1)[0]["action"] == "mkdir"


def test_rename_and_move(storage, data_dir):
    put(storage, "docs/a.txt", b"a")
    assert storage.rename(("docs", "a.txt"), "b.txt", "test") == {"path": "docs/b.txt", "from": "docs/a.txt"}
    assert (data_dir / "docs" / "b.txt").read_bytes() == b"a"
    storage.rename(("docs", "b.txt"), "B.txt", "test")
    assert os.listdir(data_dir / "docs") == ["B.txt"], "只改大小寫也可以"
    storage.mkdir(("archive",), "test")
    assert storage.move(("docs", "B.txt"), ("archive",), "test")["path"] == "archive/B.txt"
    assert storage.move(("archive", "B.txt"), (), "test")["path"] == "B.txt", "空的資料夾代表最上層"


def test_rename_and_move_refuse_taken_names_and_loops(storage, data_dir):
    put(storage, "a.txt", b"a")
    put(storage, "b.txt", b"b")
    with pytest.raises(Exists):
        storage.rename(("a.txt",), "b.txt", "test")
    assert (data_dir / "b.txt").read_bytes() == b"b", "不會蓋掉別的檔案"
    storage.mkdir(("x", "y"), "test")
    with pytest.raises(Conflict):
        storage.move(("x",), ("x", "y"), "test")
    with pytest.raises(NotFound):
        storage.move(("a.txt",), ("missing",), "test")
    with pytest.raises(PathError):
        storage.rename(("a.txt",), "bad:name", "test")
    with pytest.raises(Forbidden):
        storage.rename((), "root", "test")


class RecordingListener(Listener):
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def moved(self, old, new):
        self.calls.append(("moved", old, new))

    def deleted(self, segments):
        self.calls.append(("deleted", segments))

    def restored(self, segments):
        self.calls.append(("restored", segments))


def test_listeners_hear_about_moves_deletes_and_restores(storage):
    listener = RecordingListener()
    storage.listeners.append(listener)
    put(storage, "a.txt", b"a")
    storage.rename(("a.txt",), "b.txt", "test")
    trash_id = storage.delete(("b.txt",), "test")["trash_id"]
    storage.trash_restore(trash_id, actor="test")
    assert listener.calls == [
        ("moved", ("a.txt",), ("b.txt",)),
        ("deleted", ("b.txt",)),
        ("restored", ("b.txt",)),
    ]


def test_listeners_hear_about_new_folders_only(storage):
    calls = []

    class Recording(Listener):
        def created(self, segments):
            calls.append(segments)

    storage.listeners.append(Recording())
    storage.mkdir(("新資料夾",), "test")
    storage.mkdir(("新資料夾",), "test")
    assert calls == [("新資料夾",)], "建了新的才通知；本來就有的不算"


def test_a_failing_listener_does_not_undo_the_change(storage, data_dir, caplog):
    class Broken(Listener):
        def deleted(self, segments):
            raise RuntimeError("boom")

    storage.listeners.append(Broken())
    put(storage, "a.txt", b"a")
    with caplog.at_level(logging.ERROR):
        storage.delete(("a.txt",), "test")
    assert not (data_dir / "a.txt").exists(), "刪除照樣完成"
    assert "boom" in caplog.text


def test_usage_report_with_trash(storage):
    put(storage, "a.txt", b"12345")
    storage.delete(("a.txt",), "test")
    report = storage.usage_report(with_trash=True)
    assert (report["trash_count"], report["trash_size"]) == (1, 5)
    assert report["min_free"] == rules.MIN_FREE_DISK_BYTES


def test_deleted_folder_is_counted_in_trash_before_it_leaves(storage, data_dir, db, monkeypatch):
    """刪資料夾時，垃圾桶的紀錄在搬走之前就記好大小：搬到一半的那一刻，資料夾的上限不會少算。"""
    from arthur_drive_host import storage as storage_module

    put(storage, "box/a.bin", b"a" * 100)
    put(storage, "box/sub/b.bin", b"b" * 20)
    seen = []
    real_rename = storage_module.os.rename

    def spy(src, dst):
        seen.append([row["size"] for row in db.connection().execute("SELECT size FROM trash")])
        return real_rename(src, dst)

    monkeypatch.setattr(storage_module.os, "rename", spy)
    result = storage.delete(("box",), "test")
    assert seen and seen[0] == [120], seen
    assert result["size"] == 120


# ---------------------------------------------------------------- 「從網路來的」標記


@pytest.mark.windows
def test_files_from_the_internet_carry_the_windows_mark(storage, data_dir):
    """跟瀏覽器下載的檔案一樣的標記；改名、搬移之後還在，擁有者放的沒有。"""

    def mark(path):
        with open(f"{path}:Zone.Identifier", encoding="ascii") as stream:
            return stream.read().split()

    with storage.begin_upload(("報告.docx",), 5, None, "web:friend@gmail.com", from_internet=True) as upload:
        upload.write(b"hello")
        upload.commit()
    assert (data_dir / "報告.docx").read_bytes() == b"hello"
    assert mark(data_dir / "報告.docx") == ["[ZoneTransfer]", "ZoneId=3"]
    storage.mkdir(("資料夾",), "test")
    storage.rename(("報告.docx",), "改名.docx", "test")
    storage.move(("改名.docx",), ("資料夾",), "test")
    assert mark(data_dir / "資料夾" / "改名.docx") == ["[ZoneTransfer]", "ZoneId=3"]
    put(storage, "自己的.docx", b"hello")
    with pytest.raises(FileNotFoundError):
        mark(data_dir / "自己的.docx")


def test_a_disk_without_marks_still_stores_the_file(storage, data_dir, monkeypatch, caplog):
    def unsupported(_path):
        raise OSError("這個磁碟不支援資料流")

    monkeypatch.setattr("arthur_drive_host.storage._mark_from_internet", unsupported)
    with caplog.at_level(logging.WARNING, logger="arthur_drive_host.storage"):
        for name in ("a.txt", "b.txt"):
            with storage.begin_upload((name,), 1, None, "test", from_internet=True) as upload:
                upload.write(b"x")
                assert upload.commit()["state"] == "created"
    assert caplog.text.count("標記") == 1, "只記一次"
