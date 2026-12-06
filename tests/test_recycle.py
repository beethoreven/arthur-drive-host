"""垃圾桶與在檔案總管刪掉的東西：資源回收筒那一份只讀、複製進垃圾桶；救回只從垃圾桶，也能從活動紀錄救回。

資源回收筒大部分的測試用臨時資料夾做一個假的（`$I`／`$R` 的格式照真的寫）；最後一個測試在 Windows 上
用 SHFileOperation 把檔案真的丟進資源回收筒。
"""

from __future__ import annotations

import datetime as dt
import os
import time

import pytest

from arthur_drive_host.recycle import DeletedItems, Gone, RecycleKeeper, build_info, parse_info
from arthur_drive_host.storage import Exists
from test_api_admin import make_caller

UTC = dt.timezone.utc


@pytest.fixture
def bin_dir(tmp_path):
    folder = tmp_path / "$Recycle.Bin" / "S-1-5-21-test"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def keeper(service, bin_dir, clock):
    return RecycleKeeper(service.require_storage(), bin_dirs=lambda: [str(bin_dir)], clock=clock, retry_seconds=0)


@pytest.fixture
def deleted(service):
    return service.require_deleted()


def recycle(bin_dir, data_dir, relative, *, content=b"data", at, folder=None, keep_content=True):
    """模擬檔案總管把 data_dir/relative 丟進資源回收筒。folder：{名稱: 內容} 時 `$R` 是資料夾。"""
    tag = f"{abs(hash((relative, at))) % 10**6:06d}"
    extension = "" if folder is not None else os.path.splitext(relative)[1]
    original = os.path.join(str(data_dir), *relative.split("/"))
    info = bin_dir / f"$I{tag}{extension}"
    size = sum(len(v) for v in folder.values()) if folder is not None else len(content)
    info.write_bytes(build_info(original, size, at))
    target = bin_dir / f"$R{tag}{extension}"
    if keep_content:
        if folder is not None:
            target.mkdir()
            for name, data in folder.items():
                (target / name).write_bytes(data)
        else:
            target.write_bytes(content)
    return info, target


def put(storage, path, data):
    upload = storage.begin_upload(tuple(path.split("/")), len(data), None, "admin")
    upload.write(data)
    return upload.commit()


def snapshot(folder):
    return sorted((str(p.relative_to(folder)), p.read_bytes() if p.is_file() else None) for p in folder.rglob("*"))


def test_info_file_round_trip_and_version_1():
    at = dt.datetime(2026, 12, 4, 3, 4, 5, tzinfo=UTC)
    size, when, path = parse_info(build_info("I:\\雲端\\報告.docx", 1234, at))
    assert (size, when, path) == (1234, at, "I:\\雲端\\報告.docx")
    v1 = (1).to_bytes(8, "little") + (5).to_bytes(8, "little") + build_info("x", 0, at)[16:24]
    v1 += "C:\\a.txt".encode("utf-16-le").ljust(520, b"\0")
    assert parse_info(v1)[2] == "C:\\a.txt"
    assert parse_info(b"junk") is None


def test_explorer_delete_is_copied_into_the_trash_and_the_recycle_bin_is_left_alone(
    service, keeper, deleted, bin_dir, data_dir, clock
):
    at = clock() - dt.timedelta(seconds=3)
    recycle(bin_dir, data_dir, "檔案總管/報告.txt", content=b"hello", at=at)
    before = snapshot(bin_dir)
    usage = service.settings.usage_bytes

    trash_id = keeper.keep(("檔案總管", "報告.txt"), clock())

    assert trash_id is not None
    assert snapshot(bin_dir) == before, "資源回收筒只讀：一個位元組都不動"
    [item] = deleted.list()
    assert item["id"] == f"trash:{trash_id}" and item["source"] == "trash"
    assert (item["original_path"], item["kind"], item["size"]) == ("檔案總管/報告.txt", "file", 5)
    assert item["deleted_by"] == "explorer" and item["reason"] == "explorer"
    assert dt.datetime.fromisoformat(item["deleted_at"].replace("Z", "+00:00")) == at, "刪除時間用資源回收筒記的，不是複製的時間"
    assert service.settings.usage_bytes == usage, (
        "記下的用量不變：檔案總管的刪除沒有減掉，複本進垃圾桶剛好補回（重新計算時照實際的算）"
    )
    assert not os.listdir(service.require_storage().root.tmp_dir), "暫存區沒有留下複製用的東西"

    result = deleted.restore(str(item["id"]), actor="admin")
    assert result["path"] == "檔案總管/報告.txt", "上層資料夾不見了也自動重建"
    assert (data_dir / "檔案總管" / "報告.txt").read_bytes() == b"hello"
    assert snapshot(bin_dir) == before, "救回也不碰資源回收筒"


