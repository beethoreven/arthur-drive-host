"""檢查 Tailscale 與兩個入口的設定（doctor 指令與阿舍雲管理的「檢查」頁用）。只讀狀態，不改任何設定。

私人入口是 `tailscale serve`：只有你登入同一個 Tailscale 帳號的裝置連得到，
https://<這台的名稱>.<tailnet>.ts.net:8443 轉到這台的 127.0.0.1:<私人入口的埠號>。
公開入口是 `tailscale funnel`：網際網路上的任何人連得到，
https://<這台的名稱>.<tailnet>.ts.net 轉到這台的 127.0.0.1:<公開入口的埠號>。
Funnel 公開的埠只能是 443、8443、10000，所以公開入口用 443、私人入口用 8443。
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from typing import Any

from arthur_drive_host.tls import default_context

PRIVATE_HTTPS_PORT = 8443
PUBLIC_HTTPS_PORT = 443


@dataclasses.dataclass(frozen=True)
class Check:
    name: str
    ok: bool | None
    """True 通過、False 要處理、None 只是提醒。"""
    detail: str
    fix: str | None = None


def serve_command(port: int) -> str:
    return f"tailscale serve --bg --https={PRIVATE_HTTPS_PORT} http://127.0.0.1:{port}"


def funnel_command(port: int) -> str:
    return f"tailscale funnel --bg --https={PUBLIC_HTTPS_PORT} http://127.0.0.1:{port}"


def funnel_off_command() -> str:
    return f"tailscale funnel --https={PUBLIC_HTTPS_PORT} off"


def public_url(status: dict[str, Any]) -> str | None:
    """`tailscale status --json` → 公開入口的網址（https://<這台的名稱>.<tailnet>.ts.net）。"""
    dns_name = str(((status.get("Self") or {}).get("DNSName")) or "").rstrip(".")
    return f"https://{dns_name}" if dns_name else None


def find_cli() -> str | None:
    found = shutil.which("tailscale")
    if found:
        return found
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    candidate = os.path.join(program_files, "Tailscale", "tailscale.exe")
    return candidate if os.path.isfile(candidate) else None


def _run_json(executable: str, *args: str) -> Any:
    completed = subprocess.run(
        [executable, *args], capture_output=True, timeout=20, check=False, stdin=subprocess.DEVNULL
    )
    if completed.returncode != 0:
        message = completed.stderr.decode("utf-8", "replace").strip() or f"結束代碼 {completed.returncode}"
        raise RuntimeError(message)
    return json.loads(completed.stdout.decode("utf-8") or "{}")


def personal_names() -> list[str]:
    """這台電腦的名稱與 Windows 的使用者名稱：機器名稱裡有這些就會被公開（憑證透明度紀錄）。"""
    import getpass
    import socket

    names = [os.environ.get("COMPUTERNAME") or socket.gethostname()]
    try:
        names.append(getpass.getuser())
    except (OSError, KeyError, ImportError):
        pass
    return [name for name in names if name]


def _contains_personal(label: str, names: list[str]) -> list[str]:
    """機器名稱的第一段裡出現的個人名稱。太短（2 個字以內）的不比，免得誤報。"""
    found = []
    for name in names:
        lowered = name.casefold()
        if len(lowered) >= 3 and lowered in label.casefold() and name not in found:
            found.append(name)
    return found


