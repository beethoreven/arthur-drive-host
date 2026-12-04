"""驗證 Google 的登入憑證（auth_google.py）。

測試自己產生一把 RSA 金鑰與憑證，簽出跟 Google 同格式的 ID token，再用假的傳輸層把「Google 的公開憑證」
換成測試的憑證，所以不連網路。驗證本身走 google-auth 的真實程式。
"""

from __future__ import annotations

import datetime as dt
import email.message
import io
import json
import time
import urllib.error

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from google.auth import crypt, jwt, transport
from google.auth import exceptions as google_exceptions

from arthur_drive_host import auth_google
from arthur_drive_host.auth_google import GoogleVerifier, LoginRejected, LoginUnavailable, UrllibRequest

CLIENT_ID = "123-abc.apps.googleusercontent.com"
KEY_ID = "test-key"


def make_key_and_cert() -> tuple[bytes, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return key_pem, cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


@pytest.fixture(scope="module")
def google_key():
    return make_key_and_cert()


@pytest.fixture(scope="module")
def other_key():
    return make_key_and_cert()


class FakeGoogle(transport.Request):
    """回應 Google 公開憑證網址的假傳輸層。"""

    def __init__(self, cert_pem: str, *, down: bool = False) -> None:
        self.cert_pem = cert_pem
        self.down = down
        self.urls: list[str] = []

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):  # noqa: ANN001
        self.urls.append(url)
        if self.down:
            raise google_exceptions.TransportError("連不到")
        return auth_google._Response(200, {}, json.dumps({KEY_ID: self.cert_pem}).encode("utf-8"))


def sign(key_pem: bytes, **overrides) -> bytes:
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "sub": "1234567890",
        "email": "Me@Example.com",
        "email_verified": True,
        "name": "Me",
        "iat": now,
        "exp": now + 3600,
    }
    claims.update(overrides)
    claims = {name: value for name, value in claims.items() if value is not None}
    return jwt.encode(crypt.RSASigner.from_string(key_pem, key_id=KEY_ID), claims)


@pytest.fixture
def verify(google_key):
    return GoogleVerifier(FakeGoogle(google_key[1]))


def test_valid_credential(verify, google_key):
    identity = verify(sign(google_key[0]).decode("ascii"), CLIENT_ID)
    assert identity.email == "me@example.com", "電子郵件一律小寫"
    assert identity.name == "Me" and identity.subject == "1234567890"


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "someone-else.apps.googleusercontent.com"},  # 給別的網站的
        {"iat": int(time.time()) - 7200, "exp": int(time.time()) - 3600},  # 過期
        {"iss": "https://evil.example"},
        {"email_verified": False},
        {"email_verified": None},
        {"email": None},
    ],
    ids=["audience", "expired", "issuer", "unverified", "no-verified-claim", "no-email"],
)
def test_rejected_credentials(verify, google_key, overrides):
    with pytest.raises(LoginRejected):
        verify(sign(google_key[0], **overrides), CLIENT_ID)


def test_signed_by_someone_else(verify, other_key):
    with pytest.raises(LoginRejected):
        verify(sign(other_key[0]), CLIENT_ID)


def test_garbage(verify):
    with pytest.raises(LoginRejected):
        verify("not-a-token", CLIENT_ID)


def test_google_unreachable_is_not_a_bad_credential(google_key):
    with pytest.raises(LoginUnavailable):
        GoogleVerifier(FakeGoogle(google_key[1], down=True))(sign(google_key[0]), CLIENT_ID)


# ---------------------------------------------------------------- 用 urllib 抓 Google 的公開憑證


class FakeReply:
    def __init__(self, headers: dict[str, str], data: bytes = b"{}") -> None:
        self.status = 200
        self.headers = headers
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self) -> bytes:
        return self._data


@pytest.fixture
def opened(monkeypatch):
    calls: list[str] = []
    replies: list[object] = []

    def urlopen(request, timeout=None, context=None):
        calls.append(request.full_url)
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(auth_google.urllib.request, "urlopen", urlopen)
    return calls, replies


def test_certificates_are_cached_by_max_age(opened):
    calls, replies = opened
    replies.append(FakeReply({"Cache-Control": "public, max-age=19000, must-revalidate"}))
    fetch = UrllibRequest()
    assert fetch("https://example.test/certs").status == 200
    assert fetch("https://example.test/certs").data == b"{}"
    assert len(calls) == 1, "照 Cache-Control 快取，不必每次登入都去抓"


def test_no_max_age_means_no_cache(opened):
    calls, replies = opened
    replies.append(FakeReply({}))
    fetch = UrllibRequest()
    fetch("https://example.test/certs")
    fetch("https://example.test/certs")
    assert len(calls) == 2


def test_http_errors_are_returned_and_network_errors_raised(opened):
    _calls, replies = opened
    replies.append(
        urllib.error.HTTPError("https://example.test/certs", 503, "down", email.message.Message(), io.BytesIO(b"busy"))
    )
    reply = UrllibRequest()("https://example.test/certs")
    assert reply.status == 503 and reply.data == b"busy", "google-auth 自己判斷狀態碼"
    replies[0] = urllib.error.URLError("no route")
    with pytest.raises(google_exceptions.TransportError):
        UrllibRequest()("https://example.test/certs")


def test_max_age_parsing():
    assert auth_google._max_age({"cache-control": "max-age=60"}) == 60
    assert auth_google._max_age({"Cache-Control": "no-store"}) == 0
    assert auth_google._max_age({}) == 0
