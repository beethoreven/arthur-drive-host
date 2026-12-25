"""沒登入的請求照訪客位址各算上限：只信從本機（Funnel）轉進來的 X-Forwarded-For，取最右邊那一個。"""

from __future__ import annotations

from arthur_drive_host.api_web import create_web_app
from test_api_web import configured  # noqa: F401  (fixture)


def get(web, xff=None, remote="127.0.0.1"):
    headers = {"X-Forwarded-For": xff} if xff is not None else {}
    return web.get("/web/v1/me", headers=headers, environ_base={"REMOTE_ADDR": remote})


def test_each_visitor_has_its_own_limit(configured):
    web = create_web_app(configured, anonymous_per_ip=2, anonymous_per_minute=100).test_client()
    assert get(web, "1.1.1.1").status_code == 401
    assert get(web, "1.1.1.1").status_code == 401
    assert get(web, "1.1.1.1").status_code == 429
    assert get(web, "2.2.2.2").status_code == 401, "另一個訪客不受影響"


def test_fake_forwarded_for_from_the_visitor_is_ignored(configured):
    """訪客自己帶的 X-Forwarded-For 在左邊，Funnel 加的在最右邊：換假的位址繞不過去。"""
    web = create_web_app(configured, anonymous_per_ip=2, anonymous_per_minute=100).test_client()
    assert get(web, "9.9.9.1, 1.1.1.1").status_code == 401
    assert get(web, "9.9.9.2, 1.1.1.1").status_code == 401
    assert get(web, "9.9.9.3, 1.1.1.1").status_code == 429


def test_forwarded_for_is_only_trusted_from_this_computer(configured):
    web = create_web_app(configured, anonymous_per_ip=2, anonymous_per_minute=100).test_client()
    remote = "192.168.43.20"
    assert get(web, "1.1.1.1", remote=remote).status_code == 401
    assert get(web, "2.2.2.2", remote=remote).status_code == 401
    assert get(web, "3.3.3.3", remote=remote).status_code == 429, "不是從本機連進來的，照連線本身的位址算"


def test_garbage_forwarded_for_falls_back_to_the_connection(configured):
    web = create_web_app(configured, anonymous_per_ip=1, anonymous_per_minute=100).test_client()
    assert get(web, "not-an-ip").status_code == 401
    assert get(web, "also-garbage").status_code == 429, "看不懂的都算在本機這一個位址"


def test_overall_limit_still_protects_the_disk(configured):
    web = create_web_app(configured, anonymous_per_ip=100, anonymous_per_minute=3).test_client()
    for index in range(3):
        assert get(web, f"1.1.1.{index}").status_code == 401
    assert get(web, "1.1.1.9").status_code == 429


def test_ipv6_addresses_share_the_limit_of_their_network(configured):
    """同一個 /64 裡一直換位址的算同一個人；不同的 /64 各算各的。"""
    web = create_web_app(configured, anonymous_per_ip=2, anonymous_per_minute=100).test_client()
    assert get(web, "2001:db8:1:1::1").status_code == 401
    assert get(web, "2001:db8:1:1:ffff:ffff:ffff:ffff").status_code == 401
    assert get(web, "2001:db8:1:1::3").status_code == 429
    assert get(web, "2001:db8:1:2::1").status_code == 401, "另一個網段不受影響"
    assert get(web, "::ffff:1.1.1.1").status_code == 401 and get(web, "1.1.1.1").status_code == 401
    assert get(web, "::ffff:1.1.1.1").status_code == 429, "用 IPv6 寫的 IPv4 跟原本的位址是同一個"
