"""公開與私人入口在真的伺服器上（cheroot、真的連線）怎麼對待太大、沒說長度、占著不放的請求。

用原始的 socket 送：Flask 的測試用戶端不經過 cheroot，看不出內容是在哪一步被讀進記憶體的。
"""

from __future__ import annotations

import concurrent.futures
import io
import json
import socket
import threading
import time
from urllib.parse import quote

import pytest
from PIL import Image

from arthur_drive_host.api_program import create_program_app
from arthur_drive_host.api_web import create_web_app
from arthur_drive_host.core import rules
from arthur_drive_host.server import MAX_HEADER_BYTES, HttpServer
from arthur_drive_host.service import PublicEntrance
from test_api_web import FRIEND, OWNER, configured, photos, share  # noqa: F401  (fixtures)

QUICK = 3.0
"""秒。要「馬上」回應的上限：伺服器等內容的話，會等到連線逾時（這裡設 5 秒）。"""


@pytest.fixture
def entrances(configured):
    """跟服務實際開的同一個組合：公開入口（網頁＋程式）與私人入口（程式）。"""
    public = HttpServer(
        PublicEntrance(create_web_app(configured), create_program_app(configured, public=True)),
        "127.0.0.1", 0, name="public", threads=rules.PUBLIC_THREADS, timeout=5,
    )
    private = HttpServer(create_program_app(configured), "127.0.0.1", 0, name="private", threads=4, timeout=5)
    ports = {"public": public.start(), "private": private.start()}
    yield ports
    public.stop()
    private.stop()


@pytest.fixture
def key(configured):
    _, key = configured.apps.create("diary")
    configured.apps.set_public("diary", True, quota_bytes=rules.LINK_QUOTA_MIN_BYTES)
    return key


def exchange(port: int, request: bytes, *, wait: float = 15.0) -> tuple[int, dict[str, str], bytes, float]:
    """送出 request，讀一個回應。回傳 (狀態碼, 標頭, 內容, 花了幾秒)。"""
    with socket.create_connection(("127.0.0.1", port), timeout=wait) as sock:
        started = time.monotonic()
        sock.sendall(request)
        received = b""
        while b"\r\n\r\n" not in received:
            chunk = sock.recv(65536)
            assert chunk, f"沒有回應就斷線了：{received!r}"
            received += chunk
        elapsed = time.monotonic() - started
        head, _, body = received.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        headers = {name.lower(): value.strip() for name, _, value in (line.partition(":") for line in lines[1:])}
        length = int(headers.get("content-length", 0))
        while len(body) < length:
            chunk = sock.recv(65536)
            if not chunk:
                break
            body += chunk
    return int(lines[0].split(" ")[1]), headers, body, elapsed


def head(method: str, path: str, *headers: str) -> bytes:
    return "\r\n".join([f"{method} {path} HTTP/1.1", "Host: test", *headers, "", ""]).encode("latin-1")


@pytest.mark.parametrize(
    ("entrance", "path", "with_key"),
    [("public", "/web/v1/auth/login", False), ("public", "/api/v1/uploads", True), ("private", "/api/v1/uploads", True)],
)
def test_a_body_without_a_length_is_refused_before_it_is_read(entrances, key, entrance, path, with_key):
    credentials = [f"Authorization: Bearer {key}"] if with_key else []
    # 說這一段有 1 GB，只送一點點：服務要在等它送完之前就回應。
    request = head("POST", path, *credentials, "Transfer-Encoding: chunked") + b"40000000\r\n" + b"x" * 1024
    status, headers, body, elapsed = exchange(entrances[entrance], request)
    assert status == 411 and json.loads(body)["error"] == "length_required"
    assert headers["connection"] == "close", "沒讀的內容不能留給同一條連線的下一個請求"
    assert elapsed < QUICK


def test_an_empty_body_without_a_length_still_works_where_no_body_is_needed(entrances):
    status, headers, _body, _elapsed = exchange(
        entrances["public"], head("POST", "/web/v1/auth/logout", "Transfer-Encoding: chunked") + b"0\r\n\r\n"
    )
    assert status == 200 and headers["connection"] == "close"


def test_a_body_nobody_reads_is_not_collected_first(entrances):
    """不需要內容的 API 收到一大包內容：直接回應、關掉連線，不先收完。"""
    request = head("GET", "/web/v1/ping", f"Content-Length: {2**30}") + b"x" * 1024
    status, headers, _body, elapsed = exchange(entrances["public"], request)
    assert status == 200 and headers["connection"] == "close" and elapsed < QUICK


