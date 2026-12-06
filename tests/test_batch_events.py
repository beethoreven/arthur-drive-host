"""批次紀錄：同一批（X-Arthur-Batch）的上傳與下載在活動紀錄裡併成一筆，沒帶標頭的照舊每檔一筆。"""

from __future__ import annotations

import hashlib
import uuid
from urllib.parse import quote

import pytest

from arthur_drive_host.api_web import create_web_app
from test_api_web import FRIEND, OWNER, configured, events, login, share  # noqa: F401  (fixtures)

OCTET = "application/offset+octet-stream"


@pytest.fixture
def web(configured):  # noqa: F811
    return create_web_app(configured).test_client()


def batch_headers(root, batch=None):
    return {"X-Arthur-Batch": batch or str(uuid.uuid4()), "X-Arthur-Batch-Root": quote(root, safe="")}


def put(web, headers, path, data):
    return web.put(f"/web/v1/spaces/drive/content/{quote(path)}", data=data, headers=headers)


def test_folder_upload_is_one_event_that_grows(web, configured, data_dir):
    headers = login(web, OWNER)
    batch = batch_headers("旅行")
    assert put(web, {**headers, **batch}, "旅行/a.txt", b"12345").status_code == 201
    assert put(web, {**headers, **batch}, "旅行/日本/b.txt", b"123").status_code == 201
    merged = events(configured, "upload_folder")
    assert len(merged) == 1
    assert merged[0]["path"] == "旅行" and merged[0]["detail"]["count"] == 2 and merged[0]["detail"]["size"] == 8
    assert events(configured, "upload") == []


def test_failed_file_in_a_batch_is_not_counted(web, configured, data_dir):
    headers = login(web, OWNER)
    batch = batch_headers("相片")
    assert put(web, {**headers, **batch}, "相片/a.txt", b"12").status_code == 201
    (data_dir / "相片" / "b.txt").mkdir()  # 同名的資料夾：這個檔案存不進去
    assert put(web, {**headers, **batch}, "相片/b.txt", b"123").status_code >= 400
    merged = events(configured, "upload_folder")
    assert len(merged) == 1 and merged[0]["detail"]["count"] == 1 and merged[0]["detail"]["size"] == 2


def test_without_headers_or_with_a_wrong_root_each_file_is_its_own_event(web, configured, data_dir):
    headers = login(web, OWNER)
    assert put(web, headers, "x/a.txt", b"1").status_code == 201
    bad_root = batch_headers("別的資料夾")
    assert put(web, {**headers, **bad_root}, "x/b.txt", b"2").status_code == 201
    garbage = {"X-Arthur-Batch": "!!", "X-Arthur-Batch-Root": "x"}
    assert put(web, {**headers, **garbage}, "x/c.txt", b"3").status_code == 201
    assert len(events(configured, "upload")) == 3 and events(configured, "upload_folder") == []


def test_two_batches_and_two_people_stay_separate(web, configured, data_dir):
    (data_dir / "共用").mkdir()
    space = share(configured, "共用", role="editor")
    owner, friend = login(web, OWNER), login(web, FRIEND)
    same = str(uuid.uuid4())
    assert put(web, {**owner, **batch_headers("共用", same)}, "共用/a.txt", b"1").status_code == 201
    reply = web.put(f"/web/v1/spaces/{space}/content/{quote('b.txt')}", data=b"22",
                    headers={**friend, **batch_headers("", same)})
    assert reply.status_code == 201
    merged = events(configured, "upload_folder")
    assert len(merged) == 2
    assert {row["path"] for row in merged} == {"共用"}


def test_resumable_upload_remembers_the_batch(web, configured, data_dir):
    headers = login(web, OWNER)
    batch = batch_headers("影片")
    for name, data in (("a.bin", b"hello"), ("b.bin", b"world!")):
        reply = web.post("/web/v1/spaces/drive/resumable", headers={**headers, **batch},
                         json={"path": f"影片/{name}", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        assert reply.status_code == 201, reply.json
        upload_id = reply.json["id"]
        done = web.patch(f"/web/v1/resumable/{upload_id}", data=data,
                         headers={**headers, "Upload-Offset": "0", "Content-Type": OCTET})
        assert done.status_code == 200 and done.json["done"] is True
    merged = events(configured, "upload_folder")
    assert len(merged) == 1 and merged[0]["detail"] == {"count": 2, "size": 11}


def test_app_batch_download_is_one_event(web, configured, data_dir):
    (data_dir / "文件").mkdir()
    (data_dir / "文件" / "a.txt").write_bytes(b"abc")
    (data_dir / "文件" / "b.txt").write_bytes(b"defg")
    headers = login(web, OWNER)
    batch = batch_headers("文件")
    for name in ("a.txt", "b.txt"):
        ticket = web.post("/web/v1/spaces/drive/tickets", json={"path": f"文件/{name}"}, headers={**headers, **batch})
        assert web.get(ticket.json["url"]).status_code == 200
    merged = events(configured, "download_batch")
    assert len(merged) == 1 and merged[0]["path"] == "文件" and merged[0]["detail"]["count"] == 2
    assert merged[0]["detail"]["size"] == 7 and events(configured, "download") == []


def test_batch_older_than_a_day_starts_a_new_event(configured, clock):
    from arthur_drive_host.db import BATCH, Batch

    token = BATCH.set(Batch("abcdefgh-1", "x"))
    try:
        configured.events.record("web:a", "upload", "x/1", size=1)
        clock.advance(hours=25)
        configured.events.record("web:a", "upload", "x/2", size=1)
    finally:
        BATCH.reset(token)
    assert len(events(configured, "upload_folder")) == 2
