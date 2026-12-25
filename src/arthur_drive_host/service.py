"""把各部分組成一個服務：資料庫、存放、權限、清醒管理、維護工作，以及三個入口。

三個入口各自是獨立的程式、各聽各的埠，都只聽 127.0.0.1：
- 管理入口（阿舍雲管理與管理指令用）：每次啟動才產生的隨機權杖，埠號由系統挑。最先開。
- 私人入口（你的程式用）：tailscale serve 只開給你自己的裝置。
- 公開入口（網頁用）：Tailscale Funnel 開到網際網路。
還沒設定雲端資料夾時只開管理入口，等阿舍雲管理（或 setup 指令）選好資料夾才開另外兩個。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import secrets
import threading
from collections.abc import Callable

from arthur_drive_host.access import Access, Items, Links, People, Shares, follow_explorer_change, refresh_file_ids
from arthur_drive_host.archives import Archives
from arthur_drive_host.authz import Apps
from arthur_drive_host.awake import Activity, AwakeManager, PowerBackend, ThreadPower, WindowsPower
from arthur_drive_host.backup import Backups
from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import DataRoot
from arthur_drive_host.db import Database, Events
from arthur_drive_host.explorer import ExplorerWatcher
from arthur_drive_host.folder_backup import FolderBackup
from arthur_drive_host.folder_quota import FolderQuotas
from arthur_drive_host.home import Home
from arthur_drive_host.limits import Slots
from arthur_drive_host.recycle import DeletedItems, RecycleKeeper
from arthur_drive_host.resumable import ResumableUploads
from arthur_drive_host.server import HttpServer, PortUnavailable
from arthur_drive_host.sessions import Sessions
from arthur_drive_host.settings import Settings
from arthur_drive_host.storage import Conflict, Listener, Storage, StorageError
from arthur_drive_host.thumbs import Thumbnails
from arthur_drive_host.timeutil import to_iso, utcnow

log = logging.getLogger(__name__)

PRIVATE_HOST = "127.0.0.1"

MAINTENANCE_STOP_WAIT = 30
"""停止服務時，最多等還在跑的維護工作幾秒（阿舍雲管理等服務結束的時間要比這個長）。"""

MIN_ADMIN_TOKEN_LENGTH = 32


class SetupRequired(StorageError):
    """還沒設定雲端資料夾（或設定的資料夾不見了）。"""

    status, code = 409, "setup_required"


def configure_data_root(settings: Settings, folder: str, *, create: bool) -> DataRoot:
    """檢查並記下雲端資料夾。服務的管理入口與服務沒在執行時的 setup 指令共用這一段。"""
    folder = os.path.abspath(folder)
    try:
        if not os.path.isdir(folder):
            if not create:
                raise SetupRequired(f"資料夾不存在：{folder}")
            if not os.path.isdir(os.path.dirname(folder)):
                raise SetupRequired(f"上一層資料夾不存在：{os.path.dirname(folder)}")
            os.mkdir(folder)
            log.info("建立了雲端資料夾：%s", folder)
        root = DataRoot(folder)
    except OSError as exc:
        # 例如沒有權限在那裡建資料夾（阿舍雲要在裡面建隱藏的 .arthur-drive）。
        raise SetupRequired(f"沒辦法使用這個資料夾：{exc}") from exc
    settings.data_root = root.path
    return root


class Maintenance:
    """維護工作（清暫存、清過期的垃圾桶、紀錄與登入憑證、重新計算用量）：在背景執行緒跑，同時只跑一份。

    服務啟動時、每個清醒時段開始時各跑一次。
    """

    def __init__(self, storage: Storage, extra: list[Callable[[], object]] | None = None) -> None:
        self._storage = storage
        self._extra = extra or []
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.last_result: dict[str, int] | None = None

    def trigger(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._thread = threading.Thread(target=self._run, name="maintenance", daemon=True)
            self._thread.start()
            return True

    def _run(self) -> None:
        try:
            result = self._storage.run_maintenance()
            for task in self._extra:
                task()
            self.last_result = result
        except Exception:
            log.exception("維護工作失敗")

    def join(self, timeout: float | None = None) -> bool:
        """等維護工作跑完。回傳現在是不是已經沒在跑（timeout 到了還在跑就是 False）。"""
        with self._lock:
            thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        return not thread.is_alive()


class BackupMarker(Listener):
    """經過阿舍雲的上傳、建資料夾、搬移、刪除、救回之後，替雲端資料夾的備份標「有改動」。"""

    def __init__(self, backup: FolderBackup) -> None:
        self.backup = backup

    def moved(self, old: tuple[str, ...], new: tuple[str, ...]) -> None:
        self.backup.mark_dirty()

    def deleted(self, segments: tuple[str, ...]) -> None:
        self.backup.mark_dirty()

    def restored(self, segments: tuple[str, ...]) -> None:
        self.backup.mark_dirty()

    def uploaded(self, segments: tuple[str, ...], size: int) -> None:
        self.backup.mark_dirty()

    def created(self, segments: tuple[str, ...]) -> None:
        self.backup.mark_dirty()  # 空資料夾也要備份，不要等別的東西有變動


class PublicEntrance:
    """公開入口的 WSGI：/api/ 開頭的請求交給程式的 API，其他的交給網頁的 API。

    兩邊各自驗身分：網頁的 API 認 Google 登入憑證與連結，程式的 API 只認金鑰。
    """

    PROGRAM_PREFIX = "/api/"

    def __init__(self, web, program) -> None:
        self.web = web
        self.program = program

    def __call__(self, environ, start_response):
        target = self.program if environ.get("PATH_INFO", "").startswith(self.PROGRAM_PREFIX) else self.web
        return target(environ, start_response)


class Service:
    def __init__(
        self,
        home: Home,
        *,
        manage_power: bool = True,
        power: PowerBackend | None = None,
        clock: Callable[[], dt.datetime] = utcnow,
        disk_free: Callable[[str], int] | None = None,
        google_verifier: Callable | None = None,
        admin_token: str | None = None,
        watch_explorer: bool = True,
        recycle_bin_dirs: Callable[[], list[str]] | None = None,
    ) -> None:
        if admin_token is not None and len(admin_token) < MIN_ADMIN_TOKEN_LENGTH:
            raise ValueError(f"管理入口的權杖至少要 {MIN_ADMIN_TOKEN_LENGTH} 個字元")
        self.home = home
        self.clock = clock
        self.db = Database(home.db_path)
        self.settings = Settings(self.db)
        self.events = Events(self.db, clock=clock)
        self.backups = Backups(os.path.join(home.path, "backups"), self.db)
        self.apps = Apps(self.db, clock=clock)
        self.sessions = Sessions(self.db, clock=clock)
        self.people = People(self.db, clock=clock)
        if google_verifier is None:
            try:
                from arthur_drive_host.auth_google import GoogleVerifier
            except BaseException:
                self.db.close()
                raise
            google_verifier = GoogleVerifier()
        self.google_verifier = google_verifier
        self.admin_token = admin_token or secrets.token_hex(32)
        self.public_slots = Slots()
        """公開入口同時處理中的請求（網頁與程式共用：它們用的是同一批執行緒）。"""
        self.stop_requested = threading.Event()
        """有人要服務停下來（管理入口的 shutdown、Ctrl+C、Ctrl+Break）。serve 指令等的就是它。"""
        self.started_at: dt.datetime | None = None
        self.last_checks: dict[str, object] | None = None
        self.state_listeners: list[Callable[[], None]] = []
        """啟動之後狀態又變了（第一次設定完成或失敗）時呼叫。serve 用它再印一次狀態行給阿舍雲管理。"""
        self._manage_power = manage_power
        self._power_override = power
        self._disk_free = disk_free
        self._watch_explorer = watch_explorer and os.name == "nt"
        self._recycle_bin_dirs = recycle_bin_dirs
        # 可重入：setup 拿著它記下資料夾、再開始存放，兩個同時送來的 setup 不會一前一後各記一個資料夾。
        self._storage_lock = threading.RLock()
        self._requested_ports: tuple[int | None, int | None] = (None, None)
        self.admin_port: int | None = None
        self.private_port: int | None = None
        self.public_port: int | None = None
        self.admin_server: HttpServer | None = None
        self.private_server: HttpServer | None = None
        self.public_server: HttpServer | None = None
        # 設定好雲端資料夾、開始服務之後才有：
        self.root: DataRoot | None = None
        self.storage: Storage | None = None
        self.shares: Shares | None = None
        self.links: Links | None = None
        self.items: Items | None = None
        self.folder_quotas: FolderQuotas | None = None
        self.resumable: ResumableUploads | None = None
        self.thumbnails: Thumbnails | None = None
        self.archives: Archives | None = None
        self.deleted: DeletedItems | None = None
        self.explorer: ExplorerWatcher | None = None
        self.keeper: RecycleKeeper | None = None
        self.folder_backup: FolderBackup | None = None
        self.access: Access | None = None
        self.power: PowerBackend | None = None
        self.activity: Activity | None = None
        self.maintenance: Maintenance | None = None
        self.awake: AwakeManager | None = None
        self.setup_problem: str | None = None

    # ------------------------------------------------------------ 狀態

    @property
    def state(self) -> str:
        """running：三個入口都在。只有管理入口時：setup_required 是還沒設定雲端資料夾；
        problem 是設定了但開不起來（原因在 setup_problem，例如資料夾不見了、埠號被占用）。"""
        if self.storage is not None:
            return "running"
        return "problem" if self.setup_problem else "setup_required"

    def require_storage(self) -> Storage:
        if self.storage is None:
            raise SetupRequired(self.setup_problem or "還沒設定雲端資料夾")
        return self.storage

    def require_access(self) -> Access:
        if self.access is None:
            raise SetupRequired(self.setup_problem or "還沒設定雲端資料夾")
        return self.access

    def require_deleted(self) -> DeletedItems:
        if self.deleted is None:
            raise SetupRequired(self.setup_problem or "還沒設定雲端資料夾")
        return self.deleted

    def require_resumable(self) -> ResumableUploads:
        if self.resumable is None:
            raise SetupRequired(self.setup_problem or "還沒設定雲端資料夾")
        return self.resumable

    def require_thumbnails(self) -> Thumbnails:
        if self.thumbnails is None:
            raise SetupRequired(self.setup_problem or "還沒設定雲端資料夾")
        return self.thumbnails

    def require_archives(self) -> Archives:
        if self.archives is None:
            raise SetupRequired(self.setup_problem or "還沒設定雲端資料夾")
        return self.archives

    def require_folder_backup(self) -> FolderBackup:
        if self.folder_backup is None:
            raise SetupRequired(self.setup_problem or "還沒設定雲端資料夾")
        return self.folder_backup

    def require_folder_quotas(self) -> FolderQuotas:
        if self.folder_quotas is None:
            raise SetupRequired(self.setup_problem or "還沒設定雲端資料夾")
        return self.folder_quotas

    # ------------------------------------------------------------ 啟動與停止

    def start(
        self, *, admin_port: int = 0, private_port: int | None = None, public_port: int | None = None
    ) -> dict[str, int | None]:
        """先開管理入口；已經設定好雲端資料夾的話，接著開始存放與另外兩個入口。回傳三個入口的埠號。"""
        from arthur_drive_host.api_admin import create_admin_app

        self.started_at = self.clock()
        self._requested_ports = (private_port, public_port)
        self.admin_server = HttpServer(create_admin_app(self), PRIVATE_HOST, admin_port, name="admin", threads=8)
        try:
            self.admin_port = self.admin_server.start()
            if self.settings.data_root:
                self.save_backup()
                # 開不起來時只開管理入口，讓阿舍雲管理說明原因、讓你在設定裡改（換資料夾、換埠號）後重新啟動。
                try:
                    self.start_storage(private_port=private_port, public_port=public_port)
                except PortUnavailable as exc:
                    self.setup_problem = f"{exc}。到設定裡換一個埠號，再重新啟動服務"
                except FileNotFoundError as exc:
                    # 例如外接硬碟沒接上。
                    self.setup_problem = f"找不到雲端資料夾：{exc}"
                except OSError as exc:
                    self.setup_problem = f"開始服務失敗：{exc}"
                if self.setup_problem:
                    log.error("%s；只開管理入口", self.setup_problem)
            else:
                log.info("還沒設定雲端資料夾：只開管理入口，等阿舍雲管理（或 setup 指令）選好資料夾")
            self.write_runtime()
        except BaseException:
            self.stop()
            raise
        return self.ports()

    def ports(self) -> dict[str, int | None]:
        return {"admin": self.admin_port, "private": self.private_port, "public": self.public_port}

    def setup(self, folder: str, *, create: bool = True) -> None:
        """第一次設定：記下雲端資料夾，開始存放與另外兩個入口。
        資料夾記下之後，不論開始成功（running）或失敗（problem）狀態都變了：更新 runtime.json 並通知 state_listeners。"""
        failure: OSError | None = None
        with self._storage_lock:
            if self.storage is not None:
                raise Conflict("已經設定過雲端資料夾。要換資料夾請到設定裡改，改完重新啟動服務")
            configure_data_root(self.settings, folder, create=create)
            try:
                self.start_storage(private_port=self._requested_ports[0], public_port=self._requested_ports[1])
                self.setup_problem = None
            except OSError as exc:
                # 例如埠號被別的程式占用：資料夾已經記下，排除問題後重新啟動服務就會開始。
                self.setup_problem = f"資料夾已設定，但開始服務失敗：{exc}"
                failure = exc
        self.write_runtime()
        self._notify_state()
        if failure is not None:
            raise SetupRequired(self.setup_problem) from failure

    def save_backup(self) -> None:
        """存一份資料庫的備份（見 backup.py）。日期用這台電腦的本地日期。"""
        self.backups.save(self.clock().astimezone().date())

    def restore(self, name: str) -> dict[str, object]:
        """資料庫被清空（還沒有雲端資料夾）時，從備份還原，接著照還原出來的設定開始服務。

        所有登入憑證都會作廢（大家要重新登入）。回傳還原後還在使用中的分享與連結數，以及還能用的
        人員與程式（名稱），讓擁有者確認：備份之後才收回的分享與連結、才停用的人、才停用或換掉的
        程式金鑰，在這份備份裡還是原本的樣子（從 latest.db 還原時已經是最新的，挑較舊的每日備份才會倒退）。
        使用者 2026-12-18 決定只列出來提醒，不自動停用。"""
        failure: OSError | None = None
        with self._storage_lock:
            if self.storage is not None or self.settings.data_root:
                raise Conflict("資料庫裡已經有雲端資料夾的設定，不能從備份還原（只在資料庫被清空時提供還原）")
            self.backups.restore_into(name)
            try:
                self.start_storage(private_port=self._requested_ports[0], public_port=self._requested_ports[1])
                self.setup_problem = None
            except OSError as exc:
                self.setup_problem = f"已從備份還原，但開始服務失敗：{exc}"
                failure = exc
        log.warning("已從備份 %s 還原資料庫，所有登入都已作廢", name)
        self.write_runtime()
        self._notify_state()
        if failure is not None:
            raise SetupRequired(self.setup_problem) from failure
        connection = self.db.connection()
        count = lambda table: int(connection.execute(f"SELECT COUNT(*) FROM {table} WHERE disabled_at IS NULL").fetchone()[0])  # noqa: E731
        names = lambda sql: [row[0] for row in connection.execute(sql)]  # noqa: E731
        return {
            "active_shares": count("shares"),
            "active_links": count("links"),
            "active_people": names("SELECT email FROM people WHERE disabled_at IS NULL ORDER BY email COLLATE NOCASE"),
            "active_apps": names("SELECT name FROM apps WHERE disabled_at IS NULL ORDER BY name COLLATE NOCASE"),
        }

    def _notify_state(self) -> None:
        for listener in list(self.state_listeners):
            try:
                listener()
            except Exception:
                # 通知不到（例如輸出被關掉）不能讓設定本身變成失敗。
                log.exception("通知狀態改變時出錯")

    def open_storage(self) -> None:
        """依設定打開雲端資料夾與跟著它的各部分（存放、分享、連結、清醒管理），還不開入口、不開執行緒。"""
        with self._storage_lock:
            if self.storage is not None:
                return
            data_root = self.settings.data_root
            if not data_root:
                raise SetupRequired("還沒設定雲端資料夾")
            root = DataRoot(data_root)
            storage = Storage(root, self.db, self.settings, self.events, disk_free=self._disk_free, clock=self.clock)
            storage.prepare()
            shares = Shares(self.db, root, self.events, clock=self.clock)
            links = Links(self.db, root, self.events, clock=self.clock)
            folder_quotas = FolderQuotas(links, root, self.db, shares=shares)
            # 續傳的上傳要預留資料夾上限，所以在 folder_quotas 之後建。
            resumable = ResumableUploads(storage, clock=self.clock, folder_quotas=folder_quotas)
            resumable.load()
            activity = None  # 下面建好之後才有；備份每一輪開始時才用到
            folder_backup = FolderBackup(
                root.path, self.settings, self.events, home=self.home.path, database_backups=self.backups.folder,
                backups_lock=self.backups.lock, transfer=lambda: activity.backup(), progress=lambda: activity.progress(),
                clock=self.clock,
                disk_free=self._disk_free,
            )
            storage.listeners.extend([shares, links, folder_quotas, BackupMarker(folder_backup)])
            power = self._power_override
            if power is None:
                power = WindowsPower(manage_power=self._manage_power) if os.name == "nt" else ThreadPower()
            self.root, self.storage, self.shares, self.links = root, storage, shares, links
            self.items = Items(self.db, root, self.events, clock=self.clock)
            storage.listeners.append(self.items)  # 經過阿舍雲刪掉的檔案，舊網址不打開同一個位置上後來的檔案
            self.folder_quotas = folder_quotas
            self.resumable = resumable
            self.deleted = DeletedItems(storage)
            self.access = Access(self.settings, shares, links, self.people, items=self.items)
            self.power = power
            self.activity = activity = Activity(on_change=power.signal, clock=self.clock)
            self.folder_backup = folder_backup
            self.thumbnails = Thumbnails(
                os.path.join(self.home.path, "thumbs"),
                disk_free=lambda path: storage._disk_free(path),
                min_free=lambda: self.settings.min_free_disk_bytes,
            )
            self.archives = Archives(storage, limit_bytes=lambda: self.settings.archive_limit_bytes)
            self.maintenance = Maintenance(
                storage,
                extra=[self.sessions.purge_expired, resumable.purge_expired, self.thumbnails.prune, self.archives.purge],
            )
            self.awake = AwakeManager(
                self.settings, self.activity, power, clock=self.clock, on_window_start=self.maintenance.trigger
            )

    def start_storage(self, *, private_port: int | None = None, public_port: int | None = None) -> None:
        """打開雲端資料夾，開始維護工作與清醒管理，開私人與公開入口。"""
        from arthur_drive_host.api_program import create_program_app
        from arthur_drive_host.api_web import create_web_app

        with self._storage_lock:
            if self.private_server is not None:
                return
            self.open_storage()
            try:
                # 服務沒在跑的期間在檔案總管改名、搬移、存檔、刪掉的：分享與連結先跟上（用編號找），數量不多。
                self.shares.verify_all()
                self.links.verify_all()
                self.maintenance.trigger()
                self.awake.start()
                self.folder_backup.start()
                if self._watch_explorer:
                    self.keeper = RecycleKeeper(self.storage, bin_dirs=self._recycle_bin_dirs, clock=self.clock)
                    self.keeper.start()
                    self.explorer = ExplorerWatcher(
                        self.root, self.events, self.storage.own_writes, self.settings,
                        on_change=self._explorer_changed, on_changes=self._explorer_changes, on_deleted=self.keeper.submit, clock=self.clock,
                    )
                    try:
                        self.explorer.start()
                    except OSError as exc:
                        # 監看開不起來不影響存放本身：照實記下，檔案總管的改動這次不會進紀錄。
                        log.error("沒辦法監看雲端資料夾的改動：%s", exc)
                        self.events.record("explorer", "explorer_missed", None, reason="error", error=str(exc)[:300])
                        self.explorer = None
                # 傳 0 由系統挑埠號（測試用）；沒給就用設定裡的。
                self.private_server = HttpServer(
                    create_program_app(self),
                    PRIVATE_HOST,
                    self.settings.private_port if private_port is None else private_port,
                    name="private",
                )
                self.private_port = self.private_server.start()
                self.public_server = HttpServer(
                    PublicEntrance(create_web_app(self), create_program_app(self, public=True)),
                    PRIVATE_HOST,
                    self.settings.public_port if public_port is None else public_port,
                    name="public",
                    threads=rules.PUBLIC_THREADS,
                )
                self.public_port = self.public_server.start()
            except BaseException:
                self._abandon_storage()
                raise

    def _explorer_changed(self) -> None:
        """檔案總管改了雲端資料夾（或監看漏掉了一段）：資料夾上限重算、備份標「有改動」。"""
        if self.folder_quotas is not None:
            self.folder_quotas.invalidate()
        if self.folder_backup is not None:
            self.folder_backup.mark_dirty()

    def _explorer_changes(self, changes) -> None:
        """檔案總管的改名、搬移、刪除、存檔：分享、連結、網址代號跟著走（見 access.follow_explorer_change），
        再把分享與連結整個比對一次（改名後跟上新位置、存檔後更新編號、刪掉的停用）。"""
        if self.root is None or self.shares is None or self.links is None:
            return
        for change in changes:
            if change.action in ("modify", "add") and change.kind == "file":
                refresh_file_ids(self.db, self.root, change.segments)
            if change.action in ("rename", "move") and change.to is not None:
                follow_explorer_change(self.db, self.root, self.events, change.action, change.segments, change.to,
                                       clock=self.clock)
        self.shares.verify_all()
        self.links.verify_all()

    def _abandon_storage(self) -> None:
        """開到一半失敗（例如埠號被占用）：收掉已經開始的部分，回到只有管理入口的狀態。"""
        for name in ("public_server", "private_server"):
            server = getattr(self, name)
            if server is not None:
                server.stop()
                setattr(self, name, None)
        if self.explorer is not None:
            self.explorer.stop()
            self.explorer = None
        if self.keeper is not None:
            self.keeper.stop()
            self.keeper = None
        if self.folder_backup is not None:
            self.folder_backup.stop()
        if self.awake is not None:
            self.awake.stop()
        if self.maintenance is not None:
            self.maintenance.join(timeout=MAINTENANCE_STOP_WAIT)
        if self.power is not None:
            self.power.close()
        if self.resumable is not None:
            self.resumable.close()
        if self.thumbnails is not None:
            self.thumbnails.close()
        if self.archives is not None:
            self.archives.close()
        self.thumbnails = self.archives = None
        self.private_port = self.public_port = None
        self.root = self.storage = self.shares = self.links = self.access = self.items = None
        self.folder_quotas = self.deleted = self.resumable = self.folder_backup = None
        self.power = self.activity = self.maintenance = self.awake = None

    def stop(self) -> None:
        for name in ("public_server", "private_server", "admin_server"):
            server = getattr(self, name)
            if server is not None:
                server.stop()
                setattr(self, name, None)
        if self.explorer is not None:
            self.explorer.stop()
            self.explorer = None
        if self.keeper is not None:
            self.keeper.stop()
            self.keeper = None
        if self.folder_backup is not None:
            self.folder_backup.stop()
        if self.awake is not None:
            self.awake.stop()
        finished = self.maintenance.join(timeout=MAINTENANCE_STOP_WAIT) if self.maintenance is not None else True
        if self.power is not None:
            self.power.close()
        self.remove_runtime()
        if finished:
            self.save_backup()
            self.db.close()
        else:
            # 例如資料夾很大、用量還沒掃完：維護工作還在用資料庫，不能從它底下把連線關掉。
            # 它是背景執行緒，行程結束時連同連線一起收掉；SQLite 的日誌保證資料庫不會寫壞。
            log.warning("維護工作 %d 秒內沒有結束（可能還在計算用量），資料庫留給行程結束時關閉", MAINTENANCE_STOP_WAIT)
        log.info("服務已停止")

    # ------------------------------------------------------------ 執行中的資訊（給管理指令）

    def write_runtime(self) -> None:
        """寫下管理入口的埠號與權杖。只有這台電腦上的你讀得到（%LocalAppData% 的權限）。"""
        info = {
            "pid": os.getpid(),
            "state": self.state,
            "admin_port": self.admin_port,
            "private_port": self.private_port,
            "public_port": self.public_port,
            "token": self.admin_token,
            "started_at": to_iso(self.started_at),
        }
        temporary = self.home.runtime_path + ".tmp"
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(info, handle, ensure_ascii=False)
        os.replace(temporary, self.home.runtime_path)

    def remove_runtime(self) -> None:
        try:
            with open(self.home.runtime_path, encoding="utf-8") as handle:
                info = json.load(handle)
        except (OSError, ValueError):
            return
        if info.get("pid") == os.getpid() and info.get("token") == self.admin_token:
            try:
                os.remove(self.home.runtime_path)
            except OSError:
                pass
