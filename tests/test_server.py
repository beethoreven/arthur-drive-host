"""cheroot 伺服器：被拒絕的上傳要馬上拿到回應，不能先被收完內容。

這是設計時查到的行為（cheroot 送出回應前會把沒讀完的內容讀掉），在這裡實際驗證：
用原始的 socket 只送標頭、不送內容，看回應多快回來。
"""

from __future__ import annotations

import socket
import time

import pytest
from cheroot import wsgi

from arthur_drive_host.server import HttpServer


def reject_upload(environ, start_response):
    start_response(
        "507 Insufficient Storage",
        [("Content-Type", "application/json"), ("Content-Length", "2"), ("Connection", "close")],
    )
    return [b"{}"]


def send_headers_only(port: int, declared: int, wait: float) -> tuple[bytes, float]:
    with socket.create_connection(("127.0.0.1", port), timeout=wait) as sock:
        sock.sendall(f"PUT /x HTTP/1.1\r\nHost: test\r\nContent-Length: {declared}\r\n\r\n".encode("ascii"))
        sock.sendall(b"x" * 1024)  # 只送一點點，其餘的永遠不送
        started = time.monotonic()
        received = b""
        try:
            while b"\r\n\r\n" not in received:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                received += chunk
        except (TimeoutError, ConnectionError):
            pass
        return received, time.monotonic() - started


@pytest.fixture
def server():
    started: list[HttpServer] = []

    def start(gateway=None, timeout: int = 3) -> int:
        http = HttpServer(reject_upload, "127.0.0.1", 0, name="test", threads=2, timeout=timeout)
        if gateway is not None:
            http._server.gateway = gateway
        started.append(http)
        return http.start()

    yield start
    for http in started:
        http.stop()


def test_rejection_is_immediate(server):
    port = server()
    received, elapsed = send_headers_only(port, 100 * 1024 * 1024, wait=10)
    assert received.startswith(b"HTTP/1.1 507"), f"應該馬上拿到 507，實際收到 {received[:60]!r}"
    assert elapsed < 1.5, f"回應花了 {elapsed:.2f} 秒，像是在等內容"


def test_plain_cheroot_waits_for_the_body(server):
    """對照組：不改 gateway 時，cheroot 會先等內容，直到逾時（這是需要改的理由）。"""
    port = server(gateway=wsgi.Gateway_10, timeout=2)
    received, elapsed = send_headers_only(port, 100 * 1024 * 1024, wait=10)
    assert not received.startswith(b"HTTP/1.1 507") or elapsed >= 1.5, (
        "原本的 cheroot 會等內容；如果這個測試失敗，代表 cheroot 改了行為，CloseAwareGateway 可能可以拿掉"
    )


def test_server_reports_actual_port_and_stops(server):
    port = server()
    assert port > 0
    with socket.create_connection(("127.0.0.1", port), timeout=2):
        pass
