"""端對端：公開入口經過真的伺服器（cheroot）與真的連線。網頁的功能在 tests/test_api_web.py 用測試用戶端測；
這裡只測要真的連線才看得出來的事：入口之間沒有混到路由、沒登入的上傳不等內容送完就拒絕。"""

from __future__ import annotations

import http.client
import json
import socket
import time

import pytest
from e2e_harness import APP

pytestmark = pytest.mark.e2e

MB = 1024 * 1024


def public_port(cloud) -> int:
    return int(json.loads((cloud.home / "runtime.json").read_text(encoding="utf-8"))["public_port"])


def get(port: int, path: str, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", path, headers=headers or {})
        reply = conn.getresponse()
        return reply.status, json.loads(reply.read() or b"{}")
    finally:
        conn.close()


def test_public_entrance_has_web_and_keyed_program_routes_but_no_admin(cloud):
    port = public_port(cloud)
    status, body = get(port, "/web/v1/ping")
    assert status == 503 and body["error"] == "public_disabled", "公開入口的總開關預設關著"
    cloud.host("settings", "set", "public_enabled", "on")
    status, body = get(port, "/web/v1/ping")
    assert status == 200 and body["service"] == "arthur-drive"
    status, body = get(port, "/admin/v1/ping")
    assert status == 404 and body["error"] == "no_route", "公開入口裡根本沒有管理的路由"

    key = {"Authorization": f"Bearer {cloud.key}"}
    assert get(port, "/api/v1/hello")[0] == 401, "程式的 API 沒帶金鑰一律先拒絕"
    status, body = get(port, "/api/v1/hello", key)
    assert status == 403 and body["error"] == "public_not_allowed", "程式預設不能從網際網路連"
    cloud.host("app", "public-on", APP, "--quota-gb", "1")
    status, body = get(port, "/api/v1/hello", key)
    assert status == 200 and body["entrance"] == "public" and body["app"] == APP
    assert get(cloud.service.port, "/web/v1/ping")[0] == 401, "私人入口沒帶金鑰一律先拒絕"
    status, body = get(cloud.service.port, "/web/v1/ping", {"Authorization": f"Bearer {cloud.key}"})
    assert status == 404 and body["error"] == "no_route", "私人入口裡也沒有網頁的路由"


def test_anonymous_upload_is_refused_before_the_body_arrives(cloud):
    """只送標頭、宣稱有 100 MB：服務要馬上回 401 並關掉連線，不能等內容。"""
    cloud.host("settings", "set", "public_enabled", "on")
    request = (
        b"PUT /web/v1/spaces/drive/content/big.bin HTTP/1.1\r\n"
        b"Host: cloud-box.example.ts.net\r\n"
        b"Content-Length: %d\r\n\r\n" % (100 * MB)
    )
    started = time.monotonic()
    with socket.create_connection(("127.0.0.1", public_port(cloud)), timeout=10) as sock:
        sock.sendall(request)
        reply = b""
        while b"\r\n\r\n" not in reply:
            chunk = sock.recv(65536)
            if not chunk:
                break
            reply += chunk
    elapsed = time.monotonic() - started
    status_line, *headers = reply.split(b"\r\n\r\n")[0].decode("latin-1").split("\r\n")
    assert status_line.startswith("HTTP/1.1 401"), reply[:300]
    assert "connection: close" in [header.lower() for header in headers]
    assert elapsed < 5, f"等了 {elapsed:.1f} 秒：服務在等內容送完"
    assert not (cloud.data / "big.bin").exists()
