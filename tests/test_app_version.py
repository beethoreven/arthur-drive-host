"""強制更新：阿舍雲管理設 App 的最低版本，低於它的 App 請求回 426（ping 除外），網頁不受影響。"""

from __future__ import annotations

import pytest

from arthur_drive_host.core import rules
from test_api_web import OWNER, configured, login, web  # noqa: F401  (fixtures)
from test_api_admin import make_caller as make_admin_caller

APP = "ArthurDriveApp/{} (Android 15)"


def test_validate_app_version():
    assert rules.validate_app_version(None) is None
    assert rules.validate_app_version("  ") is None
    assert rules.validate_app_version(" 1.1.0 ") == "1.1.0"
    for bad in ("1.1", "1.1.0.0", "v1.1.0", "01.1.0", "1.1.0+3", 110, "1.x.0"):
        with pytest.raises(ValueError):
            rules.validate_app_version(bad)


@pytest.mark.parametrize(
    "agent, minimum, old",
    [
        (APP.format("1.0.0"), "1.1.0", True),
        (APP.format("1.0.0+2"), "1.1.0", True),
        (APP.format("1.1.0+5"), "1.1.0", False),
        (APP.format("1.10.0"), "1.9.0", False),
        (APP.format("2.0.0"), "1.1.0", False),
        (APP.format("1.0.0"), None, False),
        ("Mozilla/5.0 Chrome", "9.9.9", False),
        ("ArthurDriveApp/garbage (Android 15)", "1.1.0", False),
    ],
)
def test_app_too_old(agent, minimum, old):
    assert rules.app_too_old(agent, minimum) is old


def test_old_app_gets_426_but_ping_and_web_pages_do_not(web, configured):
    headers = login(web, OWNER)
    configured.settings.min_app_version = "1.1.0"
    ping = web.get("/web/v1/ping", headers={"User-Agent": APP.format("1.0.0")})
    assert ping.status_code == 200 and ping.json["min_app_version"] == "1.1.0"
    old = web.get("/web/v1/me", headers={**headers, "User-Agent": APP.format("1.0.0+2")})
    assert old.status_code == 426 and old.json["error"] == "app_too_old" and old.json["min"] == "1.1.0"
    login_reply = web.post("/web/v1/auth/login", json={"credential": f"good:{OWNER}"}, headers={"User-Agent": APP.format("1.0.0")})
    assert login_reply.status_code == 426
    assert web.get("/web/v1/me", headers={**headers, "User-Agent": APP.format("1.1.0+1")}).status_code == 200
    assert web.get("/web/v1/me", headers={**headers, "User-Agent": "Mozilla/5.0"}).status_code == 200


def test_ping_without_minimum_says_null(web):
    assert web.get("/web/v1/ping").json["min_app_version"] is None


def test_admin_sets_and_clears_min_app_version(service):
    admin = make_admin_caller(service)
    assert admin("GET", "/admin/v1/settings").json["values"]["min_app_version"] is None
    bad = admin("PATCH", "/admin/v1/settings", json={"min_app_version": "1.1"})
    assert bad.status_code == 400
    assert admin("PATCH", "/admin/v1/settings", json={"min_app_version": "1.1.0"}).status_code == 200
    assert service.settings.min_app_version == "1.1.0"
    assert admin("PATCH", "/admin/v1/settings", json={"min_app_version": ""}).status_code == 200
    assert service.settings.min_app_version is None
