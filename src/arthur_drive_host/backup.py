"""資料庫的備份：資料庫被清空或換掉時（例如防毒軟體的沙箱、誤刪），救得回設定、金鑰、分享與連結。

放在設定資料夾的 backups\\ 裡，兩種：
- latest.db：每次改了設定、程式、分享、人員、公開連結之後存一份（覆蓋上一份）。
- daily-YYYY-MM-DD.db：每天第一次有機會時存一份，留最近 DAILY_KEEP 天。

用 SQLite 的備份 API 複製，拿到的是一致的快照，不會複製到寫了一半的狀態，也不必停服務。
資料庫裡沒有雲端資料夾的位置（還沒設定，或已經被清空）時不存：被清空的資料庫不能把好的備份蓋掉。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import sqlite3
import threading

from arthur_drive_host.db import Database
from arthur_drive_host.timeutil import to_iso

log = logging.getLogger(__name__)

DAILY_KEEP = 7
LATEST_NAME = "latest.db"
_DAILY_PATTERN = re.compile(r"^daily-(\d{4}-\d{2}-\d{2})\.db$")


def _has_data_root(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute("SELECT value FROM settings WHERE key = 'data_root'").fetchone()
    except sqlite3.DatabaseError:
        return False
    return row is not None and row[0] not in (None, "null", '""')


class Backups:
    def __init__(self, folder: str, db: Database) -> None:
        self.folder = folder
        self.db = db
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 存

    def save(self, today: dt.date) -> None:
        """存 latest.db；今天還沒有每日備份的話也存一份。失敗只記紀錄，不影響原本的動作。"""
        try:
            with self._lock:
                source = self.db.connection()
                if not _has_data_root(source):
                    return
                os.makedirs(self.folder, exist_ok=True)
                self._copy(source, os.path.join(self.folder, LATEST_NAME))
                daily = os.path.join(self.folder, f"daily-{today.isoformat()}.db")
                if not os.path.exists(daily):
                    self._copy(source, daily)
                    self._prune()
        except (OSError, sqlite3.Error):
            log.exception("備份資料庫失敗")

    @staticmethod
    def _copy(source: sqlite3.Connection, destination: str) -> None:
        temporary = destination + ".tmp"
        if os.path.exists(temporary):
            os.remove(temporary)
        target = sqlite3.connect(temporary)
        try:
            source.backup(target)
            # 備份檔用一般的日誌模式：單一個檔案，複製、還原都只要處理它。
            target.execute("PRAGMA journal_mode=DELETE")
        finally:
            target.close()
        os.replace(temporary, destination)

    def _prune(self) -> None:
        dailies = sorted(name for name in os.listdir(self.folder) if _DAILY_PATTERN.match(name))
        for name in dailies[:-DAILY_KEEP]:
            try:
                os.remove(os.path.join(self.folder, name))
            except OSError:
                log.warning("刪不掉舊的每日備份：%s", name)

    # ------------------------------------------------------------ 列出與還原

    def candidates(self) -> list[dict[str, object]]:
        """可以拿來還原的備份（裡面有雲端資料夾的位置），新的在前。"""
        if not os.path.isdir(self.folder):
            return []
        names = [LATEST_NAME] + sorted(
            (name for name in os.listdir(self.folder) if _DAILY_PATTERN.match(name)), reverse=True
        )
        found = []
        for name in names:
            path = os.path.join(self.folder, name)
            if not os.path.isfile(path):
                continue
            summary = self._summary(path)
            if summary is not None:
                summary["name"] = name
                summary["taken_at"] = to_iso(dt.datetime.fromtimestamp(os.path.getmtime(path), dt.timezone.utc))
                found.append(summary)
        found.sort(key=lambda item: str(item["taken_at"]), reverse=True)
        return found

    @staticmethod
    def _summary(path: str) -> dict[str, object] | None:
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error:
            return None
        try:
            if not _has_data_root(conn):
                return None
            data_root = conn.execute("SELECT value FROM settings WHERE key = 'data_root'").fetchone()[0]

            def count(table: str) -> int:
                return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

            return {
                "data_root": json.loads(data_root),
                "apps": count("apps"),
                "shares": count("shares"),
                "links": count("links"),
            }
        except (sqlite3.Error, ValueError):
            return None
        finally:
            conn.close()

    def path_of(self, name: str) -> str:
        """只接受 candidates() 列得出來的名稱，不接受路徑。"""
        if name != LATEST_NAME and not _DAILY_PATTERN.match(name):
            raise ValueError(f"不認得的備份：{name}")
        path = os.path.join(self.folder, name)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"找不到備份：{name}")
        return path

    def restore_into(self, name: str) -> None:
        """把備份的內容整個複製進目前的資料庫（服務開著也可以：用 SQLite 的備份 API 寫進去）。"""
        path = self.path_of(name)
        with self._lock:
            source = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            try:
                if not _has_data_root(source):
                    raise ValueError(f"這份備份裡沒有雲端資料夾的位置：{name}")
                source.backup(self.db.connection())
            finally:
                source.close()
            # 備份可能是舊版留下的：補上之後加的資料表與欄位。
            self.db.upgrade()