def test_ordinary_requests_keep_the_connection(entrances):
    body = json.dumps({"credential": "forged"}).encode()
    request = head("POST", "/web/v1/auth/login", "Content-Type: application/json", f"Content-Length: {len(body)}") + body
    status, headers, _body, _elapsed = exchange(entrances["public"], request)
    assert status == 401 and "connection" not in headers


def test_headers_have_a_size_limit(entrances):
    status, headers, _body, _elapsed = exchange(
        entrances["public"], head("GET", "/web/v1/ping", "X-Filler: " + "x" * MAX_HEADER_BYTES)
    )
    assert status == 413 and headers["connection"] == "close"


# ---------------------------------------------------------------- 同時處理中的上限


def bearer(service, email: str) -> str:
    _, token = service.sessions.create(email, "test")
    return f"Authorization: Bearer {token}"


@pytest.fixture
def album(configured, photos):
    """一條公開連結（相片資料夾）。"""
    return configured.links.create(("相片",), expires_at=None, actor="test")


def visitor(link, address: str = "203.0.113.7") -> list[str]:
    """從公開連結來的請求（Funnel 把訪客的位址放在 X-Forwarded-For）。"""
    return [f"X-Arthur-Link: {link.code}", f"X-Forwarded-For: {address}"]


def wait_until_idle(service, seconds: float = 5.0) -> dict:
    """等占著的名額都放掉，回傳最後還占著的（應該是空的）。"""
    deadline = time.monotonic() + seconds
    while service.public_slots.active() and time.monotonic() < deadline:
        time.sleep(0.02)
    return service.public_slots.active()


def first_done(replies, count: int) -> list:
    """最先回來的 count 個回應。"""
    done = []
    for reply in concurrent.futures.as_completed(replies, timeout=10):
        done.append(reply.result())
        if len(done) == count:
            break
    return done


def test_slow_requests_from_a_link_leave_room_for_everyone_else(entrances, configured, album, monkeypatch):
    """拿著一條連結、從很多位址同時送很久的搜尋：超過的立刻拿到 busy，其他人與擁有者的請求照常。"""
    release = threading.Event()

    def slow_search(_target, _query, **_options):
        release.wait(20)
        return {"results": [], "truncated": False}

    monkeypatch.setattr(configured.storage, "search", slow_search)
    port, sent, refused = entrances["public"], 40, 40 - rules.HEAVY_PER_GROUP
    friend_space = share(configured, "相片")
    with concurrent.futures.ThreadPoolExecutor(sent) as pool:
        replies = [
            pool.submit(
                exchange, port, head("GET", "/web/v1/spaces/link/search?q=a", *visitor(album, f"203.0.113.{n}")), wait=25
            )
            for n in range(sent)
        ]
        try:
            for status, headers, body, elapsed in first_done(replies, refused):
                assert status == 503 and json.loads(body)["error"] == "busy" and elapsed < QUICK
                assert headers["retry-after"] == str(rules.BUSY_RETRY_SECONDS)
            for space, email in ((friend_space, FRIEND), ("drive", OWNER)):
                status, _headers, _body, elapsed = exchange(
                    port, head("GET", f"/web/v1/spaces/{space}/entries", bearer(configured, email))
                )
                assert status == 200 and elapsed < QUICK, f"{email} 的清單被卡住了"
        finally:
            release.set()
        assert sorted(reply.result()[0] for reply in replies) == [200] * rules.HEAVY_PER_GROUP + [503] * refused
    assert wait_until_idle(configured) == {}


