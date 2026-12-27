"""私人入口的 API：用 Flask 的測試用戶端直接呼叫（不經過網路）。"""

from __future__ import annotations

import hashlib
import io

import pytest

from arthur_drive_host.api_program import create_program_app
from arthur_drive_host.authz import Apps
from arthur_drive_host.core import rules


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def key(service):
    _, key = Apps(service.db).create("diary")
    return key


@pytest.fixture
def client(service):
    return create_program_app(service).test_client()


@pytest.fixture
def auth(key):
    return {"Authorization": f"Bearer {key}", "User-Agent": "arthur-drive-client/test"}


def upload(client, auth, path: str, data: bytes, digest: str | None = None):
    headers = {**auth, "X-Arthur-Sha256": digest or sha(data)}
    return client.put(f"/api/v1/content/{path}", data=data, headers=headers)


# ---------------------------------------------------------------- 身分


def test_wrong_keys_on_the_private_entrance_are_logged_with_a_cap(service):
    """一直送錯的金鑰：每分鐘最多記幾筆，其餘只計數、併進下一筆，不會讓這台一直寫磁碟（tells_check 2026-12-18）。"""
    client = create_program_app(service, rejections_per_minute=3).test_client()
    for _ in range(8):
        assert client.get("/api/v1/hello", headers={"Authorization": "Bearer ad_wrong"}).status_code == 401
    rejected = [event for event in service.events.recent(50) if event["action"] == "rejected"]
    assert len(rejected) == 3


def test_requests_without_key_are_rejected(client, service):
    response = client.get("/api/v1/hello", headers={"User-Agent": "arthur-drive-host-doctor/0.1.0"})
    assert response.status_code == 401 and response.json["error"] == "unauthorized"
    assert response.headers["WWW-Authenticate"].startswith("Bearer")
    [event] = service.events.recent(1)
    assert event["action"] == "rejected" and event["detail"]["client"] == "arthur-drive-host-doctor/0.1.0", (
        "紀錄裡看得出是誰被拒絕（例如 doctor 自己的檢查）"
    )


def test_rejection_record_caps_header_lengths(client, service):
    """沒金鑰的請求寫進紀錄的標頭有長度上限，不能靠亂填的標頭把紀錄撐大。"""
    client.get("/api/v1/hello", headers={"User-Agent": "u" * 5000, "Tailscale-User-Login": "x" * 5000})
    [event] = service.events.recent(1)
    assert len(event["detail"]["client"]) == 200 and len(event["detail"]["tailnet_user"]) == 200


def test_unknown_routes_need_key_first(client, auth):
    assert client.get("/api/v1/nothing").status_code == 401, "沒金鑰的人看不出有哪些路由"
    response = client.get("/api/v1/nothing", headers=auth)
    assert response.status_code == 404 and response.json["error"] == "no_route", "跟「檔案不存在」分開"


def test_disabled_app_is_rejected_on_next_request(client, auth, service):
    assert client.get("/api/v1/hello", headers=auth).status_code == 200
    Apps(service.db).set_enabled("diary", False)
    assert client.get("/api/v1/hello", headers=auth).status_code == 401


def test_hello(client, auth, service):
    response = client.get("/api/v1/hello", headers=auth)
    body = response.json
    assert body["service"] == "arthur-drive" and body["protocol"] == 1
    assert body["app"] == "diary" and body["root"] == "apps/diary"
    assert body["windows"] and body["windows"][0]["start"].endswith("Z")
    assert set(body["usage"]) == {"used", "quota", "over_quota"}
    assert response.headers["Cache-Control"] == "no-store"
    app = Apps(service.db).get("diary")
    assert app.last_client == "arthur-drive-client/test" and app.last_seen_at


# ---------------------------------------------------------------- 上傳


def test_precheck(client, auth):
    body = {"path": "notes/a.txt", "size": 3, "sha256": sha(b"abc")}
    assert client.post("/api/v1/uploads", json=body, headers=auth).json == {"action": "upload"}
    upload(client, auth, "notes/a.txt", b"abc")
    assert client.post("/api/v1/uploads", json=body, headers=auth).json == {"action": "skip", "reason": "identical"}


@pytest.mark.parametrize(
    "body",
    [
        {"path": "a.txt", "size": -1, "sha256": "0" * 64},
        {"path": "a.txt", "size": True, "sha256": "0" * 64},
        {"path": "a.txt", "size": 1, "sha256": "XYZ"},
        {"path": "", "size": 1, "sha256": "0" * 64},
        {"size": 1, "sha256": "0" * 64},
        ["not", "an", "object"],
    ],
)
def test_precheck_validates_body(client, auth, body):
    response = client.post("/api/v1/uploads", json=body, headers=auth)
    assert response.status_code == 400 and response.json["error"] == "bad_request"


