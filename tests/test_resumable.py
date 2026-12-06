"""可以續傳的上傳（/web/v1/resumable）、App 用的 Google 用戶端 ID、活動紀錄標出 App。

續傳要守的：斷線時收到的部分留著；位置不對就說服務收到哪裡；只有開上傳的人能接著送；權限收回下一段就擋；
全部收到才核對檢查碼與提交（跟一般上傳一樣進垃圾桶、算用量）；空間從開始就預留；服務重新啟動後讀得回來；
7 天沒動就清掉。
"""

from __future__ import annotations

import hashlib
import io
import os

import pytest

from arthur_drive_host.api_web import create_web_app
from arthur_drive_host.core import rules
from arthur_drive_host.resumable import ResumableUploads
from test_api_web import FRIEND, OWNER, configured, events, login, share  # noqa: F401（fixture）

APP_UA = {"User-Agent": "ArthurDriveApp/0.1.0 (Android 15)"}
OCTET = "application/offset+octet-stream"


@pytest.fixture
def web(configured):  # noqa: F811
    return create_web_app(configured).test_client()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def start(web, headers, path, data, *, space="drive", overwrite=False):
    reply = web.post(
        f"/web/v1/spaces/{space}/resumable",
        json={"path": path, "size": len(data), "sha256": sha(data), "overwrite": overwrite},
        headers=headers,
    )
    return reply


def send(web, headers, upload_id, offset, chunk):
    return web.patch(
        f"/web/v1/resumable/{upload_id}",
        data=chunk,
        headers={**headers, "Upload-Offset": str(offset), "Content-Type": OCTET},
    )


def test_upload_in_pieces_then_commit(web, configured, data_dir):
    headers = login(web, OWNER)
    data = b"0123456789" * 1000
    created = start(web, headers, "文件/大檔.bin", data)
    assert created.status_code == 201, created.json
    upload_id = created.json["id"]
    assert created.headers["Upload-Offset"] == "0" and created.headers["Upload-Length"] == str(len(data))
    used_before = configured.settings.usage_bytes

    first = send(web, headers, upload_id, 0, data[:4000])
    assert first.status_code == 200 and first.json["done"] is False and first.headers["Upload-Offset"] == "4000"
    status = web.head(f"/web/v1/resumable/{upload_id}", headers=headers)
    assert status.status_code == 200 and status.headers["Upload-Offset"] == "4000"
    assert not (data_dir / "文件" / "大檔.bin").exists(), "沒傳完不出現在雲端資料夾"

    last = send(web, headers, upload_id, 4000, data[4000:])
    assert last.status_code == 200, last.json
    assert last.json["done"] is True and last.json["result"]["state"] == "created"
    assert (data_dir / "文件" / "大檔.bin").read_bytes() == data
    assert configured.settings.usage_bytes == used_before + len(data)
    assert web.head(f"/web/v1/resumable/{upload_id}", headers=headers).status_code == 404, "傳完就結束"
    assert os.listdir(data_dir / ".arthur-drive" / "uploads") == [], "暫存的內容清掉"
    [event] = events(configured, "upload")
    assert event["path"] == "文件/大檔.bin"


def test_wrong_offset_says_where_to_resume(web, configured):
    headers = login(web, OWNER)
    data = b"abcdefghij"
    upload_id = start(web, headers, "a.txt", data).json["id"]
    send(web, headers, upload_id, 0, data[:3])
    wrong = send(web, headers, upload_id, 0, data)
    assert wrong.status_code == 409 and wrong.json["error"] == "offset_mismatch" and wrong.json["offset"] == 3
    too_much = send(web, headers, upload_id, 3, data)
    assert too_much.status_code == 400, "超過宣告的大小"
    no_type = web.patch(f"/web/v1/resumable/{upload_id}", data=b"d", headers={**headers, "Upload-Offset": "3"})
    assert no_type.status_code == 415


def test_second_patch_while_one_is_receiving_is_busy_not_rejected(web, configured):
    """用戶端斷線重連時，服務這邊舊的連線可能還在收：回 503 busy（用戶端會稍後再試），不是 409（會被當成拒絕）。"""
    headers = login(web, OWNER)
    data = b"abcdefghij"
    upload_id = start(web, headers, "c.txt", data).json["id"]
    configured.resumable._busy.add(upload_id)
    busy = send(web, headers, upload_id, 0, data)
    assert busy.status_code == 503 and busy.json["error"] == "busy"
    assert busy.headers.get("Retry-After") == "10"
    configured.resumable._busy.discard(upload_id)
    assert send(web, headers, upload_id, 0, data).json["done"] is True


