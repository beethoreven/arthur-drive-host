"""公開與私人入口在真的伺服器上（cheroot、真的連線）怎麼對待太大、沒說長度、占著不放的請求。

用原始的 socket 送：Flask 的測試用戶端不經過 cheroot，看不出內容是在哪一步被讀進記憶體的。
"""

from __future__ import annotations

import json
import socket
import time

import pytest

from arthur_drive_host.api_program import create_program_app
from arthur_drive_host.api_web import create_web_app
from arthur_drive_host.core import rules
from arthur_drive_host.server import MAX_HEADER_BYTES, HttpServer
from arthur_drive_host.service import PublicEntrance
from test_api_web import configured  # noqa: F401  (fixture)

QUICK = 1.5
"""秒。要「馬上」回應的上限：伺服器等內容的話，會等到連線逾時（這裡設 5 秒）。"""


@pytest.fixture
def entrances(configured):
    """跟服務實際開的同一個組合：公開入口（網頁＋程式）與私人入口（程式）。"""
    public = HttpServer(
        PublicEntrance(create_web_app(configured), create_program_app(configured, public=True)),
        "127.0.0.1", 0, name="public", threads=4, timeout=5,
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


def exchange(port: int, request: bytes, *, wait: float = 4.0) -> tuple[int, dict[str, str], bytes, float]:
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
