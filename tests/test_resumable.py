"""可以續傳的上傳（/web/v1/resumable）、App 用的 Google 用戶端 ID、活動紀錄標出 App。

續傳要守的：斷線時收到的部分留著；位置不對就說服務收到哪裡；只有開上傳的人能接著送；權限收回下一段就擋；
全部收到才核對檢查碼與提交（跟一般上傳一樣進垃圾桶、算用量）；空間從開始就預留；服務重新啟動後讀得回來；
7 天沒動就清掉（一個 byte 都沒送的 24 小時）；正在收的時候取消也放得掉預留；最後一段存進去之前再驗身分；
擁有者以外的人只開不送不能占住空間。
"""

from __future__ import annotations

import hashlib
import io
import os
import threading

import pytest

from arthur_drive_host.api_web import create_web_app
from arthur_drive_host.core import rules
from arthur_drive_host.resumable import ResumableUploads
from arthur_drive_host.storage import NotFound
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
    assert configured.settings.usage_bytes == used_before + len(data) + rules.item_cost(), "新建的資料夾也算"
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
    assert web.head(f"/web/v1/resumable/{upload_id}", headers=owner).status_code == 404, "別人查不到別人的上傳"
    assert web.head(f"/web/v1/resumable/{upload_id}", headers=friend).status_code == 200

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
    configured.settings.set_usage(100 * rules.GB - 10_000, configured.clock())
    assert start(web, headers, "e1.bin", b"a" * 8000).status_code == 201
    second = start(web, headers, "e2.bin", b"b" * 8000)
    assert second.status_code == 507, "第一個還沒傳完，它的大小已經佔著"


def test_cancel_releases(web, configured):
    headers = login(web, OWNER)
    upload_id = start(web, headers, "f.bin", b"abc").json["id"]
    assert configured.storage._reserved == rules.item_cost(3)
    assert web.delete(f"/web/v1/resumable/{upload_id}", headers=headers).json == {"ok": True}
    assert configured.storage._reserved == 0
    assert web.delete(f"/web/v1/resumable/{upload_id}", headers=headers).status_code == 404


def test_cancel_while_receiving_releases_everything_when_the_piece_ends(web, configured, data_dir):
    """取消時那個上傳正在收內容：取消馬上成功；那一段結束時刪掉收到的內容，全域與分享上限的預留都放掉。"""
    (data_dir / "共用").mkdir()
    created = configured.shares.create(("共用",), FRIEND, "editor", actor="test")
    configured.shares.set_quota(created.group_id, 10 * rules.MB, actor="test")
    friend = login(web, FRIEND)
    data = b"x" * (8 * rules.MB)
    upload_id = start(web, friend, "big.bin", data, space=created.space).json["id"]
    pending = configured.resumable.get(upload_id, f"user:{FRIEND}")
    receiving, release = threading.Event(), threading.Event()

    class Slow(io.BytesIO):
        def read(self, size=-1):
            receiving.set()
            release.wait(5)
            return super().read(min(size, 1024))

    ended = []

    def receive():
        try:
            configured.resumable.append(pending, 0, len(data), Slow(data))
        except Exception as exc:  # noqa: BLE001（記下那一段怎麼結束）
            ended.append(exc)

    worker = threading.Thread(target=receive)
    worker.start()
    assert receiving.wait(5)
    cancel = web.delete(f"/web/v1/resumable/{upload_id}", headers=friend)
    assert cancel.status_code == 200 and cancel.json == {"ok": True}, "正在收也取消得了（不是 503 busy）"
    assert web.head(f"/web/v1/resumable/{upload_id}", headers=friend).status_code == 404, "取消後就查不到"
    release.set()
    worker.join(10)
    assert not worker.is_alive()
    assert len(ended) == 1 and isinstance(ended[0], NotFound), "收到一半的那一段知道已經取消"
    assert configured.storage._reserved == 0
    assert not any(configured.folder_quotas._reserved.values()), "分享上限的預留也放掉"
    assert os.listdir(data_dir / ".arthur-drive" / "uploads") == []
    small = b"y" * (3 * rules.MB)
    check = web.post(f"/web/v1/spaces/{created.space}/uploads", json={"path": "other.bin", "size": len(small)}, headers=friend)
    assert check.status_code == 200, check.json


def test_cancel_while_committing_releases_only_once(configured, data_dir):  # noqa: F811
    """提交途中取消：提交照樣完成（已經在存了），預留只放一次（不會變成負的）。"""
    uploads = configured.resumable
    data = b"commit-me"
    pending = uploads.create(
        owner="user:me", actor="web:me", space="drive", path="h.bin", segments=("h.bin",), size=len(data),
        sha256=sha(data), overwrite=False, make_parents=True,
    )
    uploads.append(pending, 0, len(data), io.BytesIO(data))
    original = configured.storage.commit_prepared

    def commit_after_cancel(*args, **kwargs):
        uploads.cancel(pending.id, "user:me")
        return original(*args, **kwargs)

    configured.storage.commit_prepared = commit_after_cancel
    try:
        result = uploads.finish(pending, ("h.bin",))
    finally:
        configured.storage.commit_prepared = original
    assert result["state"] == "created" and (data_dir / "h.bin").read_bytes() == data
    assert configured.storage._reserved == 0
    assert os.listdir(data_dir / ".arthur-drive" / "uploads") == []


