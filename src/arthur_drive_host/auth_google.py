"""驗證網頁送來的 Google 登入憑證（ID token），只在登入那一次。

用 google-auth 驗簽章、發行者、對象（你的 Google 用戶端 ID）與到期時間。抓 Google 公開憑證的
那一段不用 google-auth 附的 requests 傳輸層，改用標準函式庫的 urllib：requests 用自帶的憑證包
（certifi），不讀 Windows 的憑證庫；防毒軟體檢查 HTTPS 時換上的憑證只在 Windows 的憑證庫裡，
用 certifi 會驗證失敗（舊版 pip 下載套件時就會這樣失敗）。Python 的 ssl 預設內容在 Windows 上會讀系統的憑證庫。

Google 的公開憑證照回應的 Cache-Control 快取（最多 6 小時），不必每次登入都去抓。
"""

from __future__ import annotations

import dataclasses
import re
import threading
import time
import urllib.error
import urllib.request

from google.auth import exceptions as google_exceptions
from google.auth import transport
from google.oauth2 import id_token

from arthur_drive_host.tls import default_context

CLOCK_SKEW_SECONDS = 10
FETCH_TIMEOUT = 10.0
CACHE_MAX_SECONDS = 6 * 3600


class LoginRejected(Exception):
    """憑證不對（偽造、過期、給別的網站的）。對應 401。"""


class LoginUnavailable(Exception):
    """暫時驗證不了（例如連不到 Google）。對應 503。"""


@dataclasses.dataclass(frozen=True)
class GoogleIdentity:
    email: str
    name: str | None
    subject: str


class _Response(transport.Response):
    def __init__(self, status: int, headers: dict[str, str], data: bytes) -> None:
        self._status, self._headers, self._data = status, headers, data

    @property
    def status(self) -> int:
        return self._status

    @property
    def headers(self) -> dict[str, str]:
        return self._headers

    @property
    def data(self) -> bytes:
        return self._data


class UrllibRequest(transport.Request):
    """google-auth 的傳輸層介面，用 urllib 實作，GET 的回應照 Cache-Control 快取。"""

    def __init__(self, *, timeout: float = FETCH_TIMEOUT) -> None:
        self._timeout = timeout
        self._context = default_context()
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, _Response]] = {}

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):  # noqa: ANN001
        if method == "GET":
            with self._lock:
                cached = self._cache.get(url)
            if cached is not None and cached[0] > time.monotonic():
                return cached[1]
        request = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
        try:
            with urllib.request.urlopen(request, timeout=timeout or self._timeout, context=self._context) as reply:
                response = _Response(reply.status, dict(reply.headers.items()), reply.read())
        except urllib.error.HTTPError as exc:
            return _Response(exc.code, dict(exc.headers.items()) if exc.headers else {}, exc.read())
        except (urllib.error.URLError, OSError) as exc:
            raise google_exceptions.TransportError(str(exc)) from exc
        if method == "GET" and response.status == 200:
            max_age = _max_age(response.headers)
            if max_age > 0:
                with self._lock:
                    self._cache[url] = (time.monotonic() + min(max_age, CACHE_MAX_SECONDS), response)
        return response


def _max_age(headers: dict[str, str]) -> int:
    value = next((text for name, text in headers.items() if name.lower() == "cache-control"), "")
    match = re.search(r"max-age=(\d+)", value)
    return int(match.group(1)) if match else 0


class GoogleVerifier:
    """驗證 Google 的 ID token。呼叫方式：verifier(credential, client_id) → GoogleIdentity。

    client_id 可以是一個 ID 或一份清單（網頁加上 App 的用戶端 ID）：憑證的對象是其中任何一個就接受。
    """

    def __init__(self, request: transport.Request | None = None) -> None:
        self._request = request or UrllibRequest()

    def __call__(self, credential: str, client_id: str | list[str]) -> GoogleIdentity:
        try:
            claims = id_token.verify_oauth2_token(
                credential, self._request, audience=client_id, clock_skew_in_seconds=CLOCK_SKEW_SECONDS
            )
        except google_exceptions.TransportError as exc:
            raise LoginUnavailable(f"連不到 Google 驗證登入：{exc}") from exc
        except (ValueError, google_exceptions.GoogleAuthError) as exc:
            raise LoginRejected(f"Google 的登入憑證無效：{exc}") from exc
        if not claims.get("email") or claims.get("email_verified") is not True:
            raise LoginRejected("這個 Google 帳號的電子郵件還沒驗證")
        return GoogleIdentity(
            email=str(claims["email"]).strip().lower(),
            name=str(claims["name"])[:200] if claims.get("name") else None,
            subject=str(claims.get("sub", "")),
        )
