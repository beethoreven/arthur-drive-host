"""在一個主控台裡執行指令，等它印出某一段文字，再像使用者在那個主控台按 Ctrl+C 一樣送出 Ctrl+C。

用法：python console_ctrl_c.py <看到這段文字就送 Ctrl+C> <輸出寫到這個檔案> <指令 …>
結束時在 stdout 印一行 JSON：
- exit_code：指令的結束代碼；等太久被強制結束時是 null。
- seconds：從送出 Ctrl+C 到指令結束花了幾秒；沒等到那段文字時是 null。

為什麼要這一層：Ctrl+C 只能送給同一個主控台裡的所有行程。測試自己的主控台不能拿來送（會打斷測試本身），
用 CREATE_NEW_PROCESS_GROUP 起的子行程又收不到 Ctrl+C。所以測試用一個新的、隱藏的主控台起這個腳本，
它在同一個主控台裡起要測的指令，自己不理會 Ctrl+C，再送出去。只在 Windows 上用。
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from typing import IO

READY_TIMEOUT = 60.0
"""等指令印出那段文字最多幾秒（第一次啟動時防毒軟體可能會先掃過 Python）。"""

IDLE_BEFORE_CTRL_C = 2.5
"""看到那段文字之後再等幾秒才按 Ctrl+C：讓指令進入平常閒著等待的狀態（人通常也是這時候按），
而不是還在啟動途中。啟動途中按下的話，主執行緒正在跑，馬上就處理得到，測不出等待中收不到 Ctrl+C 的問題。
不用整數秒：指令每秒醒來一次，整數秒會剛好按在它醒來的時候，量到的時間偏短。"""

EXIT_TIMEOUT = 20.0
"""送出 Ctrl+C 之後，等指令結束最多幾秒；超過就強制結束它。"""


def pump(stream: IO[bytes], log: IO[bytes], lines: queue.Queue[bytes | None]) -> None:
    """把指令的輸出照原樣寫進檔案，同時交給主執行緒比對。"""
    try:
        for raw in stream:
            log.write(raw)
            log.flush()
            lines.put(raw)
    finally:
        lines.put(None)


def main() -> int:
    ready, log_path, *command = sys.argv[1:]
    marker = ready.encode("utf-8")
    # 父行程被設成不理會 Ctrl+C 的話，這個設定會一路傳給子行程；先改回正常處理，要測的指令才收得到。
    ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # 這個腳本自己不理會 Ctrl+C
    sent_at: float | None = None
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        assert proc.stdout is not None
        lines: queue.Queue[bytes | None] = queue.Queue()
        reader = threading.Thread(target=pump, args=(proc.stdout, log, lines), daemon=True)
        reader.start()
        deadline = time.monotonic() + READY_TIMEOUT
        while sent_at is None:
            try:
                raw = lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                break  # 沒等到：下面直接收掉指令
            if raw is None:
                break  # 指令自己結束了
            if marker in raw:
                time.sleep(IDLE_BEFORE_CTRL_C)
                sent_at = time.monotonic()
                os.kill(0, signal.CTRL_C_EVENT)  # 0：這個主控台裡的所有行程
        try:
            exit_code: int | None = proc.wait(timeout=EXIT_TIMEOUT if sent_at is not None else 1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            exit_code = None
        finished_at = time.monotonic()
        reader.join(5)
    seconds = None if sent_at is None else round(finished_at - sent_at, 2)
    print(json.dumps({"exit_code": exit_code, "seconds": seconds}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