def test_upload_create_replace_unchanged(client, auth, data_dir, service):
    first = upload(client, auth, "2026/report.txt", b"version 1")
    assert first.status_code == 201 and first.json["state"] == "created"
    assert first.json["path"] == "2026/report.txt", "回傳的是程式看到的相對路徑"
    assert (data_dir / "apps" / "diary" / "2026" / "report.txt").read_bytes() == b"version 1"
    same = upload(client, auth, "2026/report.txt", b"version 1")
    assert same.status_code == 200 and same.json["state"] == "unchanged"
    changed = upload(client, auth, "2026/report.txt", b"version 2")
    assert changed.status_code == 200 and changed.json["state"] == "replaced"
    assert service.storage.trash_list()[0]["deleted_by"] == "app:diary"


def test_upload_checksum_mismatch(client, auth, data_dir):
    response = upload(client, auth, "bad.txt", b"content", digest=sha(b"other"))
    assert response.status_code == 422 and response.json["error"] == "checksum_mismatch"
    assert not (data_dir / "apps" / "diary" / "bad.txt").exists()


def test_upload_requires_checksum_header(client, auth):
    response = client.put("/api/v1/content/a.txt", data=b"abc", headers=auth)
    assert response.status_code == 400
    assert response.headers.get("Connection") == "close", "內容沒讀就拒絕，要關掉連線"


def test_upload_requires_content_length(client, auth):
    response = client.put(
        "/api/v1/content/a.txt",
        input_stream=io.BytesIO(b"abc"),
        headers={**auth, "X-Arthur-Sha256": sha(b"abc"), "Transfer-Encoding": "chunked"},
    )
    assert response.status_code == 411 and response.json["error"] == "length_required"
    assert response.headers.get("Connection") == "close"


def test_upload_over_quota_is_rejected_before_reading(client, auth, service):
    service.settings.quota_gb = 100
    service.settings.add_usage(100 * rules.GB)
    response = upload(client, auth, "big.bin", b"x" * 10)
    assert response.status_code == 507 and response.json["error"] == "quota_exceeded"
    assert response.headers.get("Connection") == "close"
    precheck = client.post("/api/v1/uploads", json={"path": "big.bin", "size": 10, "sha256": sha(b"x" * 10)}, headers=auth)
    assert precheck.status_code == 507


def test_successful_upload_keeps_connection(client, auth):
    response = upload(client, auth, "ok.txt", b"abc")
    assert "Connection" not in response.headers


# ---------------------------------------------------------------- 下載


def test_download_full_and_headers(client, auth):
    upload(client, auth, "docs/報告.pdf", b"0123456789")
    response = client.get("/api/v1/content/docs/報告.pdf", headers=auth)
    assert response.status_code == 200 and response.data == b"0123456789"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Content-Security-Policy"] == "sandbox"
    assert response.headers["Content-Type"] == "application/octet-stream"
    disposition = response.headers["Content-Disposition"]
    assert disposition.startswith("attachment") and "filename*=UTF-8''%E5%A0%B1%E5%91%8A.pdf" in disposition
    assert response.headers["Accept-Ranges"] == "bytes" and response.headers["ETag"]


def test_download_range_and_if_range(client, auth):
    upload(client, auth, "f.bin", b"0123456789")
    etag = client.get("/api/v1/content/f.bin", headers=auth).headers["ETag"]
    part = client.get("/api/v1/content/f.bin", headers={**auth, "Range": "bytes=4-", "If-Range": etag})
    assert part.status_code == 206 and part.data == b"456789"
    assert part.headers["Content-Range"] == "bytes 4-9/10"
    upload(client, auth, "f.bin", b"changed content")
    stale = client.get("/api/v1/content/f.bin", headers={**auth, "Range": "bytes=4-", "If-Range": etag})
    assert stale.status_code == 200 and stale.data == b"changed content", "檔案換了就從頭給，不能接錯"