@pytest.mark.parametrize("revoke", ["logout_all", "disabled"])
def test_last_piece_rechecks_the_session_before_committing(web, configured, data_dir, monkeypatch, revoke):
    """最後一段送的期間被登出所有裝置或帳號被停用：跟一般上傳一樣不存進去；收到的留著，重新登入後送空的一段就存好。"""
    (data_dir / "共用").mkdir()
    space = share(configured, "共用", FRIEND, "editor")
    friend = login(web, FRIEND)
    data = b"0123456789"
    upload_id = start(web, friend, "新.txt", data, space=space).json["id"]
    assert send(web, friend, upload_id, 0, data[:4]).status_code == 200
    original = configured.resumable.append

    def append_then_revoke(*args, **kwargs):
        result = original(*args, **kwargs)
        if revoke == "logout_all":
            configured.sessions.revoke_all(FRIEND)
        else:
            configured.people.set_disabled(FRIEND, True)
        return result

    monkeypatch.setattr(configured.resumable, "append", append_then_revoke)
    blocked = send(web, friend, upload_id, 4, data[4:])
    assert blocked.status_code in (401, 403), blocked.json
    assert not (data_dir / "共用" / "新.txt").exists(), "身分失效就不存進去"
    monkeypatch.setattr(configured.resumable, "append", original)
    if revoke == "disabled":
        configured.people.set_disabled(FRIEND, False)
    friend = login(web, FRIEND)
    done = web.patch(
        f"/web/v1/resumable/{upload_id}",
        data=b"",
        headers={**friend, "Upload-Offset": str(len(data)), "Content-Type": OCTET},
        environ_overrides={"CONTENT_LENGTH": "0"},  # 測試用的用戶端遇到空的內容不帶 Content-Length
    )
    assert done.status_code == 200 and done.json["done"] is True, done.json
    assert (data_dir / "共用" / "新.txt").read_bytes() == data


def test_others_cannot_reserve_space_by_opening_uploads_they_never_send(web, configured, data_dir):
    """被分享可以編輯（沒設上限）的人開很多個單檔上限大小的上傳、都不送：加起來最多單檔上限的 2 倍。"""
    (data_dir / "共用").mkdir()
    space = share(configured, "共用", FRIEND, "editor")
    friend = login(web, FRIEND)
    configured.settings.quota_gb = 100
    size = configured.settings.others_file_limit_bytes
    replies = [
        web.post(
            f"/web/v1/spaces/{space}/resumable",
            json={"path": f"x{i}.bin", "size": size, "sha256": sha(str(i).encode())},
            headers=friend,
        )
        for i in range(rules.RESUMABLE_PENDING_FACTOR + 3)
    ]
    opened = [reply for reply in replies if reply.status_code == 201]
    refused = [reply for reply in replies if reply.status_code != 201]
    assert len(opened) == rules.RESUMABLE_PENDING_FACTOR
    assert refused and all(r.status_code == 429 and r.json["error"] == "pending_too_large" for r in refused)
    assert configured.storage._reserved == rules.RESUMABLE_PENDING_FACTOR * size
    web.delete(f"/web/v1/resumable/{opened[0].json['id']}", headers=friend)
    again = web.post(
        f"/web/v1/spaces/{space}/resumable", json={"path": "y.bin", "size": size, "sha256": sha(b"y")}, headers=friend
    )
    assert again.status_code == 201, "取消一個就能再開"


def test_owner_is_not_limited_by_the_pending_total(web, configured):
    headers = login(web, OWNER)
    configured.settings.quota_gb = 100
    size = configured.settings.others_file_limit_bytes
    for i in range(rules.RESUMABLE_PENDING_FACTOR + 2):
        reply = web.post(
            "/web/v1/spaces/drive/resumable",
            json={"path": f"o{i}.bin", "size": size, "sha256": sha(str(i).encode())},
            headers=headers,
        )
        assert reply.status_code == 201, reply.json


def test_uploads_that_never_received_anything_expire_after_a_day(configured, data_dir, clock):  # noqa: F811
    uploads = configured.resumable

    def open_one(name, data):
        return uploads.create(
            owner="user:me", actor="web:me", space="drive", path=name, segments=(name,), size=len(data),
            sha256=sha(data), overwrite=False, make_parents=True,
        )

    empty = open_one("empty.bin", b"never-sent")
    started = open_one("started.bin", b"half-sent")
    uploads.append(started, 0, 4, io.BytesIO(b"half"))
    clock.advance(hours=23)
    uploads.append(empty, 0, 0, io.BytesIO(b""))  # 送空的內容不會延長
    assert uploads.purge_expired() == 0
    clock.advance(hours=1, minutes=1)
    assert uploads.purge_expired() == 1, "一個 byte 都沒收到的 24 小時就清掉"
    with pytest.raises(NotFound):
        uploads.get(empty.id, "user:me")
    assert uploads.get(started.id, "user:me").offset == 4, "收到過內容的照 7 天算"
    assert configured.storage._reserved == rules.item_cost(len(b"half-sent"))


def test_opening_a_new_upload_clears_expired_ones_first(configured, clock):  # noqa: F811
    """維護工作一天才跑一次：開新的上傳時先清掉過期的，過期的預留不會擋住新的。"""
    uploads = configured.resumable
    uploads.create(
        owner="user:me", actor="web:me", space="drive", path="old.bin", segments=("old.bin",), size=10,
        sha256=sha(b"0123456789"), overwrite=False, make_parents=True,
    )
    clock.advance(hours=25)
    uploads.create(
        owner="user:me", actor="web:me", space="drive", path="new.bin", segments=("new.bin",), size=5,
        sha256=sha(b"01234"), overwrite=False, make_parents=True,
    )
    assert [item.path for item in uploads._pending.values()] == ["new.bin"]
    assert configured.storage._reserved == rules.item_cost(5)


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
    assert restored.offset == 4 and storage._reserved == rules.item_cost(len(data))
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
