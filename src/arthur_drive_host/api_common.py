"""三個入口（程式、網頁、管理）共用的部分：錯誤的格式、回應標頭、讀 JSON、送出檔案。"""

from __future__ import annotations

import logging
import os
import time
import unicodedata
from collections.abc import Callable
from typing import TYPE_CHECKING, BinaryIO
from urllib.parse import quote

from flask import Flask, Response, g, jsonify, request
from werkzeug.exceptions import HTTPException, RequestedRangeNotSatisfiable
from werkzeug.wsgi import ClosingIterator, wrap_file

from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import PathError
from arthur_drive_host.limits import Slots
from arthur_drive_host.storage import BadRequest, Busy, LengthRequired, StorageError, iso_from_ns
from arthur_drive_host.timeutil import from_timestamp_ns

if TYPE_CHECKING:
    from arthur_drive_host.service import Service

log = logging.getLogger(__name__)

JSON_BODY_LIMIT = 64 * 1024
DOWNLOAD_BUFFER = 256 * 1024
# 處理超過這麼久的請求記一行到 host.log（用戶端等回應的上限是 20 秒）。用來分辨「服務本身慢」
# 與「慢在網路上」：用戶端說等不到、這裡卻沒有紀錄，就是慢在服務之外（頻寬、Funnel、Tailscale）。
SLOW_REQUEST_SECONDS = 3.0
PATH_ERROR_STATUS = {"bad_path": 400, "forbidden": 403, "conflict": 409}
HTTP_ERROR_CODES = {
    400: ("bad_request", "請求的格式不對"),
    # 跟「檔案不存在」（not_found）分開：用戶端靠這個分辨「刪除的東西本來就不在」與「網址打錯」。
    404: ("no_route", "沒有這個 API"),
    405: ("method_not_allowed", "這個 API 不接受這種請求方法"),
    411: ("length_required", "上傳要帶 Content-Length"),
    413: ("too_large", "請求內容太大"),
    416: ("range_not_satisfiable", "要求的範圍超出檔案大小"),
}


HELD = "arthur_drive.held"
"""WSGI environ 裡放這個請求占著的名額（放掉它們的函式）的地方。"""


class _Sending:
    """回應的內容。內容拿完了、伺服器呼叫 close()、或整個被丟掉時收尾，只收尾一次。

    不能只靠 close()：沒有內容的回應（304、HEAD），cheroot 先補送標頭才呼叫 close()，補送時剛好斷線的話 close()
    就不會被呼叫，占著的名額永遠不會放掉。"""

    def __init__(self, body, held: list[Callable[[], None]]) -> None:
        self._body = body
        self._iterator = iter(body)
        self._held = held

    def __iter__(self) -> _Sending:
        return self

    def __next__(self) -> bytes:
        try:
            return next(self._iterator)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        body, self._body = self._body, None
        try:
            if hasattr(body, "close"):
                body.close()
        finally:
            _let_go(self._held)

    __del__ = close


def _let_go(held: list[Callable[[], None]]) -> None:
    while held:
        held.pop()()


class HoldUntilSent:
    """WSGI 的外層：請求占著的名額（見 hold）等回應整個送完、斷線或出錯才放掉。

    處理完就放的話不夠：下載與很大的清單是在程式回傳之後才一段一段送出去的，對方收得慢，執行緒就一直占著。"""

    def __init__(self, app) -> None:
        self.app = app

    def __call__(self, environ, start_response):
        held: list[Callable[[], None]] = []
        environ[HELD] = held
        try:
            body = self.app(environ, start_response)
        except BaseException:
            _let_go(held)
            raise
        return _Sending(body, held)


def hold(slots: Slots, *wanted: tuple[object, int]) -> None:
    """這個請求占住這些名額，直到回應送完。有一個滿了就回 503 busy。"""
    release = slots.take(*wanted)
    if release is None:
        raise Busy("阿舍雲現在很忙，請過幾秒再試", retry_after=rules.BUSY_RETRY_SECONDS)
    request.environ[HELD].append(release)


def error(
    status: int, code: str, message: str, *, retry_after: int | None = None, extra: dict | None = None
) -> Response:
    response = jsonify({"error": code, "message": message, **(extra or {})})
    response.status_code = status
    if retry_after is not None:
        response.headers["Retry-After"] = str(retry_after)
    return response


def etag_for(st: os.stat_result) -> str:
    return f"{st.st_size:x}-{st.st_mtime_ns:x}"


def disposition_options(name: str) -> dict[str, str]:
    """Content-Disposition 的檔名：ASCII 的備用名稱，加上 RFC 5987 的 UTF-8 原名。"""
    try:
        name.encode("ascii")
    except UnicodeEncodeError:
        simple = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii") or "download"
        return {"filename": simple, "filename*": "UTF-8''" + quote(name, safe="!#$&+-.^_`|~")}
    return {"filename": name}


def request_has_body() -> bool:
    return (request.content_length or 0) > 0 or "Transfer-Encoding" in request.headers


def read_json(limit: int = JSON_BODY_LIMIT) -> dict:
    """讀請求內容裡的 JSON 物件。太大、不是 JSON 物件都丟 BadRequest。

    大小在讀之前就看 Content-Length 決定；沒有事先說長度的一律不讀（讀了才知道多大就來不及了）。
    """
    if "Transfer-Encoding" in request.headers:
        raise LengthRequired("請求要帶 Content-Length")
    if (request.content_length or 0) > limit:
        raise BadRequest("請求內容太大")
    body = request.get_json(force=True, silent=True)
    g.body_consumed = True
    if not isinstance(body, dict):
        raise BadRequest("請求內容要是 JSON 物件")
    return body


