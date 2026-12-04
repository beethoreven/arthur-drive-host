"""HTTP 伺服器：cheroot，只聽 127.0.0.1。

選 cheroot 而不是 Waitress：Waitress 會先把整個請求內容收下來才交給程式（Flask
文件原文：full request data is always buffered），被拒絕的大檔上傳也會被白白收完。
cheroot 把內容串流交給程式，可以先驗身分、先查空間再讀。
"""

from __future__ import annotations

import logging
import threading

from cheroot import wsgi

log = logging.getLogger(__name__)
cheroot_log = logging.getLogger("arthur_drive_host.cheroot")

SERVER_NAME = "arthur-drive"


class CloseAwareGateway(wsgi.Gateway_10):
    """應用程式回 Connection: close 時，cheroot 不要先把沒讀完的請求內容收完。

    cheroot 在送出回應標頭之前，會把請求裡還沒讀的內容整個讀掉（免得同一條連線上
    的下一個請求讀到垃圾），只有它自己決定關閉連線（例如 413）時才跳過。應用程式
    自己加的 Connection: close 不會讓它跳過，於是被拒絕的大檔上傳還是會被收完。
    這裡在應用程式回 Connection: close 時，告訴 cheroot 這條連線要關。
    """

    def start_response(self, status, headers, exc_info=None):
        writer = super().start_response(status, headers, exc_info)
        for name, value in headers:
            if name.lower() == "connection" and "close" in value.lower():
                self.req.close_connection = True
        return writer


class PortUnavailable(OSError):
    """埠號開不起來（多半是被別的程式占用）。"""


class HttpServer:
    def __init__(self, app, host: str, port: int, *, name: str, threads: int = 16, timeout: int = 60) -> None:
        self.name = name
        self._port = port
        self._server = wsgi.Server(
            (host, port),
            app,
            numthreads=threads,
            max=threads,
            server_name=SERVER_NAME,
            timeout=timeout,
            shutdown_timeout=5,
        )
        self._server.gateway = CloseAwareGateway
        self._server.error_log = _error_log
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        """綁定埠號並開始服務，回傳實際的埠號（傳 0 時由系統挑一個）。"""
        try:
            self._server.prepare()
        except OSError as exc:
            # cheroot 把原本的錯誤包成只有文字的 socket.error，看不出錯誤代碼，所以這裡換成自己的例外。
            raise PortUnavailable(f"{self.name} 入口的埠號 {self._port} 開不起來（可能被別的程式占用）：{exc}") from exc
        port = int(self._server.bind_addr[1])
        self._thread = threading.Thread(target=self._serve, name=f"http-{self.name}", daemon=True)
        self._thread.start()
        log.info("%s 入口開始服務：127.0.0.1:%d", self.name, port)
        return port

    def _serve(self) -> None:
        try:
            self._server.serve()
        except Exception:
            log.exception("%s 入口意外停止", self.name)

    def stop(self) -> None:
        self._server.stop()
        if self._thread is not None:
            self._thread.join(10)


def _error_log(msg: str = "", level: int = logging.INFO, traceback: bool = False) -> None:
    cheroot_log.log(level, "%s", msg, exc_info=traceback)
