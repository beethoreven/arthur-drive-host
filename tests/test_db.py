"""資料庫：好幾個連線同時第一次打開、交易失敗時的退回、版本核對。"""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from arthur_drive_host.db import Database


def hold_write_lock(path: str, seconds: float) -> sqlite3.Connection:
    """像另一個行程正在寫入：拿著寫入鎖，seconds 秒後放開。"""
    other = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    other.execute("BEGIN IMMEDIATE")
    threading.Timer(seconds, lambda: other.execute("ROLLBACK")).start()
    return other


def test_first_open_waits_while_another_connection_is_writing(tmp_path):
    """新的資料庫檔案正被別的連線寫入時，切換 WAL 會直接回「database is locked」，不照等待時間等。
    要自己重試，服務或管理指令才不會因為同時啟動就打不開資料庫。"""
    path = str(tmp_path / "x.db")
    other = hold_write_lock(path, 0.5)
    started = time.monotonic()
    db = Database(path)
    elapsed = time.monotonic() - started
    assert 0.3 < elapsed < 5, f"要等對方放開寫入鎖再繼續；花了 {elapsed:.2f} 秒"
    db.close()
    other.close()


def test_database_from_a_newer_version_is_refused(tmp_path):
    path = str(tmp_path / "x.db")
    Database(path).close()
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("UPDATE meta SET value = '99' WHERE key = 'schema_version'")
    conn.close()
    with pytest.raises(RuntimeError, match="較新版本"):
        Database(path)


def test_error_after_sqlite_already_rolled_back_is_not_masked(tmp_path):
    """磁碟滿這類錯誤，SQLite 會自己退回整個交易；這時再下 ROLLBACK 會把原本的錯誤換成「沒有交易」。"""
    db = Database(str(tmp_path / "x.db"))
    with pytest.raises(ValueError, match="原本的錯誤"):
        with db.transaction() as conn:
            conn.execute("ROLLBACK")  # 模擬 SQLite 已經自己退回
            raise ValueError("原本的錯誤")
    with db.transaction() as conn:
        conn.execute("INSERT INTO settings(key, value) VALUES('a', '1')")
    db.close()


def test_failed_commit_is_rolled_back_and_the_connection_stays_usable(tmp_path):
    db = Database(str(tmp_path / "x.db"))
    conn = db.connection()
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE child(parent_id INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction() as tx:
            tx.execute("INSERT INTO child(parent_id) VALUES(99)")  # 到 COMMIT 才檢查：COMMIT 失敗
    assert not conn.in_transaction, "COMMIT 失敗後交易還開著：要退回"
    with db.transaction() as tx:
        tx.execute("INSERT INTO settings(key, value) VALUES('a', '1')")
    assert conn.execute("SELECT COUNT(*) FROM child").fetchone()[0] == 0
    db.close()
