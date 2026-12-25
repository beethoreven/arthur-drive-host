"""服務的資料庫（SQLite）：設定、程式的金鑰、垃圾桶、檔案檢查碼的快取、活動紀錄，
以及網頁用的人員、分享、連結、登入憑證。

平常只有服務自己開這個資料庫（管理工作都經過服務的管理入口）。WAL 模式讓
服務裡同時進行的讀寫互不阻擋，寫入時用 BEGIN IMMEDIATE 先拿到寫入鎖，忙碌時
最多等 10 秒；服務沒在執行時的 setup 與唯讀的 status 也會直接開它。
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import datetime as dt
import hashlib
import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator

from arthur_drive_host.protect import protect
from arthur_drive_host.timeutil import to_iso, utcnow

SCHEMA_VERSION = 10
"""1：第一階段。2：加上人員、分享、公開連結、登入憑證（只新增資料表，舊的資料庫直接升級）。
3：程式加上「允許從網際網路連」（apps.public_at，舊的資料庫補欄位，預設不允許）。
4：公開連結加上權限與資料夾的上限（links.role、links.quota_bytes，舊的連結是檢視、沒有上限）。
5：公開連結的隨機碼改存雜湊與加密過的值（links.code_secret，舊的連結在升級時轉換）；Google 帳號的
   身分編號（identities，第一次登入時記下）。
6：連結分成公開（不用登入，一定只能檢視）與不公開（拿到連結再用 Google 帳號登入，可以編輯）：links.access。
   升級時，原本可以編輯的公開連結降成只能檢視（links.downgraded_at 記下時間，活動紀錄各記一筆）；
   垃圾桶保留天數還是舊預設（30）的改成 0（不自動清）。
7：同一個項目、同一個權限的分享合成一筆（shares.group_id，每個人仍是一列，個別收回）；人員可以由擁有者
   設名字（people.display_name）。升級時把同項目、同權限、同項目身分的列合成一組。