def test_a_deleted_folder_is_copied_whole(service, keeper, deleted, bin_dir, data_dir, clock):
    recycle(bin_dir, data_dir, "相片", folder={"a.jpg": b"aaa", "b.jpg": b"bb"}, at=clock())
    trash_id = keeper.keep(("相片",), clock())
    [item] = deleted.list()
    assert (item["kind"], item["size"]) == ("dir", 5)
    deleted.restore(f"trash:{trash_id}", actor="admin")
    assert sorted(os.listdir(data_dir / "相片")) == ["a.jpg", "b.jpg"]


def test_nothing_in_the_recycle_bin_means_no_copy(service, keeper, deleted, bin_dir, data_dir, clock):
    recycle(bin_dir, data_dir, "沒有內容.txt", at=clock(), keep_content=False)
    recycle(bin_dir, data_dir, "太久以前.txt", at=clock() - dt.timedelta(hours=1))
    other = bin_dir / "$Iother.txt"
    other.write_bytes(build_info("D:\\別的地方\\x.txt", 1, clock()))  # 不在雲端資料夾裡
    for name in ("沒有內容.txt", "太久以前.txt", "Shift刪的.txt", "x.txt"):
        assert keeper.keep((name,), clock()) is None
    assert deleted.list() == []


def test_the_closest_copy_is_kept_and_the_same_one_is_never_kept_twice(service, keeper, deleted, bin_dir, data_dir, clock):
    recycle(bin_dir, data_dir, "a.txt", content=b"older", at=clock() - dt.timedelta(minutes=5))
    recycle(bin_dir, data_dir, "a.txt", content=b"newest", at=clock() - dt.timedelta(seconds=2))
    first = keeper.keep(("a.txt",), clock())
    second = keeper.keep(("a.txt",), clock())
    third = keeper.keep(("a.txt",), clock())
    assert first and second and third is None
    sizes = sorted(item["size"] for item in deleted.list())
    assert sizes == [5, 6], "第一次拿最接近的（newest），第二次拿剩下的那一份，之後沒有了"


def test_not_enough_disk_space_means_no_copy(service, keeper, deleted, bin_dir, data_dir, clock):
    recycle(bin_dir, data_dir, "大的.bin", content=b"x" * 10, at=clock())
    storage = service.require_storage()
    storage._disk_free = lambda path: service.settings.min_free_disk_bytes + 5
    assert keeper.keep(("大的.bin",), clock()) is None
    assert deleted.list() == []


def test_the_keeper_thread_copies_in_the_background(service, keeper, deleted, bin_dir, data_dir, clock):
    recycle(bin_dir, data_dir, "背景.txt", at=clock())
    keeper.start()
    try:
        keeper.submit(("背景.txt",))
        deadline = time.monotonic() + 10
        while not deleted.list() and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        keeper.stop()
    assert [item["original_path"] for item in deleted.list()] == ["背景.txt"]


def test_same_name_already_there_asks_to_restore_under_a_new_name(service, keeper, deleted, bin_dir, data_dir, clock):
    recycle(bin_dir, data_dir, "a.txt", content=b"old one", at=clock())
    trash_id = keeper.keep(("a.txt",), clock())
    (data_dir / "a.txt").write_bytes(b"new one")
    with pytest.raises(Exists) as caught:
        deleted.restore(f"trash:{trash_id}", actor="admin")
    assert caught.value.extra["suggested_name"] == "a (救回).txt"
    result = deleted.restore(f"trash:{trash_id}", rename=True, actor="admin")
    assert result["path"] == "a (救回).txt" and result["renamed"] is True
    assert (data_dir / "a.txt").read_bytes() == b"new one", "原本的不動"
    assert (data_dir / "a (救回).txt").read_bytes() == b"old one"


