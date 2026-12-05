"""Tailscale 檢查：用 tailscale 指令輸出的 JSON 樣本，確認判斷正確。這台還沒裝 Tailscale。"""

from __future__ import annotations

import http.server
import json
import socket
import threading

import pytest

from arthur_drive_host import tailscale

RUNNING = {
    "BackendState": "Running",
    "Self": {"DNSName": "cloud-box.tail1234.ts.net.", "Online": True},
    "CurrentTailnet": {"Name": "example", "MagicDNSSuffix": "tail1234.ts.net", "MagicDNSEnabled": True},
    "CertDomains": ["cloud-box.tail1234.ts.net"],
}


def by_name(checks):
    return {check.name: check for check in checks}


def test_healthy_status():
    checks = by_name(tailscale.evaluate_status(RUNNING, names=["DESKTOP-7Q2", "alice"]))
    assert checks["連線"].ok and checks["MagicDNS"].ok and checks["HTTPS 憑證"].ok and checks["金鑰到期"].ok
    machine = checks["機器名稱"]
    assert machine.ok is True and machine.detail.startswith("cloud-box.tail1234.ts.net（"), "不含個人名稱就是 ✓（仍附說明）"
    assert "憑證透明度" in machine.detail and machine.fix is None


def test_machine_name_with_the_computer_or_user_name_is_a_warning():
    checks = by_name(tailscale.evaluate_status(RUNNING, names=["Cloud-Box", "bob"]))
    machine = checks["機器名稱"]
    assert machine.ok is None and "Cloud-Box" in machine.detail and machine.fix
    short = by_name(tailscale.evaluate_status(RUNNING, names=["cl"]))["機器名稱"]
    assert short.ok is True, "兩個字以內的名稱不比（太容易誤報）"


def test_status_problems_have_fixes():
    status = {
        **RUNNING,
        "Self": {**RUNNING["Self"], "KeyExpiry": "2027-06-01T00:00:00Z"},
        "CurrentTailnet": {"MagicDNSEnabled": False},
        "CertDomains": None,
    }
    checks = by_name(tailscale.evaluate_status(status))
    for name in ("MagicDNS", "HTTPS 憑證", "金鑰到期"):
        assert checks[name].ok is False and checks[name].fix, f"{name} 要說明怎麼處理"
    assert "2027-06-01" in checks["金鑰到期"].detail


def test_not_logged_in_stops_early():
    checks = tailscale.evaluate_status({"BackendState": "NeedsLogin"})
    assert [check.name for check in checks] == ["連線"] and checks[0].ok is False


def test_serve_configured():
    serve = {
        "TCP": {"8443": {"HTTPS": True}},
        "Web": {"cloud-box.tail1234.ts.net:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:57421"}}}},
    }
    (check,) = tailscale.evaluate_serve(serve, 57421)
    assert check.ok, check.detail


def test_serve_missing_or_wrong():
    (missing,) = tailscale.evaluate_serve({}, 57421)
    assert missing.ok is False and missing.fix == "tailscale serve --bg --https=8443 http://127.0.0.1:57421"
    serve = {
        "TCP": {"8443": {"HTTPS": True}},
        "Web": {"box.ts.net:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:3000"}}}},
    }
    (wrong,) = tailscale.evaluate_serve(serve, 57421)
    assert wrong.ok is False and "3000" in wrong.detail


def test_private_entrance_must_not_be_public():
    serve = {
        "TCP": {"8443": {"HTTPS": True}},
        "Web": {"box.ts.net:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:57421"}}}},
        "AllowFunnel": {"box.ts.net:8443": True},
    }
    checks = by_name(tailscale.evaluate_serve(serve, 57421))
    assert checks["私人入口沒有公開"].ok is False


def test_not_installed(monkeypatch):
    monkeypatch.setattr(tailscale, "find_cli", lambda: None)
    (check,) = tailscale.run_checks(57421)
    assert check.name == "安裝" and check.ok is False


# ---------------------------------------------------------------- 公開入口（Funnel）

