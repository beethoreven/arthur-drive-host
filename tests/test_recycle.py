"""刪掉的東西：阿舍雲垃圾桶與 Windows 資源回收筒合成一份清單、同一個救回，以及從活動紀錄救回。

資源回收筒大部分的測試用臨時資料夾做一個假的（`$I`／`$R` 的格式照真的寫）；最後一個測試在 Windows 上
用 SHFileOperation 把檔案真的丟進資源回收筒再救回。
"""

from __future__ import annotations

import datetime as dt
import os

import pytest

from arthur_drive_host.recycle import DeletedItems, Gone, build_info, parse_info
from arthur_drive_host.storage import Exists
from test_api_admin import make_caller

UTC = dt.timezone.utc


@pytest.fixture
def bin_dir(tmp_path):
    folder = tmp_path / "$Recycle.Bin" / "S-1-5-21-test"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def deleted(service, bin_dir):
    items = DeletedItems(service.require_storage(), bin_dirs=lambda: [str(bin_dir)])
    service.deleted = items
    return items


def recycle(bin_dir, data_dir, relative, *, content=b"data", at=None, keep_content=True):
    """模擬檔案總管把 data_dir/relative 丟進資源回收筒。"""
    at = at or dt.datetime(2026, 12, 4, 2, 0, tzinfo=UTC)
    tag = f"{abs(hash(relative)) % 10**6:06d}"
    extension = os.path.splitext(relative)[1]
    original = os.path.join(str(data_dir), *relative.split("/"))
    info = bin_dir / f"$I{tag}{extension}"
    info.write_bytes(build_info(original, len(content), at))
    if keep_content:
        (bin_dir / f"$R{tag}{extension}").write_bytes(content)
    return info


def put(storage, path, data):
    upload = storage.begin_upload(tuple(path.split("/")), len(data), None, "admin")
    upload.write(data)
    return upload.commit()


def test_info_file_round_trip_and_version_1():
    at = dt.datetime(2026, 12, 4, 3, 4, 5, tzinfo=UTC)
    size, when, path = parse_info(build_info("I:\\雲端\\報告.docx", 1234, at))
    assert (size, when, path) == (1234, at, "I:\\雲端\\報告.docx")
    v1 = (1).to_bytes(8, "little") + (5).to_bytes(8, "little") + build_info("x", 0, at)[16:24]
    v1 += "C:\\a.txt".encode("utf-16-le").ljust(520, b"\0")
    assert parse_info(v1)[2] == "C:\\a.txt"
    assert parse_info(b"junk") is None


def test_one_list_from_both_sources_newest_first(service, deleted, bin_dir, data_dir, clock):
    storage = service.require_storage()
    put(storage, "經過阿舍雲.txt", b"aa")
    storage.delete(("經過阿舍雲.txt",), "web:friend@gmail.com")
    recycle(bin_dir, data_dir, "檔案總管/舊的.txt", at=clock() - dt.timedelta(hours=1))
    recycle(bin_dir, data_dir, "檔案總管/新的.txt", at=clock() + dt.timedelta(hours=1))
    other = bin_dir / "$Iother.txt"
    other.write_bytes(build_info("D:\\別的地方\\x.txt", 1, clock()))  # 不在雲端資料夾裡的不列
    items = deleted.list()
    assert [(item["source"], item["name"]) for item in items] == [
        ("recycle", "新的.txt"), ("trash", "經過阿舍雲.txt"), ("recycle", "舊的.txt"),
    ]
    assert items[0]["original_path"] == "檔案總管/新的.txt" and items[0]["deleted_by"] == "explorer"
    assert items[1]["deleted_by"] == "web:friend@gmail.com" and all(item["restorable"] for item in items)


def test_restore_from_the_recycle_bin_recreates_missing_parents(service, deleted, bin_dir, data_dir):
    recycle(bin_dir, data_dir, "不見的資料夾/深處/a.txt", content=b"hello")
    [item] = deleted.list()
    result = deleted.restore(str(item["id"]), actor="admin")
    assert result["path"] == "不見的資料夾/深處/a.txt" and result["source"] == "recycle"
    assert (data_dir / "不見的資料夾" / "深處" / "a.txt").read_bytes() == b"hello"
    assert list(bin_dir.iterdir()) == [], "$I 與 $R 都不在資源回收筒裡了（跟檔案總管的「還原」一樣）"
    assert service.settings.usage_bytes == 5, "資源回收筒不算用量，救回來才算"
    [event] = service.events.query(action="restore")
    assert event["detail"]["source"] == "recycle"