def test_purged_items_say_so_and_other_ids_are_refused(service, deleted):
    storage = service.require_storage()
    put(storage, "a.txt", b"aa")
    storage.delete(("a.txt",), "admin")
    [item] = deleted.list()
    assert deleted.restore(str(item["id"]), actor="admin")["path"] == "a.txt"
    storage.delete(("a.txt",), "admin")
    [item] = deleted.list()
    storage.trash_remove(str(item["id"]).split(":")[1], actor="admin")
    with pytest.raises(Gone, match="清掉"):
        deleted.restore(str(item["id"]), actor="admin")
    with pytest.raises(Exception, match="不認得"):
        deleted.restore("recycle:$Ia.txt", actor="admin")


def test_restore_from_the_activity_log(service, keeper, deleted, bin_dir, data_dir, clock):
    storage = service.require_storage()
    admin = make_caller(service)
    put(storage, "版本.txt", b"v1")
    put(storage, "版本.txt", b"v2-new")  # 蓋掉的舊版本進垃圾桶
    storage.delete(("版本.txt",), "admin")
    events = {e["action"]: e for e in service.events.query()}

    reply = admin("POST", f"/admin/v1/events/{events['delete']['id']}/restore")
    assert reply.status_code == 200 and (data_dir / "版本.txt").read_bytes() == b"v2-new"
    [replaced] = [e for e in service.events.query(action="upload") if e["detail"]["state"] == "replaced"]
    conflict = admin("POST", f"/admin/v1/events/{replaced['id']}/restore")
    assert conflict.status_code == 409 and conflict.json["suggested_name"] == "版本 (救回).txt"
    renamed = admin("POST", f"/admin/v1/events/{replaced['id']}/restore", json={"rename": True})
    assert renamed.status_code == 200 and (data_dir / "版本 (救回).txt").read_bytes() == b"v1", "被蓋掉的舊版本也救得回來"

    service.events.record("explorer", "delete", "檔案總管刪的.txt")
    recycle(bin_dir, data_dir, "檔案總管刪的.txt", content=b"z", at=clock())
    keeper.keep(("檔案總管刪的.txt",), clock())
    [explorer_delete] = service.events.query(actor="explorer", action="delete")
    reply = admin("POST", f"/admin/v1/events/{explorer_delete['id']}/restore")
    assert reply.status_code == 200 and (data_dir / "檔案總管刪的.txt").read_bytes() == b"z", "從垃圾桶的複本救回"

    service.events.record("explorer", "delete", "Shift刪的.txt")
    [gone] = service.events.query(actor="explorer", action="delete", text="Shift")
    reply = admin("POST", f"/admin/v1/events/{gone['id']}/restore")
    assert reply.status_code == 410 and "Shift+Delete" in reply.json["message"]
    service.events.record("explorer", "delete_many", "資料夾", count=30)
    [many] = service.events.query(action="delete_many")
    reply = admin("POST", f"/admin/v1/events/{many['id']}/restore")
    assert reply.status_code == 400 and "垃圾桶" in reply.json["message"]
    [created] = [e for e in service.events.query(action="upload") if e["detail"]["state"] == "created"]
    assert admin("POST", f"/admin/v1/events/{created['id']}/restore").status_code == 400


def test_admin_deleted_endpoint_lists_only_the_trash(service, deleted, bin_dir, data_dir, clock):
    admin = make_caller(service)
    recycle(bin_dir, data_dir, "只在資源回收筒.txt", at=clock())  # 沒有複本的不列
    put(service.require_storage(), "a.txt", b"aa")
    service.require_storage().delete(("a.txt",), "admin")
    listing = admin("GET", "/admin/v1/deleted").json
    assert [item["original_path"] for item in listing["items"]] == ["a.txt"] and listing["retention_days"] == 0
    reply = admin("POST", "/admin/v1/deleted/restore", json={"id": listing["items"][0]["id"]})
    assert reply.status_code == 200 and (data_dir / "a.txt").exists()


# ---------------------------------------------------------------- 真的資源回收筒（Windows）


def send_to_recycle_bin(path: str) -> None:
    """跟檔案總管按 Delete 一樣：SHFileOperation 加 FOF_ALLOWUNDO。"""
    import ctypes
    import ctypes.wintypes as wt

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wt.HWND), ("wFunc", wt.UINT), ("pFrom", wt.LPCWSTR), ("pTo", wt.LPCWSTR),
            ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wt.BOOL), ("hNameMappings", wt.LPVOID),
            ("lpszProgressTitle", wt.LPCWSTR),
        ]

    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    operation = SHFILEOPSTRUCTW(
        None, FO_DELETE, path + "\0", None, FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI, False, None, None
    )
    result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(operation))
    assert result == 0, f"SHFileOperationW 失敗：{result:#x}"