def test_downloads_end_their_transfer_exactly_once(client, auth, service):
    upload(client, auth, "f.bin", b"0123456789")
    with client.get("/api/v1/content/f.bin", headers=auth) as first:
        etag = first.headers["ETag"]
    service.activity.begin()  # 另一個還在進行的傳輸
    responses = [
        client.get("/api/v1/content/f.bin", headers=auth),
        client.get("/api/v1/content/f.bin", headers={**auth, "Range": "bytes=4-"}),
        client.get("/api/v1/content/f.bin", headers={**auth, "If-None-Match": etag}),
        client.head("/api/v1/content/f.bin", headers=auth),
    ]
    for response in responses:
        response.get_data()
        response.close()
    assert [response.status_code for response in responses] == [200, 206, 304, 200]
    assert service.activity.active == 1, "下載結束剛好算一次：不會一直撐著不睡，也不會提早放掉別的傳輸"


def test_downloads_that_send_content_are_recorded(client, auth, service):
    upload(client, auth, "f.bin", b"0123456789")
    etag = client.get("/api/v1/content/f.bin", headers=auth).headers["ETag"]
    client.get("/api/v1/content/f.bin", headers={**auth, "Range": "bytes=4-"})
    client.get("/api/v1/content/f.bin", headers={**auth, "If-None-Match": etag})
    client.head("/api/v1/content/f.bin", headers=auth)
    client.get("/api/v1/content/f.bin", headers={**auth, "Range": "bytes=50-"})
    [event] = [event for event in service.events.recent(20) if event["action"] == "download"]
    assert (event["actor"], event["path"], event["detail"]["size"]) == ("app:diary", "apps/diary/f.bin", 10)
    assert event["detail"]["count"] == 2, "完整下載與續傳各算一次、併成一筆；304、HEAD、416 沒有送內容，不算"


def test_download_range_not_satisfiable(client, auth):
    upload(client, auth, "f.bin", b"0123456789")
    response = client.get("/api/v1/content/f.bin", headers={**auth, "Range": "bytes=50-"})
    assert response.status_code == 416 and response.headers["Content-Range"] == "bytes */10"


def test_download_errors(client, auth):
    missing = client.get("/api/v1/content/missing.txt", headers=auth)
    assert missing.status_code == 404 and missing.json["message"] == "找不到：missing.txt", "位置從程式的根資料夾寫起"
    upload(client, auth, "dir/a.txt", b"x")
    assert client.get("/api/v1/content/dir", headers=auth).status_code == 409


# ---------------------------------------------------------------- 清單與刪除


def test_entries(client, auth):
    empty = client.get("/api/v1/entries", headers=auth).json
    assert empty == {"type": "dir", "path": "", "entries": []}, "根資料夾還沒建立時是空的清單"
    upload(client, auth, "2026/a.txt", b"abc")
    listing = client.get("/api/v1/entries/2026", headers=auth).json
    assert listing["type"] == "dir" and [entry["name"] for entry in listing["entries"]] == ["a.txt"]
    stat = client.get("/api/v1/entries/2026/a.txt?sha256=1", headers=auth).json
    assert stat["type"] == "file" and stat["size"] == 3 and stat["sha256"] == sha(b"abc")
    assert stat["path"] == "2026/a.txt"
    assert client.get("/api/v1/entries/nope", headers=auth).status_code == 404


def test_delete(client, auth, service):
    upload(client, auth, "a.txt", b"abc")
    response = client.delete("/api/v1/entries/a.txt", headers=auth)
    assert response.status_code == 200 and response.json["trashed"] is True
    assert service.storage.trash_list()[0]["original_path"] == "apps/diary/a.txt"
    assert client.delete("/api/v1/entries/a.txt", headers=auth).status_code == 404


# ---------------------------------------------------------------- 路徑攻擊


@pytest.mark.parametrize(
    "path",
    ["../escape.txt", "a/../../escape.txt", "a//b.txt", "a%5Cb.txt", "CON.txt", "a.txt:stream", "trailing."],
)
def test_bad_paths_are_rejected(client, auth, path):
    for response in (
        client.get(f"/api/v1/content/{path}", headers=auth),
        upload(client, auth, path, b"x"),
        client.delete(f"/api/v1/entries/{path}", headers=auth),
    ):
        assert response.status_code == 400, f"{path} 應該被拒絕，實際 {response.status_code}"
        assert response.json["error"] == "bad_path"


def test_whole_drive_app_cannot_reach_internal_dir(client, service):
    _, key = Apps(service.db).create("all", "/")
    auth = {"Authorization": f"Bearer {key}"}
    for path in (".arthur-drive/trash", ".ARTHUR-DRIVE/tmp/x"):
        response = client.get(f"/api/v1/entries/{path}", headers=auth)
        assert response.status_code == 403 and response.json["error"] == "forbidden"
    names = [entry["name"] for entry in client.get("/api/v1/entries", headers=auth).json["entries"]]
    assert ".arthur-drive" not in names
