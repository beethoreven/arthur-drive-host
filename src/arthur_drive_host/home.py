"""服務自己的資料放哪裡：設定、資料庫、紀錄都在 %LocalAppData%\\ArthurDrive，不在雲端資料夾裡。

位置在執行時才決定（--home 參數 > ARTHUR_DRIVE_HOST_HOME 環境變數 > 預設），
不在匯入模組時讀環境變數。
"""

from __future__ import annotations

import hashlib
import os


class Home:
    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = os.path.abspath(os.fspath(path))

    @classmethod
    def locate(cls, override: str | None = None) -> Home:
        if override:
            return cls(override)
        configured = os.environ.get("ARTHUR_DRIVE_HOST_HOME")
        if configured:
            return cls(configured)
        base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
        return cls(os.path.join(base, "ArthurDrive"))

    @property
    def db_path(self) -> str:
        return os.path.join(self.path, "arthur-drive.db")

    @property
    def logs_dir(self) -> str:
        return os.path.join(self.path, "logs")

    @property
    def runtime_path(self) -> str:
        """服務執行中才有的檔案：管理入口的埠號與權杖。管理指令靠它找到服務；服務結束時刪掉。"""
        return os.path.join(self.path, "runtime.json")

    @property
    def _tag(self) -> str:
        return hashlib.sha256(os.path.normcase(self.path).encode("utf-8")).hexdigest()[:16]

    @property
    def mutex_name(self) -> str:
        """同一個設定資料夾只能有一個服務在跑。"""
        return f"Local\\ArthurDrive-{self._tag}-instance"

    def ensure(self) -> None:
        os.makedirs(self.logs_dir, exist_ok=True)

    def __repr__(self) -> str:
        return f"Home({self.path!r})"
