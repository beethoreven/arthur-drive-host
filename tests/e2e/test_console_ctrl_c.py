"""在命令列視窗按下 Ctrl+C：服務與 client 的 agent 都要收尾後正常結束，而且不用等太久。

Ctrl+Break（給程式用的停止方式，例如之後的阿舍雲管理）在 test_end_to_end.py 裡測；這裡測你在命令列視窗
真的按下 Ctrl+C。兩者在程式裡走的路不同：服務收到 Ctrl+C 是 KeyboardInterrupt，收到 Ctrl+Break 是訊號處理函式。
"""

from __future__ import annotations

import logging
import sys

import pytest

from e2e_harness import PORT_LINE, host_command, press_ctrl_c, run_host, run_python

pytestmark = [pytest.mark.e2e, pytest.mark.windows]

log = logging.getLogger(__name__)

STOP_LIMIT = 5.0
"""按下 Ctrl+C 之後幾秒內要結束。主執行緒每秒醒來一次，加上收尾，通常一兩秒。"""


def test_service_stops_cleanly_on_ctrl_c(tmp_path):
    home, data = tmp_path / "host-home", tmp_path / "data"
    setup = run_host("--home", str(home), "setup", "--data", str(data))
    assert setup.returncode == 0, setup.stdout + setup.stderr
    log_path = tmp_path / "serve.log"
    serve = host_command("--home", str(home), "serve", "--port", "0", "--public-port", "0")
    result = press_ctrl_c([*serve, "--no-power-management"], ready=PORT_LINE, log_path=log_path)
    log.info("服務：%s", result)
    output = log_path.read_text(encoding="utf-8", errors="replace")
    assert result["seconds"] is not None, f"服務沒有印出埠號：\n{output}"
    assert result["exit_code"] == 0, f"結束代碼 {result['exit_code']}：\n{output}"
    assert result["seconds"] < STOP_LIMIT, f"按下 Ctrl+C 之後 {result['seconds']} 秒才結束"
    assert "收到 Ctrl+C" in output and "服務已停止" in output, output


def test_agent_stops_cleanly_on_ctrl_c(cloud, tmp_path):
    base = ["-m", "arthur_drive", "--home", str(tmp_path / "client-home"), "--profile", "diary"]
    setup = run_python(*base, "setup", "--url", cloud.url, "--key-file", str(cloud.key_file))
    assert setup.returncode == 0, setup.stdout + setup.stderr
    log_path = tmp_path / "agent.log"
    result = press_ctrl_c([sys.executable, *base, "agent"], ready="按 Ctrl+C 結束", log_path=log_path)
    log.info("agent：%s", result)
    output = log_path.read_text(encoding="utf-8", errors="replace")
    assert result["seconds"] is not None, f"agent 沒有印出開始的訊息：\n{output}"
    assert result["exit_code"] == 0, f"結束代碼 {result['exit_code']}：\n{output}"
    assert result["seconds"] < STOP_LIMIT, f"按下 Ctrl+C 之後 {result['seconds']} 秒才結束"
    assert "停止在背景送佇列" in output, output