HOST = "cloud-box.tail1234.ts.net"
PRIVATE = {
    "TCP": {"8443": {"HTTPS": True}},
    "Web": {f"{HOST}:8443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:57421"}}}},
}
FUNNEL = {
    "TCP": {"8443": {"HTTPS": True}, "443": {"HTTPS": True}},
    "Web": {
        **PRIVATE["Web"],
        f"{HOST}:443": {"Handlers": {"/": {"Proxy": "http://127.0.0.1:57422"}}},
    },
    "AllowFunnel": {f"{HOST}:443": True},
}


def test_public_url():
    assert tailscale.public_url(RUNNING) == f"https://{HOST}"
    assert tailscale.public_url({"BackendState": "NeedsLogin"}) is None


def test_funnel_configured():
    (check,) = tailscale.evaluate_funnel(FUNNEL, 57422, enabled=True)
    assert check.ok is True and HOST in check.detail
    assert not any(c.ok is False for c in tailscale.evaluate_serve(FUNNEL, 57421)), "公開入口不影響私人入口的判斷"


def test_funnel_problems_have_fixes():
    (missing,) = tailscale.evaluate_funnel(PRIVATE, 57422, enabled=True)
    assert missing.ok is False and missing.fix == "tailscale funnel --bg --https=443 http://127.0.0.1:57422"
    serve_only = {**FUNNEL, "AllowFunnel": {}}
    (closed,) = tailscale.evaluate_funnel(serve_only, 57422, enabled=True)
    assert closed.ok is False and "Funnel" in closed.detail, "有轉到阿舍雲但網際網路連不到"
    (wrong,) = tailscale.evaluate_funnel(FUNNEL, 60000, enabled=True)
    assert wrong.ok is False and "57422" in wrong.detail


def test_funnel_while_switched_off_is_only_a_reminder():
    (still_on,) = tailscale.evaluate_funnel(FUNNEL, 57422, enabled=False)
    assert still_on.ok is None and still_on.fix == "tailscale funnel --https=443 off"
    (off,) = tailscale.evaluate_funnel(PRIVATE, 57422, enabled=False)
    assert off.ok is None and off.fix == "tailscale funnel --bg --https=443 http://127.0.0.1:57422", (
        "公開入口還關著、Funnel 也還沒開：照樣給指令，兩步的順序不拘"
    )


def test_run_checks_probes_the_public_entrance_only_when_funnel_is_set(monkeypatch):
    outputs = {("status", "--json"): RUNNING, ("serve", "status", "--json"): FUNNEL}
    monkeypatch.setattr(tailscale, "find_cli", lambda: "tailscale")
    monkeypatch.setattr(tailscale, "_run_json", lambda executable, *args: outputs[args])
    probed: list[str] = []

    def probe(url, timeout=10.0):
        probed.append(url)
        return tailscale.Check("連一次公開入口", True, "ok")

    monkeypatch.setattr(tailscale, "probe_public", probe)
    names = [check.name for check in tailscale.run_checks(57421, public_port=57422, public_enabled=True)]
    assert names[-2:] == ["公開入口", "連一次公開入口"] and probed == [f"https://{HOST}"]
    tailscale.run_checks(57421, public_port=57422, public_enabled=False)
    assert len(probed) == 1, "公開入口關著就不去連"


@pytest.fixture
def fake_site():
    """一個本機的 HTTP 伺服器，回應由測試決定。"""
    answers: dict[str, tuple[int, bytes]] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            status, body = answers.get(self.path, (404, b"{}"))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", answers
    server.shutdown()
    server.server_close()


def test_probe_public(fake_site):
    url, answers = fake_site
    answers["/web/v1/ping"] = (200, json.dumps({"service": "arthur-drive"}).encode())
    assert tailscale.probe_public(url).ok is True
    answers["/web/v1/ping"] = (503, json.dumps({"error": "public_disabled"}).encode())
    assert tailscale.probe_public(url).ok is None, "連到了，只是公開入口關著"
    answers["/web/v1/ping"] = (200, b'{"hello": "world"}')
    assert tailscale.probe_public(url).ok is False, "有回應但不像阿舍雲"
    answers["/web/v1/ping"] = (502, b"bad gateway")
    assert tailscale.probe_public(url).ok is False


def test_probe_unreachable():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    check = tailscale.probe_public(f"http://127.0.0.1:{port}", timeout=3)
    assert check.ok is False and "連不到" in check.detail