def test_disconnect_keeps_what_arrived(configured, data_dir):  # noqa: F811
    """連線在中途斷掉：已經收到的寫進磁碟，下次從那裡接著送。"""
    storage = configured.storage
    uploads = configured.resumable
    data = b"x" * 5000
    pending = uploads.create(
        owner="user:me", actor="web:me", space="drive", path="b.bin", segments=("b.bin",), size=len(data),
        sha256=sha(data), overwrite=False, make_parents=True,
    )

    class Broken(io.BytesIO):
        def read(self, size=-1):
            chunk = super().read(min(size, 1000))
            if self.tell() >= 2000:
                raise OSError("connection reset")
            return chunk

    with pytest.raises(Exception) as caught:
        uploads.append(pending, 0, len(data), Broken(data))
    assert getattr(caught.value, "extra", {}).get("offset") == 1000 or pending.offset in (1000, 2000)
    resumed_at = pending.offset
    assert 0 < resumed_at < len(data)
    uploads.append(pending, resumed_at, len(data) - resumed_at, io.BytesIO(data[resumed_at:]))
    result = uploads.finish(pending, ("b.bin",))
    assert result["state"] == "created" and (data_dir / "b.bin").read_bytes() == data
    assert storage._reserved == 0


def test_only_the_starter_can_continue_and_revoking_stops_it(web, configured, data_dir):
    (data_dir / "共用").mkdir()
    space = share(configured, "共用", FRIEND, "editor")
    owner = login(web, OWNER)
    friend = login(web, FRIEND)
    data = b"hello world"
    upload_id = start(web, friend, "新.txt", data, space=space).json["id"]
    assert send(web, owner, upload_id, 0, data).status_code == 404, "別人（連擁有者）接不了別人的上傳"
    assert web.get("/web/v1/resumable", headers=owner).json["uploads"] == []
    assert [item["id"] for item in web.get("/web/v1/resumable", headers=friend).json["uploads"]] == [upload_id]

    send(web, friend, upload_id, 0, data[:5])
    for row in configured.shares.list():
        configured.shares.remove(row.id, actor="test")
    blocked = send(web, friend, upload_id, 5, data[5:])
    assert blocked.status_code in (403, 404), "權限收回後下一段就擋"
    assert not (data_dir / "共用" / "新.txt").exists()


def test_checksum_mismatch_discards(web, configured, data_dir):
    headers = login(web, OWNER)
    reply = web.post(
        "/web/v1/spaces/drive/resumable",
        json={"path": "c.txt", "size": 3, "sha256": sha(b"abc")},
        headers=headers,
    )
    upload_id = reply.json["id"]
    bad = send(web, headers, upload_id, 0, b"xyz")
    assert bad.status_code == 422 and bad.json["error"] == "checksum_mismatch"
    assert not (data_dir / "c.txt").exists()
    assert configured.storage._reserved == 0
    assert web.head(f"/web/v1/resumable/{upload_id}", headers=headers).status_code == 404


def test_requires_sha256_and_respects_existing_files(web, configured, data_dir):
    headers = login(web, OWNER)
    reply = web.post("/web/v1/spaces/drive/resumable", json={"path": "d.txt", "size": 3}, headers=headers)
    assert reply.status_code == 400
    (data_dir / "d.txt").write_bytes(b"old")
    exists = start(web, headers, "d.txt", b"new")
    assert exists.status_code == 409 and exists.json["error"] == "exists"
    upload_id = start(web, headers, "d.txt", b"new", overwrite=True).json["id"]
    done = send(web, headers, upload_id, 0, b"new")
    assert done.json["result"]["state"] == "replaced" and (data_dir / "d.txt").read_bytes() == b"new"
    assert configured.storage.trash_list(), "舊檔進垃圾桶"


def test_space_is_reserved_from_the_start(web, configured):
    headers = login(web, OWNER)
    configured.settings.quota_gb = 100
    configured.settings.set_usage(100 * rules.GB - 100, configured.clock())
    assert start(web, headers, "e1.bin", b"a" * 80).status_code == 201
    second = start(web, headers, "e2.bin", b"b" * 80)
    assert second.status_code == 507, "第一個還沒傳完，它的大小已經佔著"