8：可以編輯的分享可以設空間上限（share_quotas，照組記；沒有這一列就是不設上限）。只新增資料表。
9：網址照項目產生（items：每個資料夾或檔案一個代號，網址是 #item=<代號>）。只新增資料表。
10：垃圾桶的每一項記下算進用量多少（trash.cost，舊的沒有記、照大小算）；程式可以設空間上限
   （apps.quota_bytes，沒有就是不設上限；舊的程式都沒有設，照常能用）。"""


def link_code_hash(code: str) -> str:
    """連結的隨機碼存進資料庫的樣子（SHA-256）。隨機碼有 256 位元，不用加鹽。"""
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


LOCK_TIMEOUT = 10.0
"""等別的連線（同一個行程的其他執行緒、或另一個行程）放開資料庫最多等幾秒。"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS counters(
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS apps(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    root TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    key_hint TEXT NOT NULL,
    created_at TEXT NOT NULL,
    disabled_at TEXT,
    last_seen_at TEXT,
    last_client TEXT,
    public_at TEXT,
    quota_bytes INTEGER
);
CREATE TABLE IF NOT EXISTS trash(
    id TEXT PRIMARY KEY,
    original_path TEXT NOT NULL,
    kind TEXT NOT NULL,
    size INTEGER NOT NULL,
    deleted_at TEXT NOT NULL,
    deleted_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    cost INTEGER
);
CREATE TABLE IF NOT EXISTS hashes(
    path_key TEXT PRIMARY KEY,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    path TEXT,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS events_at ON events(at);
CREATE TABLE IF NOT EXISTS people(
    email TEXT PRIMARY KEY,
    name TEXT,
    created_at TEXT NOT NULL,
    disabled_at TEXT,
    last_login_at TEXT,
    display_name TEXT
);
CREATE TABLE IF NOT EXISTS shares(
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    path_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    email TEXT NOT NULL,
    role TEXT NOT NULL,
    created_at TEXT NOT NULL,
    disabled_at TEXT,
    disabled_reason TEXT,
    group_id INTEGER,
    UNIQUE(path_key, email)
);
CREATE INDEX IF NOT EXISTS shares_email ON shares(email);
CREATE TABLE IF NOT EXISTS share_quotas(
    group_id INTEGER PRIMARY KEY,
    quota_bytes INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS items(
    code TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    path_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS items_path ON items(path_key);
CREATE TABLE IF NOT EXISTS links(
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL,
    path_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    item_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    disabled_at TEXT,
    disabled_reason TEXT,
    last_opened_at TEXT,
    role TEXT NOT NULL DEFAULT 'viewer',
    quota_bytes INTEGER,
    code_secret TEXT,
    access TEXT NOT NULL DEFAULT 'public',
    downgraded_at TEXT
);
CREATE TABLE IF NOT EXISTS identities(
    email TEXT PRIMARY KEY,
    google_sub TEXT NOT NULL,
    first_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions(
    id INTEGER PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    email TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL,
    client TEXT
);
CREATE INDEX IF NOT EXISTS sessions_email ON sessions(email);
"""


def _enable_wal(conn: sqlite3.Connection, timeout: float) -> None:
    """把資料庫切成 WAL。

    新的資料庫檔案被好幾個行程同時第一次打開時（例如服務與管理指令一起啟動），切換 WAL 的那一步拿不到鎖會
    直接回「database is locked」，不會照連線設定的時間等（實測：6 個行程同時打開，120 次裡失敗 23 次，
    其中一部分就是這一步）。所以這一步自己重試，最多等 timeout 秒。
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc) or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._local = threading.local()
        self._lock = threading.Lock()
        self._all: dict[int, tuple[threading.Thread, sqlite3.Connection]] = {}
        try:
            self._migrate()
        except BaseException:
            self.close()
            raise

    def connection(self) -> sqlite3.Connection:
        """每個執行緒各用一條連線（同一條連線不在執行緒之間共用）。

        另外記下每一條連線，結束時 close() 才關得乾淨；執行緒結束後留下的
        連線，在下一次有新連線時順便關掉。
        """
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=LOCK_TIMEOUT, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            try:
                _enable_wal(conn, LOCK_TIMEOUT)
                conn.execute("PRAGMA synchronous=FULL")
            except BaseException:
                conn.close()
                raise
            self._local.conn = conn
            with self._lock:
                for ident, (thread, old) in list(self._all.items()):
                    if not thread.is_alive():
                        old.close()
                        del self._all[ident]
                self._all[threading.get_ident()] = (threading.current_thread(), conn)
        return conn

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connection()
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            # 磁碟滿、讀寫錯誤這類失敗，SQLite 可能已經自己把整個交易退回；這時再下 ROLLBACK 會丟出
            # 另一個錯誤，把真正的原因蓋掉。COMMIT 本身失敗時交易還開著，要退回，這條連線才能再用。
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        """關掉所有執行緒的連線。只在其他執行緒都停下來之後呼叫（服務結束、測試收尾）。"""
        with self._lock:
            for _thread, conn in self._all.values():
                conn.close()
            self._all.clear()
            self._local = threading.local()

    def upgrade(self) -> None:
        """把資料庫升級到目前的版本（例如還原了舊版留下的備份之後）。"""
        self._migrate()

    def _migrate(self) -> None:
        """建表、核對版本。整段在同一個寫入交易裡：好幾個行程同時第一次打開新的資料庫時，一次只有一個在建，
        其他的等它建完（先查再寫入版本號那一步，不這樣做會兩個行程都寫入而撞在一起）。"""
        with self.transaction() as conn:
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)", (str(SCHEMA_VERSION),)
            )
            # 這個資料庫的身分：建立時產生一次，從備份還原時跟著備份換掉。備份靠它分辨
            # 「同一個資料庫的新版本」與「被清空後重新建的另一個資料庫」（後者不能蓋掉前者的備份）。
            conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES('db_id', ?)", (secrets.token_hex(8),))
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if int(row["value"]) > SCHEMA_VERSION:
                raise RuntimeError("這個資料庫是由較新版本的阿舍雲建立的，請更新阿舍雲服務")
            if int(row["value"]) < SCHEMA_VERSION:
                # 舊版的資料庫：新的資料表上面已經建好了；舊的資料表補上新的欄位，再記下目前的版本。
                columns = {column["name"] for column in conn.execute("PRAGMA table_info(apps)")}
                if "public_at" not in columns:
                    conn.execute("ALTER TABLE apps ADD COLUMN public_at TEXT")
                if "quota_bytes" not in columns:
                    conn.execute("ALTER TABLE apps ADD COLUMN quota_bytes INTEGER")
                columns = {column["name"] for column in conn.execute("PRAGMA table_info(links)")}
                if "role" not in columns:
                    conn.execute("ALTER TABLE links ADD COLUMN role TEXT NOT NULL DEFAULT 'viewer'")
                if "quota_bytes" not in columns:
                    conn.execute("ALTER TABLE links ADD COLUMN quota_bytes INTEGER")
                if "code_secret" not in columns:
                    # 版本 5：連結的隨機碼不再明文存。code 欄改存雜湊（查詢用），隨機碼本身加密存在 code_secret。
                    conn.execute("ALTER TABLE links ADD COLUMN code_secret TEXT")
                    for row in conn.execute("SELECT id, code FROM links").fetchall():
                        conn.execute(
                            "UPDATE links SET code = ?, code_secret = ? WHERE id = ?",
                            (link_code_hash(row["code"]), protect(row["code"]), row["id"]),
                        )
                if "access" not in columns:
                    _upgrade_to_6(conn)
                if "group_id" not in {column["name"] for column in conn.execute("PRAGMA table_info(shares)")}:
                    _upgrade_to_7(conn)
                if "cost" not in {column["name"] for column in conn.execute("PRAGMA table_info(trash)")}:
                    conn.execute("ALTER TABLE trash ADD COLUMN cost INTEGER")
                conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION),))


