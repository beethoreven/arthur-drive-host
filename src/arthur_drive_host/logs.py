"""服務紀錄：寫到 %LocalAppData%\\ArthurDrive\\logs\\host.log（UTF-8），滿 20 MB 把舊的改名成 host.log.old。"""

from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler

LOG_FILE = "host.log"
MAX_LOG_BYTES = 20 * 1024 * 1024
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def configure_stdio() -> None:
    """輸出被導到管線或檔案時（例如阿舍雲管理讀取服務的輸出），一律用 UTF-8、逐行送出。

    不設定的話，Windows 上會用系統的舊編碼（中文字可能變成問號），而且輸出會被
    整塊緩衝，讀取的一方遲遲等不到埠號那一行。
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)


def setup_logging(logs_dir: str | None, *, level: int = logging.INFO, console: bool = True) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    formatter = logging.Formatter(FORMAT)
    if logs_dir:
        os.makedirs(logs_dir, exist_ok=True)
        handler = RotatingFileHandler(
            os.path.join(logs_dir, LOG_FILE), maxBytes=MAX_LOG_BYTES, backupCount=1, encoding="utf-8", delay=True
        )
        handler.namer = lambda name: name[:-2] + ".old" if name.endswith(".1") else name
        handler.setFormatter(formatter)
        root.addHandler(handler)
    if console:
        stream = logging.StreamHandler(sys.stderr)
        stream.setFormatter(formatter)
        root.addHandler(stream)