def test_cancel_releases(web, configured):
    headers = login(web, OWNER)
    upload_id = start(web, headers, "f.bin", b"abc").json["id"]
    assert configured.storage._reserved == 3
    assert web.delete(f"/web/v1/resumable/{upload_id}", headers=headers).json == {"ok": True}
    assert configured.storage._reserved == 0
    assert web.delete(f"/web/v1/resumable/{upload_id}", headers=headers).status_code == 404


def test_survives_restart_and_expires(configured, data_dir, clock):  # noqa: F811
    storage = configured.storage
    uploads = configured.resumable
    data = b"restart-me"
    pending = uploads.create(
        owner="user:me", actor="web:me", space="drive", path="g.bin", segments=("g.bin",), size=len(data),
        sha256=sha(data), overwrite=False, make_parents=True,
    )
    uploads.append(pending, 0, 4, io.BytesIO(data[:4]))
    uploads.close()
    assert storage._reserved == 0

    again = ResumableUploads(storage, clock=configured.clock)
    again.load()
    restored = again.get(pending.id, "user:me")
    assert restored.offset == 4 and storage._reserved == len(data)
    assert again.purge_expired() == 0

    clock.advance(days=rules.RESUMABLE_IDLE.days, minutes=1)
    assert again.purge_expired() == 1
    assert storage._reserved == 0 and os.listdir(data_dir / ".arthur-drive" / "uploads") == []


# ---------------------------------------------------------------- App 的用戶端 ID 與活動紀錄


def test_app_client_ids_are_accepted_audiences(web, configured, verifier):
    configured.settings.app_client_ids = ["999-desktop.apps.googleusercontent.com"]
    login(web, OWNER)
    assert verifier.calls[-1][1] == ["123-abc.apps.googleusercontent.com", "999-desktop.apps.googleusercontent.com"]
    with pytest.raises(ValueError):
        configured.settings.app_client_ids = ["not-a-client-id"]


def test_app_requests_are_marked_in_events(web, configured):
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{OWNER}"}, headers=APP_UA)
    headers = {"Authorization": f"Bearer {reply.json['token']}", **APP_UA}
    upload_id = start(web, headers, "h.txt", b"hi").json["id"]
    send(web, headers, upload_id, 0, b"hi")
    [login_event] = events(configured, "login")
    assert login_event["detail"]["via"] == "app" and login_event["detail"]["app_os"] == "Android"
    [upload_event] = events(configured, "upload")
    assert upload_event["detail"]["via"] == "app"
    browser = login(web, OWNER)
    web.get("/web/v1/me", headers=browser)
    latest = events(configured, "login")[0]
    assert "via" not in (latest["detail"] or {}), "瀏覽器的請求不標"


def test_app_platform_from_user_agent():
    assert rules.app_platform("ArthurDriveApp/0.1.0 (Android 15)") == "Android"
    assert rules.app_platform("ArthurDriveApp/1.2.3+4 (Windows 10.0.19045)") == "Windows"
    assert rules.app_platform("ArthurDriveApp/1.0.0 (macOS 15.1)") == "macOS"
    assert rules.app_platform("Mozilla/5.0 ArthurDriveApp/1.0 (Android 15)") is None
    assert rules.app_platform(None) is None


@pytest.mark.parametrize("who", ["owner", "editor"])
def test_folder_upload_creates_missing_folders(web, configured, data_dir, who):
    """App 上傳資料夾：每個檔案各開一個續傳，位置是「資料夾/子資料夾/檔名」，那些資料夾本來都不在。"""
    (data_dir / "共用").mkdir()
    if who == "owner":
        headers, space, base = login(web, OWNER), "drive", data_dir / "共用"
        prefix = "共用/"
    else:
        space = share(configured, "共用", FRIEND, "editor")
        headers, base, prefix = login(web, FRIEND), data_dir / "共用", ""
    files = {f"{prefix}旅行/a.txt": b"aaa", f"{prefix}旅行/b.txt": b"bbbb", f"{prefix}旅行/第二天/c.txt": b"cc"}
    started = {path: start(web, headers, path, data, space=space) for path, data in files.items()}
    for path, reply in started.items():
        assert reply.status_code == 201, (path, reply.json)
    for path, reply in started.items():
        done = send(web, headers, reply.json["id"], 0, files[path])
        assert done.status_code == 200 and done.json["done"] is True, (path, done.json)
    assert (base / "旅行" / "a.txt").read_bytes() == b"aaa"
    assert (base / "旅行" / "b.txt").read_bytes() == b"bbbb"
    assert (base / "旅行" / "第二天" / "c.txt").read_bytes() == b"cc"