def _upgrade_to_6(conn: sqlite3.Connection) -> None:
    """版本 6：公開／不公開。舊的連結都是公開（不用登入）的；公開的連結一定只能檢視，
    所以原本可以編輯的降成檢視（使用者的決定），活動紀錄各記一筆，阿舍雲管理的連結頁標出來。"""
    from arthur_drive_host.core import rules

    conn.execute("ALTER TABLE links ADD COLUMN access TEXT NOT NULL DEFAULT 'public'")
    conn.execute("ALTER TABLE links ADD COLUMN downgraded_at TEXT")
    now = to_iso(utcnow())
    for row in conn.execute("SELECT id, path, quota_bytes FROM links WHERE role = 'editor'").fetchall():
        conn.execute(
            "UPDATE links SET role = 'viewer', quota_bytes = NULL, downgraded_at = ? WHERE id = ?", (now, row["id"])
        )
        conn.execute(
            "INSERT INTO events(at, actor, action, path, detail) VALUES(?, 'system', 'link_downgraded', ?, ?)",
            (now, row["path"], json.dumps({"id": row["id"], "quota_bytes": row["quota_bytes"]}, ensure_ascii=False)),
        )
    conn.execute(
        "UPDATE settings SET value = ? WHERE key = 'trash_retention_days' AND value = ?",
        (json.dumps(rules.TRASH_RETENTION_DAYS), json.dumps(rules.OLD_TRASH_RETENTION_DEFAULT)),
    )


def _upgrade_to_7(conn: sqlite3.Connection) -> None:
    """版本 7：同一個項目（同一個身分）、同一個權限的分享合成一組；人員的名字由擁有者設。"""
    conn.execute("ALTER TABLE shares ADD COLUMN group_id INTEGER")
    columns = {column["name"] for column in conn.execute("PRAGMA table_info(people)")}
    if "display_name" not in columns:
        conn.execute("ALTER TABLE people ADD COLUMN display_name TEXT")
    groups: dict[tuple[str, str, str], int] = {}
    for row in conn.execute("SELECT id, path_key, role, item_id FROM shares ORDER BY id").fetchall():
        key = (row["path_key"], row["role"], row["item_id"])
        if key not in groups:
            groups[key] = next_counter(conn, "share_group_id")
        conn.execute("UPDATE shares SET group_id = ? WHERE id = ?", (groups[key], row["id"]))


def next_counter(conn: sqlite3.Connection, name: str) -> int:
    """計數器的下一個值（用過的不再用）。要在呼叫的人的交易裡。"""
    conn.execute(
        "INSERT INTO counters(name, value) VALUES(?, 1) ON CONFLICT(name) DO UPDATE SET value = value + 1", (name,)
    )
    return int(conn.execute("SELECT value FROM counters WHERE name = ?", (name,)).fetchone()[0])


EVENT_CONTEXT: contextvars.ContextVar[dict[str, object] | None] = contextvars.ContextVar("event_context", default=None)
"""這個請求寫的每一筆活動紀錄都要多帶的細節。網頁入口用它標出從 App 來的請求（via=app、app_os）。"""


@dataclasses.dataclass(frozen=True)
class Batch:
    """同一批上傳或下載（用戶端在每個請求帶 X-Arthur-Batch 與 X-Arthur-Batch-Root）。

    id 是用戶端產生的隨機編號，root 是那一批的資料夾在雲端硬碟裡的完整位置（顯示在紀錄上）。"""

    id: str
    root: str


BATCH: contextvars.ContextVar[Batch | None] = contextvars.ContextVar("event_batch", default=None)
"""這個請求屬於哪一批。設了的話，上傳與下載不各寫一筆，而是併進那一批的一筆（見 Events.record）。"""