def test_every_way_a_response_can_end_gives_the_slot_back(entrances, configured, album, photos, monkeypatch):
    """名額沒放掉的話，那條連結會一直拿到 busy 到服務重新啟動為止：每一種結束的方式都要放。"""
    size = 30_000_000  # 比兩邊的緩衝區大很多：對方不收，就停在送到一半
    (photos / "大.bin").write_bytes(b"x" * size)
    port, who = entrances["public"], visitor(album)

    def ticket() -> str:
        body = json.dumps({"path": "大.bin"}).encode()
        status, _headers, reply, _elapsed = exchange(
            port, head("POST", "/web/v1/spaces/link/tickets", *who, f"Content-Length: {len(body)}") + body
        )
        assert status == 200
        return json.loads(reply)["url"]

    status, headers, body, _elapsed = exchange(port, head("GET", "/web/v1/spaces/link/content/a.jpg", *who))
    assert status == 200 and body == b"jpeg-bytes" and wait_until_idle(configured) == {}, "一般的回應"
    status, *_ = exchange(
        port, head("GET", "/web/v1/spaces/link/content/a.jpg", *who, f"If-None-Match: {headers['etag']}")
    )
    assert status == 304 and wait_until_idle(configured) == {}
    with socket.create_connection(("127.0.0.1", port), timeout=15) as sock:
        sock.sendall(head("HEAD", "/web/v1/spaces/link/content/a.jpg", *who))
        assert sock.recv(4096).startswith(b"HTTP/1.1 200")
    assert wait_until_idle(configured) == {}, "HEAD"
    status, *_ = exchange(port, head("GET", ticket(), *who, f"Range: bytes={size}-"))
    assert status == 416 and wait_until_idle(configured) == {}

    def broken(*_args, **_options):
        raise RuntimeError("測試用的錯誤")

    monkeypatch.setattr(configured.storage, "search", broken)
    status, *_ = exchange(port, head("GET", "/web/v1/spaces/link/search?q=a", *who))
    assert status == 500 and wait_until_idle(configured) == {}, "處理時出錯"

    with socket.create_connection(("127.0.0.1", port), timeout=15) as sock:
        sock.sendall(head("GET", ticket(), *who))
        assert sock.recv(1000).startswith(b"HTTP/1.1 200")
        time.sleep(0.2)
        held = configured.public_slots.active()
        assert held["others"] == 1 and held["heavy"] == 1, "還在送的時候一直占著"
    assert wait_until_idle(configured) == {}, "下載到一半斷線"
    assert configured.activity.active == 0, "「傳輸中」的計數也歸零，電腦才睡得著"


def test_a_person_with_too_many_downloads_is_told_before_the_ticket_is_used(entrances, configured, album, photos):
    (photos / "大.bin").write_bytes(b"x" * 30_000_000)
    port = entrances["public"]
    body = json.dumps({"path": "大.bin"}).encode()

    def ask(who):
        request = head("POST", "/web/v1/spaces/link/tickets", *who, f"Content-Length: {len(body)}") + body
        status, headers, reply, _elapsed = exchange(port, request)
        return status, headers, json.loads(reply)

    open_downloads = []
    try:
        for _ in range(rules.HEAVY_KINDS["download"]):
            status, _headers, reply = ask(visitor(album))
            assert status == 200
            sock = socket.create_connection(("127.0.0.1", port), timeout=15)
            open_downloads.append(sock)
            sock.sendall(head("GET", reply["url"], *visitor(album)))
            assert sock.recv(1000).startswith(b"HTTP/1.1 200")
        status, headers, reply = ask(visitor(album))
        assert status == 503 and reply["error"] == "busy" and headers["retry-after"]
        assert ask(visitor(album, "198.51.100.9"))[0] == 200, "同一條公開連結的另一個人不受影響"
    finally:
        for sock in open_downloads:
            sock.close()
    assert wait_until_idle(configured) == {}
    assert ask(visitor(album))[0] == 200


def test_quick_requests_and_finished_thumbnails_need_no_slot(entrances, configured, album, photos, monkeypatch):
    """名額用完時：網頁打開時問的、清單、做過的縮圖照樣回；沒做過的縮圖才要等。"""
    image = io.BytesIO()
    Image.new("RGB", (640, 320), (200, 30, 30)).save(image, "PNG")
    (photos / "一.png").write_bytes(image.getvalue())
    (photos / "二.png").write_bytes(image.getvalue())
    port, who = entrances["public"], visitor(album)

    def get(path):
        return exchange(port, head("GET", path, *who))[0]

    first = "/web/v1/spaces/link/thumbnail/" + quote("一.png")
    assert get(first) == 200
    monkeypatch.setattr(rules, "HEAVY_CONCURRENT", 0)
    assert get(first) == 200 and get("/web/v1/spaces/link/thumbnail/" + quote("二.png")) == 503
    assert get("/web/v1/spaces/link/entries") == 200
    monkeypatch.setattr(rules, "OTHERS_CONCURRENT", 0)
    assert get("/web/v1/spaces/link/entries") == 503
    assert get("/web/v1/ping") == 200 and get("/web/v1/link") == 200