@pytest.mark.windows
def test_really_recycled_file_is_copied_into_the_trash(service, data_dir):
    """用預設的資源回收筒位置（雲端資料夾所在磁碟的 $Recycle.Bin\\<SID>）。只碰這個測試自己丟進去的那一項。"""
    from arthur_drive_host.timeutil import utcnow

    segments = ("丟進資源回收筒.txt",)
    keeper = RecycleKeeper(service.require_storage(), clock=utcnow, retry_seconds=0.5)
    target = data_dir / segments[0]
    target.write_bytes(b"recycle me")
    send_to_recycle_bin(str(target))
    assert not target.exists()
    found = keeper.find(segments, utcnow())
    try:
        assert found is not None, "資源回收筒裡找得到這一項"
        trash_id = keeper.keep(segments, utcnow())
        assert trash_id is not None
        assert os.path.exists(found[1]), "資源回收筒裡的那一份原封不動"
        service.require_deleted().restore(f"trash:{trash_id}", actor="admin")
        assert target.read_bytes() == b"recycle me"
    finally:
        # 測試自己丟進去的那一項，不留在資源回收筒裡。
        if found is not None:
            info_name, content, _ = found
            for path in (os.path.join(os.path.dirname(content), info_name), content):
                if os.path.exists(path):
                    os.remove(path)

def test_purge_that_fails_halfway_leaves_nothing_restorable(service, deleted, monkeypatch):
    """永久刪除刪到一半失敗：剩下的不能被當成完整的項目救回（救回來會少東西）。"""
    import shutil

    from arthur_drive_host import storage as storage_module

    storage = service.require_storage()
    put(storage, "相簿/1.jpg", b"1")
    put(storage, "相簿/2.jpg", b"2")
    storage.delete(("相簿",), "admin")
    [item] = deleted.list()
    trash_id = str(item["id"]).split(":")[1]
    real_rmtree = shutil.rmtree

    def rmtree_halfway(path, **kwargs):
        for root, _, files in os.walk(path):
            for name in files[:1]:
                os.remove(os.path.join(root, name))  # 刪掉一個檔案就失敗
                raise PermissionError("檔案正在使用中")
        real_rmtree(path, **kwargs)

    monkeypatch.setattr(storage_module.shutil, "rmtree", rmtree_halfway)
    with pytest.raises(Exception, match="刪不掉"):
        storage.trash_remove(trash_id, actor="admin")
    [left] = deleted.list()
    assert left["restorable"] is False
    with pytest.raises(Exception, match="不完整"):
        deleted.restore(str(left["id"]), actor="admin")
    monkeypatch.setattr(storage_module.shutil, "rmtree", real_rmtree)
    storage.trash_remove(trash_id, actor="admin")
    assert deleted.list() == [], "再刪一次就能清乾淨"


def test_two_rename_restores_to_the_same_place_both_succeed(service, deleted, data_dir, monkeypatch):
    """兩項同時「改名救回」到同一個位置：鎖外面算的建議名稱一樣時，後到的換下一個名稱，不會失敗。"""
    from arthur_drive_host import recycle as recycle_module

    storage = service.require_storage()
    for content in (b"first", b"second"):
        put(storage, "a.txt", content)
        storage.delete(("a.txt",), "admin")
    put(storage, "a.txt", b"current")
    first, second = deleted.list()
    real_free = recycle_module.DeletedItems._free_target
    raced = []

    def free_then_race(self, segments, *, rename):
        target = real_free(self, segments, rename=rename)
        if not raced:  # 第一項算好名稱、還沒救回時，另一項搶先用同一個名稱救回
            raced.append(1)
            deleted.restore(str(second["id"]), rename=True, actor="admin")
        return target

    monkeypatch.setattr(recycle_module.DeletedItems, "_free_target", free_then_race)
    result = deleted.restore(str(first["id"]), rename=True, actor="admin")
    assert result["path"] == "a (救回 2).txt"
    assert sorted(p.name for p in data_dir.iterdir() if p.name.startswith("a")) == ["a (救回 2).txt", "a (救回).txt", "a.txt"]
