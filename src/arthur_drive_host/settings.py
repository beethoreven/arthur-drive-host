"""設定的讀寫。值以 JSON 存在資料庫裡；服務每次用到都直接讀，經過管理入口改了馬上生效。"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from arthur_drive_host.core import rules
from arthur_drive_host.db import Database
from arthur_drive_host.timeutil import from_iso, to_iso

_MISSING = object()


class Settings:
    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------ 通用

    def get(self, key: str, default: Any = None) -> Any:
        row = self.db.connection().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return default if row is None else json.loads(row["value"])

    def set(self, key: str, value: Any) -> None:
        self.db.connection().execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )

    def delete(self, key: str) -> None:
        self.db.connection().execute("DELETE FROM settings WHERE key = ?", (key,))

    # ------------------------------------------------------------ 雲端資料夾與埠號

    @property
    def data_root(self) -> str | None:
        return self.get("data_root")

    @data_root.setter
    def data_root(self, value: str) -> None:
        self.set("data_root", value)

    # ------------------------------------------------------------ 數字設定（範圍見 rules.SETTING_LIMITS）

    def get_int(self, name: str) -> int:
        return int(self.get(name, rules.SETTING_LIMITS[name][2]))

    def set_int(self, name: str, value: object) -> int:
        number = rules.validate_setting_int(name, value)
        self.set(name, number)
        return number

    @property
    def private_port(self) -> int:
        return self.get_int("private_port")

    @private_port.setter
    def private_port(self, value: int) -> None:
        self.set_int("private_port", value)

    @property
    def public_port(self) -> int:
        return self.get_int("public_port")

    @public_port.setter
    def public_port(self, value: int) -> None:
        self.set_int("public_port", value)

    # ------------------------------------------------------------ 空間

    @property
    def quota_gb(self) -> int:
        return self.get_int("quota_gb")

    @quota_gb.setter
    def quota_gb(self, value: object) -> None:
        self.set_int("quota_gb", value)

    @property
    def quota_bytes(self) -> int:
        return self.quota_gb * rules.GB

    @property
    def min_free_disk_bytes(self) -> int:
        return self.get_int("min_free_disk_gb") * rules.GB

    @property
    def others_file_limit_bytes(self) -> int:
        return self.get_int("others_file_limit_mb") * rules.MB

    @property
    def trash_retention(self) -> dt.timedelta | None:
        """垃圾桶裡的東西放多久之後自動清掉；None＝不自動清（設成 0 天）。"""
        days = self.get_int("trash_retention_days")
        return dt.timedelta(days=days) if days > 0 else None

    @property
    def usage_bytes(self) -> int:
        row = self.db.connection().execute("SELECT value FROM counters WHERE name = 'usage_bytes'").fetchone()
        return 0 if row is None else max(0, int(row["value"]))

    def add_usage(self, delta: int) -> None:
        # 不能寫成 value + excluded.value：excluded.value 是「本來要插入的值」，
        # 已經被 MAX(0, …) 夾過，負的增減量會變成 0。
        self.db.connection().execute(
            "INSERT INTO counters(name, value) VALUES('usage_bytes', MAX(0, :delta)) "
            "ON CONFLICT(name) DO UPDATE SET value = MAX(0, value + :delta)",
            {"delta": int(delta)},
        )

    def set_usage(self, total: int, scanned_at: dt.datetime) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO counters(name, value) VALUES('usage_bytes', ?) "
                "ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                (total,),
            )
            conn.execute(
                "INSERT INTO settings(key, value) VALUES('usage_scanned_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(to_iso(scanned_at)),),
            )

    @property
    def usage_scanned_at(self) -> dt.datetime | None:
        return from_iso(self.get("usage_scanned_at"))

    # ------------------------------------------------------------ 清醒時段

    @property
    def schedule(self) -> tuple[rules.Window, ...]:
        return rules.parse_schedule(self.get("schedule", list(rules.DEFAULT_SCHEDULE)))

    @schedule.setter
    def schedule(self, windows: tuple[rules.Window, ...] | list[rules.Window]) -> None:
        self.set("schedule", [window.to_dict() for window in windows])

    @property
    def keep_awake_until(self) -> dt.datetime | None:
        return from_iso(self.get("keep_awake_until"))

    @keep_awake_until.setter
    def keep_awake_until(self, value: dt.datetime | None) -> None:
        self.set("keep_awake_until", to_iso(value))

    @property
    def skip_until(self) -> dt.datetime | None:
        return from_iso(self.get("skip_until"))

    @skip_until.setter
    def skip_until(self, value: dt.datetime | None) -> None:
        self.set("skip_until", to_iso(value))

    # ------------------------------------------------------------ 網頁與公開入口

    @property
    def owner_email(self) -> str | None:
        """擁有者（你）的 Google 帳號。用它登入網頁的人看得到、改得了全部檔案。"""
        return self.get("owner_email")

    @owner_email.setter
    def owner_email(self, value: str | None) -> None:
        self.set("owner_email", rules.validate_email(value) if value else None)

    @property
    def google_client_id(self) -> str | None:
        return self.get("google_client_id")

    @google_client_id.setter
    def google_client_id(self, value: str | None) -> None:
        text = (value or "").strip()
        self.set("google_client_id", rules.validate_client_id(text) if text else None)

    @property
    def app_client_ids(self) -> list[str]:
        """App（阿舍雲端硬碟）用的 Google 用戶端 ID。登入時，Google 憑證的對象可以是網頁的 ID 或這裡的任何一個。

        Android 版用網頁的 ID 當伺服器用戶端 ID，憑證的對象就是網頁的 ID，不用加在這裡；
        Windows 與 Mac 版用「桌面應用程式」類型的用戶端，它的 ID 要加在這裡。
        """
        return list(self.get("app_client_ids", []))

    @app_client_ids.setter
    def app_client_ids(self, values: list[str]) -> None:
        self.set("app_client_ids", rules.validate_client_ids(values))

    def login_audiences(self) -> list[str]:
        """登入時接受的 Google 憑證對象：網頁的 ID 在最前面，再來是 App 的。"""
        audiences = [self.google_client_id] if self.google_client_id else []
        return audiences + [value for value in self.app_client_ids if value not in audiences]

    @property
    def web_url(self) -> str | None:
        """網頁的網址（放在 GitHub Pages 上）。連結與分享的網址都從這裡組出來。"""
        return self.get("web_url")

    @web_url.setter
    def web_url(self, value: str | None) -> None:
        self.set("web_url", rules.validate_web_url(value) if value else None)

    @property
    def web_origins(self) -> list[str]:
        """另外允許的網頁來源（例如本機測試用的 http://localhost:8000）。"""
        return list(self.get("web_origins", []))

    @web_origins.setter
    def web_origins(self, values: list[str]) -> None:
        origins: list[str] = []
        for value in values:
            origin = rules.validate_origin(value)
            if origin not in origins:
                origins.append(origin)
        self.set("web_origins", origins)

    @property
    def allowed_origins(self) -> list[str]:
        """讀得到公開入口回應的網頁來源：網頁網址的來源，加上另外允許的。"""
        url = self.web_url
        origins = [rules.origin_of(url)] if url else []
        return origins + [origin for origin in self.web_origins if origin not in origins]

    @property
    def archive_limit_bytes(self) -> int:
        """網頁一次打包下載的上限（壓縮前的合計）。"""
        return self.get_int("archive_limit_gb") * rules.GB

    @property
    def min_app_version(self) -> str | None:
        """App 的最低可用版本（x.y.z）；None＝不限。低於這個版本的 App 送來的請求回 426（ping 除外）。"""
        return self.get("min_app_version")

    @min_app_version.setter
    def min_app_version(self, value: str | None) -> None:
        self.set("min_app_version", rules.validate_app_version(value))

    @property
    def public_enabled(self) -> bool:
        """公開入口的總開關。關掉時公開入口對每個請求都回「已關閉」。"""
        return bool(self.get("public_enabled", False))

    @public_enabled.setter
    def public_enabled(self, value: bool) -> None:
        if not isinstance(value, bool):
            raise ValueError(f"公開入口的開關要是 true 或 false：{value!r}")
        self.set("public_enabled", value)