def log_if_slow(response: Response) -> None:
    """從收到請求到交出回應超過 SLOW_REQUEST_SECONDS 就記一行。

    量的是服務處理的時間，不含之後把下載內容送出去的時間，也不含在伺服器排隊等執行緒的時間。
    上傳（內容比 JSON 大）本來就要收完內容才回應，不記。網址只記路由的樣式：實際的路徑裡有檔名，
    下載的網址裡還有一次性的票。
    """
    started = g.get("request_started")
    if started is None:
        return
    elapsed = time.monotonic() - started
    if elapsed < SLOW_REQUEST_SECONDS:
        return
    if (request.content_length or 0) > JSON_BODY_LIMIT or "Transfer-Encoding" in request.headers:
        return
    rule = request.url_rule.rule if request.url_rule is not None else "（沒有對應的 API）"
    log.warning("慢請求：%s %s 花了 %.1f 秒才回應（狀態 %d）", request.method, rule, elapsed, response.status_code)


def install_common(app: Flask) -> None:
    """錯誤一律回 JSON；回應加上共同的標頭；內容沒讀完就回應時關掉連線。"""
    # 不要把連續的斜線合併後轉址：路徑由 split_path 自己判斷，「a//b」直接拒絕。
    app.url_map.merge_slashes = False
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    app.wsgi_app = HoldUntilSent(app.wsgi_app)

    @app.before_request
    def start_clock() -> None:
        g.request_started = time.monotonic()

    @app.after_request
    def finish(response: Response) -> Response:
        log_if_slow(response)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if response.mimetype == "application/json":
            response.headers["Cache-Control"] = "no-store"
            # 照規格 JSON 一律是 UTF-8，但手機上的瀏覽器直接打開時不一定照這個讀（iPhone 的 Chrome 會把中文顯示成亂碼）。
            response.headers["Content-Type"] = "application/json; charset=utf-8"
        if request_has_body() and not g.get("body_consumed", False):
            # 內容沒讀完就回應了（例如拒絕上傳）：關掉這條連線，伺服器不會先把內容收完。
            response.headers["Connection"] = "close"
        return response

    @app.errorhandler(StorageError)
    def storage_error(exc: StorageError):
        # extra：可以照實告訴呼叫端的補充（例如救回時同名已存在，建議的新名稱）。
        # g.base：這個請求的起點（分享、連結、程式的根資料夾），說明裡的位置從那裡寫起。
        return error(exc.status, exc.code, exc.message_from(g.get("base", ())), retry_after=exc.retry_after, extra=exc.extra)

    @app.errorhandler(PathError)
    def path_error(exc: PathError):
        return error(PATH_ERROR_STATUS.get(exc.code, 400), exc.code, str(exc))

    @app.errorhandler(HTTPException)
    def http_error(exc: HTTPException):
        status = exc.code or 500
        code, message = HTTP_ERROR_CODES.get(status, ("http_error", exc.description or "請求失敗"))
        return error(status, code, message)

    @app.errorhandler(Exception)
    def unexpected(exc: Exception):
        log.exception("處理 %s %s 時發生錯誤", request.method, request.path)
        return error(500, "internal", "服務內部錯誤，詳情在服務紀錄裡")


def record_if_sent(response: Response, record: Callable[[], object]) -> Response:
    """真的送出檔案內容時才記一筆。HEAD、304（內容沒變）、416（範圍不對）沒有送內容，不記；從中斷處續傳（206）
    是又送了一次，照樣算。記不下來時把回應收掉：開著的檔案、占著的傳輸要放掉。"""
    if request.method == "GET" and response.status_code in (200, 206):
        try:
            record()
        except BaseException:
            response.close()
            raise
    return response


def send_file(
    service: Service,
    handle: BinaryIO,
    name: str,
    *,
    mimetype: str = "application/octet-stream",
    attachment: bool = True,
    on_close: Callable[[], None] | None = None,
) -> Response:
    """把開著的檔案送出去：支援 Range 與 If-Range，一律 nosniff 與 Content-Security-Policy: sandbox。

    下載中撐住不睡，伺服器關閉回應時結束。on_close 在回應結束時呼叫，沒送出內容就被拒絕（416）時也呼叫。不用 call_on_close：direct_passthrough 的回應
    會原樣交給伺服器，伺服器只呼叫內容本身的 close()，登記的函式不會被呼叫。
    """
    try:
        st = os.fstat(handle.fileno())
        # content_type 原樣寫進標頭；給 mimetype 的話 Werkzeug 會替 text/* 再補一次 charset。
        response = Response(
            wrap_file(request.environ, handle, DOWNLOAD_BUFFER), content_type=mimetype, direct_passthrough=True
        )
        response.content_length = st.st_size
        response.last_modified = from_timestamp_ns(st.st_mtime_ns)
        response.set_etag(etag_for(st))
        response.headers.set(
            "Content-Disposition", "attachment" if attachment else "inline", **disposition_options(name)
        )
        response.headers["Content-Security-Policy"] = "sandbox"
        response.headers["X-Arthur-Mtime"] = iso_from_ns(st.st_mtime_ns)
        response = response.make_conditional(request.environ, accept_ranges=True, complete_length=st.st_size)
    except RequestedRangeNotSatisfiable:
        handle.close()
        if on_close is not None:
            on_close()
        rejected = error(416, "range_not_satisfiable", "要求的範圍超出檔案大小")
        rejected.headers["Content-Range"] = f"bytes */{st.st_size}"
        return rejected
    except BaseException:
        handle.close()
        if on_close is not None:
            on_close()
        raise
    service.activity.begin()
    callbacks = [service.activity.end]
    if on_close is not None:
        callbacks.append(on_close)
    response.response = ClosingIterator(response.response, callbacks)
    return response
