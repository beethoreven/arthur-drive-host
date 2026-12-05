"""端對端：照阿舍雲管理的啟動方式跑服務，文字紀錄檔（logs\\host.log）要寫得進去。

阿舍雲管理的啟動方式（HostProcess.cs）：`--home <設定資料夾> serve`、管理入口的權杖放在環境變數、
標準輸入、輸出、錯誤三個都接管線，不開主控台視窗。設了 ARTHUR_DRIVE_TEST_HOST_EXE 時用打包好的執行檔跑。
"""

from __future__ import annotations

import http.client
import os
import queue
import secrets
import subprocess
import threading
import time

import pytest
from e2e_harness import STARTUP_TIMEOUT, STOP_TIMEOUT, clean_env, host_command

pytestmark = pytest.mark.e2e

ADMIN_LINE = "ARTHUR_DRIVE_ADMIN_PORT="


def _drain(stream, lines: queue.Queue) -> None:
    for raw in stream:
        lines.put(raw.decode("utf-8", "replace").strip())
    lines.put(None)


def test_service_started_like_the_manager_writes_host_log(tmp_path):
    home = tmp_path / "home"
    token = secrets.token_hex(32)
    env = {**clean_env(), "ARTHUR_DRIVE_ADMIN_TOKEN": token}
    proc = subprocess.Popen(
        host_command("--home", str(home), "serve", "--no-power-management"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,  # type: ignore[attr-defined]
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    proc.stdin.close()  # 阿舍雲管理接上管線但不寫東西
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=_drain, args=(proc.stdout, lines), daemon=True).start()
    errors: queue.Queue = queue.Queue()
    threading.Thread(target=_drain, args=(proc.stderr, errors), daemon=True).start()
    try:
        port = None
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while port is None:
            line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
            assert line is not None, "服務沒印出管理入口的埠號就結束了"
            if line.startswith(ADMIN_LINE):
                port = int(line[len(ADMIN_LINE) :])
        log_file = home / "logs" / "host.log"
        deadline = time.monotonic() + 10
        while not (log_file.exists() and "啟動中" in log_file.read_text(encoding="utf-8", errors="replace")):
            assert time.monotonic() < deadline, "host.log 沒有寫入啟動的那一行"
            time.sleep(0.1)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", "/admin/v1/shutdown", headers={"Authorization": f"Bearer {token}"})
        assert conn.getresponse().status == 202
        conn.close()
        assert proc.wait(timeout=STOP_TIMEOUT + 30) == 0
        text = log_file.read_text(encoding="utf-8")
        assert "服務已停止" in text, "收尾的那一行也要寫進 host.log"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=STOP_TIMEOUT)