def evaluate_status(status: dict[str, Any], names: list[str] | None = None) -> list[Check]:
    """`tailscale status --json` 的內容 → 檢查結果。names：不該出現在機器名稱裡的名稱（預設是這台電腦的名稱與使用者名稱）。"""
    checks: list[Check] = []
    state = status.get("BackendState")
    if state == "Running":
        checks.append(Check("連線", True, "已登入並連上 Tailscale"))
    else:
        checks.append(Check("連線", False, f"目前的狀態：{state or '不明'}", "打開 Tailscale 並登入你的帳號"))
        return checks

    me = status.get("Self") or {}
    dns_name = str(me.get("DNSName") or "").rstrip(".")
    label = dns_name.split(".", 1)[0]
    personal = _contains_personal(label, personal_names() if names is None else names)
    note = "啟用 HTTPS 後這個名稱會被公開記錄在憑證透明度紀錄裡"
    if not dns_name:
        checks.append(Check("機器名稱", None, "（沒有名稱）", "到 Tailscale 管理頁的 Machines 確認這台電腦的名稱"))
    elif personal:
        checks.append(
            Check(
                "機器名稱",
                None,
                f"{dns_name}：含有這台電腦的名稱或使用者名稱（{'、'.join(personal)}）；{note}",
                "要改名請到 Tailscale 管理頁的 Machines，改成不含個人資訊的名稱",
            )
        )
    else:
        checks.append(Check("機器名稱", True, f"{dns_name}（不含這台電腦的名稱與使用者名稱；{note}）"))

    tailnet = status.get("CurrentTailnet") or {}
    if tailnet.get("MagicDNSEnabled"):
        checks.append(Check("MagicDNS", True, "已啟用"))
    else:
        checks.append(Check("MagicDNS", False, "沒有啟用", "Tailscale 管理頁 → DNS → 啟用 MagicDNS"))

    if status.get("CertDomains"):
        checks.append(Check("HTTPS 憑證", True, "已啟用"))
    else:
        checks.append(Check("HTTPS 憑證", False, "沒有啟用", "Tailscale 管理頁 → DNS → 啟用 HTTPS Certificates"))

    expiry = me.get("KeyExpiry")
    if expiry:
        checks.append(
            Check(
                "金鑰到期",
                False,
                f"這台的金鑰會在 {str(expiry)[:10]} 到期，到期後這台會斷線",
                "Tailscale 管理頁 → Machines → 這台 → Disable key expiry",
            )
        )
    else:
        checks.append(Check("金鑰到期", True, "已關閉金鑰到期"))
    return checks


def evaluate_serve(serve: dict[str, Any], port: int) -> list[Check]:
    """`tailscale serve status --json` 的內容 → 私人入口有沒有設好、有沒有被誤開到公開網路。"""
    fix = serve_command(port)
    tcp = (serve.get("TCP") or {}).get(str(PRIVATE_HTTPS_PORT)) or {}
    web = serve.get("Web") or {}
    expected = {f"http://127.0.0.1:{port}", f"127.0.0.1:{port}", f"http://localhost:{port}", f"localhost:{port}"}
    host_port = next((key for key in web if key.endswith(f":{PRIVATE_HTTPS_PORT}")), None)
    proxy = None
    if host_port is not None:
        handler = ((web[host_port] or {}).get("Handlers") or {}).get("/") or {}
        proxy = handler.get("Proxy")
    checks: list[Check] = []
    if tcp.get("HTTPS") and proxy in expected:
        checks.append(Check("私人入口", True, f"https://{host_port} → 127.0.0.1:{port}"))
    elif proxy:
        checks.append(Check("私人入口", False, f"{PRIVATE_HTTPS_PORT} 埠轉到了 {proxy}，不是阿舍雲", fix))
    else:
        checks.append(Check("私人入口", False, f"還沒設定 {PRIVATE_HTTPS_PORT} 埠", fix))
    if host_port is not None and (serve.get("AllowFunnel") or {}).get(host_port):
        checks.append(
            Check(
                "私人入口沒有公開",
                False,
                f"{PRIVATE_HTTPS_PORT} 埠被開到公開網路（Funnel）了：私人入口只該給你自己的裝置",
                f"tailscale funnel --https={PRIVATE_HTTPS_PORT} off",
            )
        )
    return checks


