"""打包之後的冒煙測試：用臨時的設定資料夾啟動打包好的服務，確認三個入口都起得來、停得下來。

    .venv\\Scripts\\python packaging\\smoke_test.py dist\\arthur-drive-host\\arthur-drive-host.exe

做的事跟阿舍雲管理一樣：用環境變數給管理入口的權杖、從標準輸出讀埠號、用管理入口的 shutdown 停掉服務。
雲端資料夾的路徑故意有中文，順便確認打包時開了 UTF-8 模式。只用標準函式庫；成功時結束代碼 0。
完整的檢查是端對端測試（README 有寫怎麼拿打包好的執行檔跑），這裡只確認打包本身沒有漏東西。
"""

from __future__ import annotations

import json
import os
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

STARTUP_TIMEOUT = 180.0
"""剛打包好的執行檔第一次啟動時，防毒軟體可能會先整個掃過，給寬一點。"""

STOP_TIMEOUT = 45.0
"""服務收尾時最多等維護工作 30 秒，再加上關掉三個入口的時間。"""


class SmokeFailure(Exception):
    pass


def clean_env() -> dict[str, str]:
    """拿掉 ARTHUR_DRIVE 開頭的（不要讀到這台電腦真正的設定）與改變 Python 輸出編碼的環境變數。"""
    drop = ("PYTHONIOENCODING", "PYTHONUTF8", "PYTHONLEGACYWINDOWSSTDIO")
    return {name: value for name, value in os.environ.items() if not name.upper().startswith("ARTHUR_DRIVE") and name.upper() not in drop}


def call(url: str, token: str | None = None, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else (b"" if method == "POST" else None)
    request = urllib.request.Request(url, method=method, data=data)
    if body is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=10) as reply:
            return reply.status, parse(reply.read())
    except urllib.error.HTTPError as exc:  # 有回應，但不是 2xx：交給呼叫的人判斷
        return exc.code, parse(exc.read())
    except OSError as exc:
        raise SmokeFailure(f"{method} {url} 沒有回應：{exc}") from None