BATCH_ACTIONS = {"upload": "upload_folder", "download": "download_batch"}
"""每個檔案的動作 → 併成一筆時的動作。"""
BATCH_TTL = dt.timedelta(hours=24)
"""同一批的對應表留多久（只放在記憶體：服務重新啟動後，同一批接下來的檔案會變成新的一筆）。"""
BATCH_MAX = 10_000
REPEAT_WINDOW = dt.timedelta(minutes=10)
"""同一個人對同一個位置重複做同一件事（打開連結、預覽、下載），這段時間內併成一筆（見 Events.record_repeat）。"""
REPEAT_FLUSH = dt.timedelta(seconds=10)
"""併成一筆時，次數超過 REPEAT_EXACT 之後最多每幾秒寫回一次（一直重複的話，不是每次都寫磁碟）。"""
REPEAT_EXACT = 20
"""前幾次每次都寫回（平常人打開幾次，次數一定準）；超過才照 REPEAT_FLUSH 節流。"""


@dataclasses.dataclass
class _RepeatRow:
    event_id: int
    count: int
    started: dt.datetime
    flushed: dt.datetime
    written: int


@dataclasses.dataclass
class _BatchRow:
    event_id: int
    count: int
    size: int
    started: dt.datetime


class Events:
    """活動紀錄：誰在什麼時候對哪個位置做了什麼。阿舍雲管理的「紀錄」頁讀這裡。"""

    def __init__(self, db: Database, *, clock: Callable[[], dt.datetime] = utcnow) -> None:
        self.db = db
        self._clock = clock
        self._batches: dict[tuple[str, str, str], _BatchRow] = {}
        self._batch_lock = threading.Lock()
        self._repeats: dict[tuple[object, ...], _RepeatRow] = {}
        self._repeat_lock = threading.Lock()

    def record(self, actor: str, action: str, path: str | None = None, **detail: object) -> int:
        """寫一筆，回傳它的編號。在一批裡（BATCH）的上傳與下載併進那一批的一筆，回傳那一筆的編號。"""
        batch = BATCH.get()
        if batch is not None and action in BATCH_ACTIONS:
            size = detail.get("size")
            return self._record_batch(actor, BATCH_ACTIONS[action], batch, size if isinstance(size, int) else 0)
        return self._insert(actor, action, path, detail)

    def record_repeat(self, actor: str, action: str, path: str | None = None, **detail: object) -> int:
        """會一直重複的紀錄（連結被打開、預覽、下載）：同一個 actor、動作、位置、細節，REPEAT_WINDOW 內
        併成一筆，detail 多 count（次數）與 last_at（最後一次）。次數最多每 REPEAT_FLUSH 寫回一次，所以一直送同樣
        請求的人只會讓這一筆的數字變大，不會讓紀錄一直變多、磁碟一直寫（一條連結每分鐘可以有 600 個請求）。
        服務重新啟動、或還沒寫回就停掉時，最後幾秒的次數可能少算。在一批裡（BATCH）的照樣併進那一批。"""
        if BATCH.get() is not None and action in BATCH_ACTIONS:
            return self.record(actor, action, path, **detail)
        key = (actor, action, path, tuple(sorted((k, repr(v)) for k, v in detail.items())))
        now = self._clock()
        with self._repeat_lock:
            row = self._repeats.get(key)
            if row is not None and now - row.started > REPEAT_WINDOW:
                row = None
            if row is None:
                if len(self._repeats) >= BATCH_MAX:
                    self._repeats = {k: v for k, v in self._repeats.items() if now - v.started <= REPEAT_WINDOW}
                    if len(self._repeats) >= BATCH_MAX:
                        self._repeats.clear()
                event_id = self._insert(actor, action, path, dict(detail))
                self._repeats[key] = _RepeatRow(event_id, 1, now, now, 1)
                return event_id
            row.count += 1
            if row.count > REPEAT_EXACT and now - row.flushed < REPEAT_FLUSH:
                return row.event_id
            row.flushed, row.written = now, row.count
            count, event_id = row.count, row.event_id
        self.update_detail(event_id, count=count, last_at=to_iso(now))
        return event_id

    def _insert(self, actor: str, action: str, path: str | None, detail: dict[str, object]) -> int:
        context = EVENT_CONTEXT.get()
        if context:
            detail = {**context, **detail}
        cursor = self.db.connection().execute(
            "INSERT INTO events(at, actor, action, path, detail) VALUES(?, ?, ?, ?, ?)",
            (
                to_iso(self._clock()),
                actor,
                action,
                path,
                json.dumps(detail, ensure_ascii=False) if detail else None,
            ),
        )
        return int(cursor.lastrowid or 0)

    def update_detail(self, event_id: int, **changes: object) -> None:
        """改一筆紀錄的細節（只改給的欄位）。"""
        conn = self.db.connection()
        row = conn.execute("SELECT detail FROM events WHERE id = ?", (event_id,)).fetchone()
        if row is None:
            return
        detail = json.loads(row["detail"]) if row["detail"] else {}
        detail.update(changes)
        conn.execute("UPDATE events SET detail = ? WHERE id = ?", (json.dumps(detail, ensure_ascii=False), event_id))

    def _record_batch(self, actor: str, action: str, batch: Batch, size: int) -> int:
        key = (actor, batch.id, action)
        now = self._clock()
        # 整段拿著鎖：同一批的兩個檔案同時完成時，不會各自開一筆。
        with self._batch_lock:
            row = self._batches.get(key)
            if row is not None and now - row.started > BATCH_TTL:
                row = None
            if row is None:
                if len(self._batches) >= BATCH_MAX:
                    self._batches = {k: v for k, v in self._batches.items() if now - v.started <= BATCH_TTL}
                    if len(self._batches) >= BATCH_MAX:
                        self._batches.clear()
                event_id = self._insert(actor, action, batch.root, {"count": 1, "size": size})
                self._batches[key] = _BatchRow(event_id, 1, size, now)
                return event_id
            row.count += 1
            row.size += size
            self.update_detail(row.event_id, count=row.count, size=row.size)
            return row.event_id

    def recent(self, limit: int = 50) -> list[dict[str, object]]:
        return self.query(limit=limit)

    def query(
        self,
        *,
        limit: int = 50,
        before_id: int | None = None,
        actor: str | None = None,
        action: str | None = None,
        text: str | None = None,
    ) -> list[dict[str, object]]:
        """由新到舊。before_id 用來往前翻頁；actor、action 完全相符；text 比對位置與細節。

        actor 給 link:<編號> 時，也包括登入後經由這條連結的人（link:<編號>:<信箱>）；
        給 outside 時是經過公開入口的全部（網頁、App、連結：web: 與 link: 開頭的）。
        """
        clauses, params = [], []
        if before_id is not None:
            clauses.append("id < ?")
            params.append(before_id)
        if actor == "outside":
            clauses.append("(substr(actor, 1, 4) = 'web:' OR substr(actor, 1, 5) = 'link:')")
        elif actor and actor.startswith("link:") and actor.count(":") == 1:
            clauses.append("(actor = ? OR substr(actor, 1, ?) = ?)")
            params.extend([actor, len(actor) + 1, actor + ":"])
        elif actor:
            clauses.append("actor = ?")
            params.append(actor)
        if action:
            clauses.append("action = ?")
            params.append(action)
        if text:
            clauses.append("(path LIKE ? ESCAPE '\\' OR detail LIKE ? ESCAPE '\\')")
            pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            params.extend([pattern, pattern])
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        rows = self.db.connection().execute(
            f"SELECT id, at, actor, action, path, detail FROM events {where}ORDER BY id DESC LIMIT ?",
            (*params, max(1, min(int(limit), 1000))),
        )
        return [
            {**dict(row), "detail": json.loads(row["detail"]) if row["detail"] else {}}
            for row in rows
        ]

    def get(self, event_id: int) -> dict[str, object] | None:
        row = self.db.connection().execute(
            "SELECT id, at, actor, action, path, detail FROM events WHERE id = ?", (event_id,)
        ).fetchone()
        if row is None:
            return None
        return {**dict(row), "detail": json.loads(row["detail"]) if row["detail"] else {}}

    def latest_at(self) -> str | None:
        row = self.db.connection().execute("SELECT MAX(at) FROM events").fetchone()
        return row[0] if row else None

    def purge_before(self, cutoff_iso: str) -> int:
        cursor = self.db.connection().execute("DELETE FROM events WHERE at < ?", (cutoff_iso,))
        return cursor.rowcount

    def purge_excess(self, keep: int) -> int:
        """只留最新的 keep 筆，其餘從最舊的刪。"""
        conn = self.db.connection()
        row = conn.execute("SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET ?", (keep,)).fetchone()
        if row is None:
            return 0
        return conn.execute("DELETE FROM events WHERE id <= ?", (row["id"],)).rowcount