def test_same_name_already_there_asks_to_restore_under_a_new_name(service, deleted, bin_dir, data_dir):
    (data_dir / "a.txt").write_bytes(b"new one")
    recycle(bin_dir, data_dir, "a.txt", content=b"old one")
    [item] = deleted.list()
    with pytest.raises(Exists) as caught:
        deleted.restore(str(item["id"]), actor="admin")
    assert caught.value.extra["suggested_name"] == "a (救回).txt"
    result = deleted.restore(str(item["id"]), rename=True, actor="admin")
    assert result["path"] == "a (救回).txt" and result["renamed"] is True
    assert (data_dir / "a.txt").read_bytes() == b"new one", "原本的不動"
    assert (data_dir / "a (救回).txt").read_bytes() == b"old one"


def test_content_gone_from_the_recycle_bin_is_explained(service, deleted, bin_dir, data_dir):
    recycle(bin_dir, data_dir, "a.txt", keep_content=False)
    [item] = deleted.list()
    assert item["restorable"] is False and "不在" in item["problem"]
    with pytest.raises(Gone, match="不在"):
        deleted.restore(str(item["id"]), actor="admin")
    with pytest.raises(Gone):
        deleted.restore("recycle:$Inothere.txt", actor="admin")


def test_trash_items_restore_through_the_same_entry_and_say_when_purged(service, deleted):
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


def test_restore_from_the_activity_log(service, deleted, bin_dir, data_dir, clock):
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
    [explorer_delete] = service.events.query(actor="explorer", action="delete")
    reply = admin("POST", f"/admin/v1/events/{explorer_delete['id']}/restore")
    assert reply.status_code == 200 and (data_dir / "檔案總管刪的.txt").read_bytes() == b"z"

    service.events.record("explorer", "delete", "Shift刪的.txt")
    [gone] = service.events.query(actor="explorer", action="delete", text="Shift")
    reply = admin("POST", f"/admin/v1/events/{gone['id']}/restore")
    assert reply.status_code == 410 and "Shift+Delete" in reply.json["message"]
    [mkdir] = [e for e in service.events.query(action="upload") if e["detail"]["state"] == "created"]
    assert admin("POST", f"/admin/v1/events/{mkdir['id']}/restore").status_code == 400


def test_admin_deleted_endpoint(service, deleted, bin_dir, data_dir):
    admin = make_caller(service)
    recycle(bin_dir, data_dir, "a.txt")
    listing = admin("GET", "/admin/v1/deleted").json
    assert [item["source"] for item in listing["items"]] == ["recycle"] and listing["retention_days"] == 0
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
def test_really_recycled_file_is_listed_and_restored(service, data_dir):
    """用預設的資源回收筒位置（雲端資料夾所在磁碟的 $Recycle.Bin\\<SID>）。只碰這個測試自己丟進去的那一項。"""
    target = data_dir / "丟進資源回收筒.txt"
    target.write_bytes(b"recycle me")
    send_to_recycle_bin(str(target))
    assert not target.exists()
    deleted = service.require_deleted()
    try:
        [item] = [i for i in deleted.list() if i["source"] == "recycle" and i["original_path"] == "丟進資源回收筒.txt"]
        assert item["restorable"] and item["kind"] == "file"
        deleted.restore(str(item["id"]), actor="admin")
        assert target.read_bytes() == b"recycle me"
        assert not [i for i in deleted.list() if i["original_path"] == "丟進資源回收筒.txt"]
    finally:
        # 測試失敗時也不要在資源回收筒留下這一項。
        for leftover in [i for i in deleted.list() if i["source"] == "recycle" and i["original_path"] == "丟進資源回收筒.txt"]:
            folder = os.path.join(os.path.splitdrive(str(data_dir))[0] + "\\", "$Recycle.Bin")
            for root, _dirs, files in os.walk(folder):
                name = str(leftover["id"]).split(":", 1)[1]
                if name in files:
                    os.remove(os.path.join(root, name))
                    content = os.path.join(root, "$R" + name[2:])
                    if os.path.exists(content):
                        os.remove(content)