def parse(raw: bytes) -> dict:
    try:
        value = json.loads(raw.decode("utf-8") or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def read_lines(stream, lines: queue.Queue) -> None:
    for raw in stream:
        lines.put(raw.decode("utf-8", "replace").strip())
    lines.put(None)


def run(exe: str, root: str) -> None:
    home = os.path.join(root, "home")
    data = os.path.join(root, "雲端資料夾")
    env = clean_env()

    setup = subprocess.run([exe, "--home", home, "setup", "--data", data], capture_output=True, env=env, timeout=STARTUP_TIMEOUT, check=False)
    output = (setup.stdout + setup.stderr).decode("utf-8", "replace")
    if setup.returncode != 0:
        raise SmokeFailure(f"setup 失敗（結束代碼 {setup.returncode}）：\n{output}")
    if "雲端資料夾" not in output or not os.path.isdir(data):
        raise SmokeFailure(f"setup 沒有建好雲端資料夾：\n{output}")
    print("setup：完成")

    token = secrets.token_urlsafe(32)
    log_path = os.path.join(root, "serve.log")
    with open(log_path, "wb") as log_file:
        proc = subprocess.Popen(
            [exe, "--home", home, "serve", "--port", "0", "--public-port", "0", "--no-power-management"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=log_file,
            env={**env, "ARTHUR_DRIVE_ADMIN_TOKEN": token},
        )
        try:
            admin_port = check_running(proc, token)
            print("三個入口：都有回應")
            status, _ = call(f"http://127.0.0.1:{admin_port}/admin/v1/shutdown", token, method="POST")
            if status != 202:
                raise SmokeFailure(f"shutdown 回應 {status}")
            code = proc.wait(timeout=STOP_TIMEOUT)
            if code != 0:
                raise SmokeFailure(f"服務的結束代碼是 {code}")
            print("停止：結束代碼 0")
        except BaseException as exc:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            log_file.flush()
            with open(log_path, encoding="utf-8", errors="replace") as handle:
                tail = "\n".join(handle.read().splitlines()[-40:])
            if isinstance(exc, SmokeFailure):
                raise SmokeFailure(f"{exc}\n服務的紀錄（最後 40 行）：\n{tail}") from None
            raise
    if os.path.exists(os.path.join(home, "runtime.json")):
        raise SmokeFailure("服務結束後 runtime.json 還在")


def expect(label: str, url: str, token: str | None) -> None:
    """GET url 要回 200，內容是阿舍雲的回應。"""
    status, body = call(url, token)
    if status != 200 or body.get("service") != "arthur-drive":
        raise SmokeFailure(f"{label}的回應不對：{status} {body}")


def check_running(proc: subprocess.Popen, token: str) -> int:
    """等服務印出埠號，三個入口各打一次；回傳管理入口的埠號。"""
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=read_lines, args=(proc.stdout, lines), daemon=True).start()
    wanted = ("ARTHUR_DRIVE_ADMIN_PORT", "ARTHUR_DRIVE_PRIVATE_PORT", "ARTHUR_DRIVE_PUBLIC_PORT", "ARTHUR_DRIVE_STATE")
    found: dict[str, str] = {}
    deadline = time.monotonic() + STARTUP_TIMEOUT
    while not all(name in found for name in wanted):
        try:
            line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            raise SmokeFailure(f"服務 {STARTUP_TIMEOUT:g} 秒內沒有印出埠號（已經印的：{found}）") from None
        if line is None:
            raise SmokeFailure(f"服務還沒印出埠號就結束了（結束代碼 {proc.wait()}）")
        name, _, value = line.partition("=")
        if name in wanted:
            found[name] = value
    if found["ARTHUR_DRIVE_STATE"] != "running":
        raise SmokeFailure(f"服務的狀態是 {found['ARTHUR_DRIVE_STATE']}，應該是 running")
    ports = {name: int(value) for name, value in found.items() if name.endswith("_PORT")}

    admin = f"http://127.0.0.1:{ports['ARTHUR_DRIVE_ADMIN_PORT']}"
    expect("管理入口", f"{admin}/admin/v1/ping", token)
    _, body = call(f"{admin}/admin/v1/ping", token)
    if body.get("thumbnails") is not True:
        raise SmokeFailure("做不出縮圖：打包時漏了 Pillow 或它的 JPEG／WebP 支援")
    # 私人入口要程式的金鑰：照阿舍雲管理的做法建一個程式（順便確認資料庫寫得進去）。
    status, created = call(f"{admin}/admin/v1/apps", token, method="POST", body={"name": "smoke"})
    if status != 201 or not created.get("key"):
        raise SmokeFailure(f"建立程式的回應不對：{status}")
    expect("私人入口", f"http://127.0.0.1:{ports['ARTHUR_DRIVE_PRIVATE_PORT']}/api/v1/hello", created["key"])
    # 公開入口剛裝好時是關的：先確認它照實說，再用管理入口打開（跟阿舍雲管理設定頁的開關一樣）。
    public = f"http://127.0.0.1:{ports['ARTHUR_DRIVE_PUBLIC_PORT']}/web/v1/ping"
    status, body = call(public)
    if status != 503 or body.get("error") != "public_disabled":
        raise SmokeFailure(f"公開入口應該是關閉中，回應卻是：{status} {body}")
    status, _ = call(f"{admin}/admin/v1/settings", token, method="PATCH", body={"public_enabled": True})
    if status != 200:
        raise SmokeFailure(f"打開公開入口的回應不對：{status}")
    expect("公開入口", public, None)
    return ports["ARTHUR_DRIVE_ADMIN_PORT"]


def main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    if len(argv) != 2 or not os.path.isfile(argv[1]):
        print("用法：python packaging\\smoke_test.py dist\\arthur-drive-host\\arthur-drive-host.exe", file=sys.stderr)
        return 2
    exe = os.path.abspath(argv[1])
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="arthur-drive-smoke-", ignore_cleanup_errors=True) as root:
        try:
            run(exe, root)
        except SmokeFailure as exc:
            print(f"冒煙測試失敗：{exc}", file=sys.stderr)
            return 1
    print(f"冒煙測試通過（{time.monotonic() - started:.1f} 秒）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