def evaluate_funnel(serve: dict[str, Any], port: int, *, enabled: bool) -> list[Check]:
    """`tailscale serve status --json` 的內容 → 公開入口（443 埠的 Funnel）有沒有設好。

    enabled 是阿舍雲管理裡公開入口的總開關：關著時 Funnel 也開著只是提醒（服務會回「已關閉」）。
    """
    web = serve.get("Web") or {}
    host_port = next((key for key in web if key.endswith(f":{PUBLIC_HTTPS_PORT}")), None)
    proxy = None
    if host_port is not None:
        handler = ((web[host_port] or {}).get("Handlers") or {}).get("/") or {}
        proxy = handler.get("Proxy")
    expected = {f"http://127.0.0.1:{port}", f"127.0.0.1:{port}", f"http://localhost:{port}", f"localhost:{port}"}
    funnel_on = host_port is not None and bool((serve.get("AllowFunnel") or {}).get(host_port))
    fix = funnel_command(port)
    if not enabled:
        if funnel_on:
            return [Check("公開入口", None, "阿舍雲管理裡關著，但 Funnel 還開著（服務會回「已關閉」）", funnel_off_command())]
        # 還沒開 Funnel：先給指令，開好之後再到設定裡打開（兩步的順序不拘）。
        return [Check("公開入口", None, "關閉中：用下面的指令開 Funnel，再到阿舍雲管理的設定裡打開", fix)]
    if proxy in expected and funnel_on:
        return [Check("公開入口", True, f"https://{host_port.rsplit(':', 1)[0]} → 127.0.0.1:{port}（Funnel）")]
    if proxy and proxy not in expected:
        return [Check("公開入口", False, f"{PUBLIC_HTTPS_PORT} 埠轉到了 {proxy}，不是阿舍雲的公開入口", fix)]
    if proxy in expected:
        return [Check("公開入口", False, f"{PUBLIC_HTTPS_PORT} 埠有轉到阿舍雲，但還沒開 Funnel（網際網路連不到）", fix)]
    return [Check("公開入口", False, f"還沒設定 Funnel（{PUBLIC_HTTPS_PORT} 埠）", fix)]


def probe_public(url: str, timeout: float = 10.0) -> Check:
    """從這台電腦連一次公開入口（經過 Tailscale，驗證 HTTPS 憑證與轉送）。"""
    request = urllib.request.Request(f"{url}/web/v1/ping", headers={"User-Agent": "arthur-drive-host-check"})
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=default_context()) as reply:
            body = json.loads(reply.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except (ValueError, OSError):
            body = {}
        if body.get("error") == "public_disabled":
            return Check("連一次公開入口", None, "有連到阿舍雲，但公開入口關閉中")
        return Check("連一次公開入口", False, f"{url} 回應 HTTP {exc.code}")
    except (OSError, ValueError) as exc:
        return Check("連一次公開入口", False, f"連不到 {url}：{exc}")
    if body.get("service") != "arthur-drive":
        return Check("連一次公開入口", False, f"{url} 有回應，但不像阿舍雲")
    return Check(
        "連一次公開入口",
        True,
        f"{url} 回應正常（這是從這台電腦經過 Tailscale 連的；要確認網際網路上連得到，用手機的行動網路打開網頁試一次）",
    )


def run_checks(port: int, *, public_port: int | None = None, public_enabled: bool = False) -> list[Check]:
    """port 是私人入口的埠號；public_port 給了的話也檢查公開入口。"""
    executable = find_cli()
    if executable is None:
        return [Check("安裝", False, "找不到 tailscale 指令", "到 https://tailscale.com/download 安裝 Windows 版並登入")]
    checks = [Check("安裝", True, executable)]
    try:
        status = _run_json(executable, "status", "--json")
    except (OSError, RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        checks.append(Check("連線", False, f"讀不到 Tailscale 的狀態：{exc}", "確認 Tailscale 正在執行"))
        return checks
    checks.extend(evaluate_status(status))
    if checks[-1].name == "連線" and checks[-1].ok is False:
        return checks
    try:
        serve = _run_json(executable, "serve", "status", "--json")
    except (OSError, RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        checks.append(Check("私人入口", False, f"讀不到 serve 的設定：{exc}", serve_command(port)))
        return checks
    checks.extend(evaluate_serve(serve, port))
    if public_port is not None:
        funnel = evaluate_funnel(serve, public_port, enabled=public_enabled)
        checks.extend(funnel)
        url = public_url(status)
        if funnel[-1].ok is True and url:
            checks.append(probe_public(url))
    return checks


def read_public_url() -> str | None:
    """公開入口的網址；Tailscale 沒裝或沒連上就回 None。"""
    executable = find_cli()
    if executable is None:
        return None
    try:
        return public_url(_run_json(executable, "status", "--json"))
    except (OSError, RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return None
