"""雲端資料夾的備份：每隔一段時間，把改過的檔案複製到另一個位置（例如另一顆硬碟）。

規則（擁有者決定的）：
- 預設關閉；打開時一定要設定備份位置。
- 只複製改過的檔案：備份裡沒有、或大小、修改時間跟雲端資料夾的不一樣（容許 2 秒誤差）。
- 雲端資料夾裡刪掉的檔案，備份裡留著，不跟著刪（誤刪、被分享的人亂刪時救得回來）。
- 檔案改過時直接覆蓋備份裡的那一份，不留舊版本。
- 資料庫的備份（設定資料夾的 backups\\）也一起複製過去，救回檔案時分享與連結的設定也在。

什麼時候備份：監看（檔案總管的改動）與存放（經過阿舍雲的上傳、搬移、救回）一有改動就記一個
「有改動」的標記；每隔設定的週期看一次標記，有改動才整個比對、複製一次。服務剛啟動時不知道
停著的期間改了什麼，一律當成有改動。沒有改動的那一輪不碰磁碟。

備份位置裡的結構：
    <備份位置>\\雲端資料夾\\...   雲端資料夾的內容（服務自己用的 .arthur-drive 不備份）
    <備份位置>\\資料庫備份\\...   資料庫的備份檔
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import secrets
import shutil
import stat
import threading
from collections.abc import Callable

from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import INTERNAL_DIR_NAME, extended, is_link
from arthur_drive_host.timeutil import from_iso, to_iso, utcnow

log = logging.getLogger(__name__)

ACTOR = "backup"
CHUNK = 1024 * 1024
SPACE_MARGIN = 64 * 1024 * 1024
"""複製一個檔案之前，備份位置除了檔案本身至少還要剩這麼多。"""
LONGEST_WAIT = 300.0
"""等下一輪時最多一次睡多久（秒）。電腦睡眠時等待的計時不一定往前走，醒來後最多晚這麼久就會發現時間到了。"""
STOP_WAIT = 10.0

ENABLED = "backup_enabled"
FOLDER = "backup_folder"
INTERVAL = "backup_interval_hours"
LAST = "backup_last"
"""上一輪備份的結果（JSON），阿舍雲管理的備份頁顯示它。"""
CHECKED_AT = "backup_checked_at"
"""上一次看有沒有改動的時間（不論有沒有真的備份）。下一次＝這個時間加上週期。"""

if os.name == "nt":
    from arthur_drive_host.winapi import open_shared_read as _open_shared
else:  # 測試用；正式的服務只跑在 Windows 上

    def _open_shared(path: str):
        return open(path, "rb")


class Stopped(Exception):
    """服務要停止、或備份被關掉：這一輪做到一半就停。"""


class RoundFailed(Exception):
    """整輪做不下去（備份位置不見了、空間不夠）。"""


class FolderBackup:
    def __init__(
        self,
        data_root: str,
        settings,
        events,
        *,
        home: str,
        database_backups: str,
        backups_lock: threading.Lock | None = None,
        transfer: Callable[[], object] | None = None,
        progress: Callable[[], None] | None = None,
        clock: Callable[[], dt.datetime] = utcnow,
        disk_free: Callable[[str], int] | None = None,
    ) -> None:
        self.data_root = data_root
        self.settings = settings
        self.events = events
        self.home = home
        self.database_backups = database_backups
        self._backups_lock = backups_lock or threading.Lock()
        self._transfer = transfer
        self._on_progress = progress or (lambda: None)
        """每檢查一個檔案呼叫一次：讓保持清醒知道備份還在動（見 rules.BACKUP_STALL）。"""
        self._clock = clock
        self._disk_free = disk_free or (lambda path: shutil.disk_usage(path).free)
        self._lock = threading.Lock()
        self._round_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._cancel = threading.Event()
        """這一輪要停：備份被關掉或換了位置（在記憶體裡判斷，複製每個檔案時不必讀資料庫）。"""
        self._thread: threading.Thread | None = None
        self._dirty = True  # 剛啟動：不知道停著的期間改了什麼
        self._run_now = False
        self._progress: dict[str, int] | None = None
        self._sweep = True  # 剛啟動或上一輪沒做完：這一輪順便清掉複製到一半留下的暫存檔
        self._tolerance = rules.BACKUP_MTIME_TOLERANCE_NS  # 每一輪開始時照備份位置的檔案系統重新判斷

    # ------------------------------------------------------------ 設定

    @property
    def enabled(self) -> bool:
        return bool(self.settings.get(ENABLED, False)) and bool(self.folder)

    @property
    def folder(self) -> str | None:
        return self.settings.get(FOLDER)

    @property
    def interval(self) -> dt.timedelta:
        return dt.timedelta(hours=int(self.settings.get(INTERVAL, rules.BACKUP_INTERVAL_HOURS[2])))

    def configure(self, *, enabled: object = None, folder: object = None, interval_hours: object = None) -> None:
        """改設定。打開時一定要有備份位置；位置不存在就建立（上一層要在）。換了位置或剛打開，馬上備份一輪。"""
        new_enabled = bool(self.settings.get(ENABLED, False)) if enabled is None else enabled
        if not isinstance(new_enabled, bool):
            raise ValueError(f"備份的開關要是 true 或 false：{enabled!r}")
        new_folder = self.folder
        if folder is not None:
            new_folder = None if folder == "" else rules.check_backup_folder(
                folder, data_root=self.data_root, home=self.home
            )
        if interval_hours is not None:
            interval_hours = rules.validate_backup_interval(interval_hours)
        if new_enabled and not new_folder:
            raise ValueError("打開備份要先設定備份位置")
        if new_enabled and new_folder:
            prepare_folder(new_folder)
        changed_target = new_folder != self.folder or (new_enabled and not self.settings.get(ENABLED, False))
        cancel = not new_enabled or new_folder != self.folder
        # 三個設定在同一個交易裡寫：中途失敗（磁碟滿、資料庫被鎖）不會只存到一部分。
        with self.settings.db.transaction():
            self.settings.set(FOLDER, new_folder)
            self.settings.set(ENABLED, new_enabled)
            if interval_hours is not None:
                self.settings.set(INTERVAL, interval_hours)
        if cancel:
            # 先寫設定再喊停：一輪開始時是先清掉停止的旗子才讀位置，
            # 所以不管兩邊怎麼交錯，讀到舊位置的那一輪一定會看到這次的停止。
            self._cancel.set()
        if changed_target and new_enabled:
            self.request_run()
        else:
            self._wake.set()

    # ------------------------------------------------------------ 標記與觸發

    def mark_dirty(self) -> None:
        """雲端資料夾有改動。只記下來，等下一輪時間到才備份。"""
        self._dirty = True

    def request_run(self) -> None:
        """馬上備份一輪（不管有沒有改動，整個比對一次）。"""
        with self._lock:
            self._run_now = True
            self._dirty = True
        self._wake.set()

    # ------------------------------------------------------------ 背景執行緒

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="folder-backup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(STOP_WAIT)
            if self._thread.is_alive():
                log.warning("備份 %d 秒內沒有停下來（可能正在複製一個大檔案）", STOP_WAIT)
            self._thread = None

    def next_due(self) -> dt.datetime | None:
        """下一次看有沒有改動的時間；沒打開時是 None。"""
        if not self.enabled:
            return None
        last = from_iso(self.settings.get(CHECKED_AT))
        return self._clock() if last is None else last + self.interval

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                due = self.next_due()
                now = self._clock()
                with self._lock:
                    run_now = self._run_now
                if due is not None and (run_now or now >= due):
                    with self._lock:
                        self._run_now = False
                        dirty = self._dirty
                    if dirty or run_now:
                        self.run_round()
                    else:
                        # 這段期間沒有改動：不碰磁碟，只把下一次往後排。
                        self.settings.set(CHECKED_AT, to_iso(now))
                    continue
                wait = LONGEST_WAIT if due is None else min(LONGEST_WAIT, max(1.0, (due - now).total_seconds()))
            except Exception:
                log.exception("備份的排程出錯")
                wait = LONGEST_WAIT
            self._wake.wait(wait)
            self._wake.clear()

    # ------------------------------------------------------------ 一輪

    def run_round(self) -> dict[str, object]:
        """比對整個雲端資料夾，複製改過的檔案。回傳這一輪的結果（也存進設定）。"""
        with self._round_lock:
            self._cancel.clear()  # 一定要在讀位置之前（見 configure）
            folder = self.folder
            started = self._clock()
            # 一開始就記下檢查時間：備份位置不見、空間不夠這類失敗，才不會每次醒來都重試。
            # 被停下來（服務停止、備份被關掉）的那一輪例外，下面會改回原本的時間，見 Stopped。
            previous_check = self.settings.get(CHECKED_AT)
            self.settings.set(CHECKED_AT, to_iso(started))
            result: dict[str, object] = {
                "started_at": to_iso(started), "folder": folder, "checked": 0, "copied": 0, "bytes": 0,
                "failed": [], "failed_count": 0, "error": None,
            }
            # 先放進度再清「排隊中」：狀態一直看得到「在跑」，不會在中間閃一下「沒在跑」。
            self._progress = {"checked": 0, "copied": 0, "bytes": 0}
            with self._lock:
                self._dirty = False  # 先清掉：比對期間的新改動會再標一次
                self._run_now = False
            context = self._transfer() if self._transfer is not None else None
            try:
                if context is not None:
                    context.__enter__()
                try:
                    if not folder:
                        raise RoundFailed("還沒設定備份位置")
                    if not os.path.isdir(extended(folder)):
                        raise RoundFailed(f"找不到備份位置：{folder}（外接硬碟沒接上？）")
                    self._tolerance = _mtime_tolerance(folder)
                    self._copy_tree(self.data_root, os.path.join(folder, rules.BACKUP_FILES_DIR), result, top=True)
                    if os.path.isdir(self.database_backups):
                        # 只在複製每一個檔案時拿資料庫備份的鎖（不是整個資料夾複製完），
                        # 外接硬碟慢時，每天的資料庫備份才不會被卡住。
                        self._copy_tree(
                            self.database_backups, os.path.join(folder, rules.BACKUP_DATABASE_DIR), result,
                            top=False, lock=self._backups_lock,
                        )
                except Stopped:
                    result["error"] = "備份被停下來（服務停止或備份被關掉），下一輪接著做"
                    # 沒做完不算檢查過：改回原本的時間，服務下次啟動（或重新打開備份）時馬上接著做，
                    # 不用多等一整個週期。
                    if previous_check is None:
                        self.settings.delete(CHECKED_AT)
                    else:
                        self.settings.set(CHECKED_AT, previous_check)
                except RoundFailed as exc:
                    result["error"] = str(exc)
                except OSError as exc:
                    result["error"] = f"備份失敗：{exc}"
                except Exception as exc:  # 沒想到的錯：照樣記下來、下一輪再試，不要讓改動的標記就此不見
                    log.exception("備份出錯")
                    result["error"] = f"備份出錯：{exc}"
            finally:
                if context is not None:
                    context.__exit__(None, None, None)
                self._progress = None
            result["finished_at"] = to_iso(self._clock())
            self._sweep = bool(result["error"])
            if result["error"] or result["failed_count"]:
                self.mark_dirty()  # 沒做完的下一輪再試
            self._save_last(result)
            if result["copied"] or result["failed_count"] or result["error"]:
                self.events.record(
                    ACTOR, "folder_backup", None, folder=folder, copied=result["copied"], bytes=result["bytes"],
                    failed=result["failed_count"], error=result["error"],
                )
            if result["error"]:
                log.warning("備份沒有完成：%s", result["error"])
            else:
                log.info("備份完成：檢查 %d 個檔案，複製 %d 個（%s），失敗 %d 個", result["checked"], result["copied"],
                         rules.format_bytes(int(result["bytes"])), result["failed_count"])
            return result

    def _check_running(self) -> None:
        if self._stop.is_set() or self._cancel.is_set():
            raise Stopped()

    def _copy_tree(
        self, source: str, target: str, result: dict[str, object], *, top: bool, lock: threading.Lock | None = None
    ) -> None:
        self._check_running()
        _ensure_dir(target, result)
        if self._sweep:
            _sweep_temporaries(target)
        try:
            entries = list(os.scandir(extended(source)))
        except OSError as exc:
            if top and not os.path.isdir(extended(source)):
                raise RoundFailed(f"找不到雲端資料夾：{source}") from exc
            self._fail(result, source, exc)
            return
        for entry in entries:
            self._check_running()
            self._on_progress()
            if top and entry.name.casefold() == INTERNAL_DIR_NAME:
                continue
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                self._fail(result, os.path.join(source, entry.name), exc)
                continue
            if is_link(st):
                continue  # 跟存放一樣不跟隨連結
            source_path = os.path.join(source, entry.name)
            target_path = os.path.join(target, entry.name)
            if stat.S_ISDIR(st.st_mode):
                self._copy_tree(source_path, target_path, result, top=False, lock=lock)
            elif stat.S_ISREG(st.st_mode):
                if lock is None:
                    self._copy_file(source_path, target_path, st, result)
                else:
                    with lock:
                        if os.path.exists(extended(source_path)):  # 等鎖的期間被清掉的舊備份就略過
                            self._copy_file(source_path, target_path, st, result)

    def _copy_file(self, source: str, target: str, st: os.stat_result, result: dict[str, object]) -> None:
        result["checked"] = int(result["checked"]) + 1
        self._progress["checked"] = int(result["checked"])
        try:
            current = os.stat(extended(target), follow_symlinks=False)
        except FileNotFoundError:
            current = None
        except OSError as exc:
            self._fail(result, source, exc)
            return
        if current is not None and stat.S_ISDIR(current.st_mode):
            # 雲端資料夾裡原本是資料夾、現在換成同名的檔案：舊的資料夾改名留著（備份不刪東西）。
            _set_aside(target)
        elif current is not None and rules.backup_unchanged(
            st.st_size, st.st_mtime_ns, current.st_size, current.st_mtime_ns, self._tolerance
        ):
            return
        # 用長路徑（\\?\ 開頭）查：很深的檔案，所在資料夾的路徑可能超過 260 個字。
        free = self._disk_free(extended(os.path.dirname(target)))
        if free < st.st_size + SPACE_MARGIN:
            raise RoundFailed(
                f"備份位置的空間不夠：{os.path.dirname(target)} 剩 "
                f"{rules.format_bytes(free)}，要複製的檔案 {rules.format_bytes(st.st_size)}"
            )
        temporary = os.path.join(os.path.dirname(target), f"{TEMPORARY_PREFIX}{secrets.token_hex(6)}.tmp")
        try:
            with _open_shared(extended(source)) as reader, open(extended(temporary), "wb") as writer:
                while True:
                    self._check_running()
                    block = reader.read(CHUNK)
                    if not block:
                        break
                    writer.write(block)
                    self._on_progress()  # 一個大檔案可能複製很久：每一塊都算有進度
            os.utime(extended(temporary), ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(extended(temporary), extended(target))
        except Stopped:
            _remove_quietly(temporary)
            raise
        except OSError as exc:
            _remove_quietly(temporary)
            self._fail(result, source, exc)
            return
        result["copied"] = int(result["copied"]) + 1
        result["bytes"] = int(result["bytes"]) + st.st_size
        self._progress.update(copied=int(result["copied"]), bytes=int(result["bytes"]))
        try:
            after = os.stat(extended(source), follow_symlinks=False)
        except OSError:
            return  # 複製完就被刪掉或搬走了：下一輪照監看的改動處理
        if (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            # 複製的時候檔案又被改了：下一輪再複製一次。只標「有改動」不夠：新的修改時間可能跟複製開始時
            # 只差不到容許誤差、大小也一樣，下一輪會當成沒變。備份那一份的修改時間往前調，下一輪一定會再複製。
            try:
                os.utime(extended(target), ns=(st.st_atime_ns, st.st_mtime_ns - rules.BACKUP_RECOPY_SHIFT_NS))
            except OSError as exc:
                log.info("備份裡 %s 的修改時間調不了：%s", target, exc)
            self.mark_dirty()

    def _fail(self, result: dict[str, object], path: str, exc: OSError) -> None:
        result["failed_count"] = int(result["failed_count"]) + 1
        failed = result["failed"]
        assert isinstance(failed, list)
        if len(failed) < rules.BACKUP_FAILED_KEEP:
            failed.append({"path": self._display(path), "error": _describe(exc)})

    def _display(self, path: str) -> str:
        """失敗清單裡的位置：雲端資料夾裡的用相對路徑（/ 分隔），其他的照原樣。"""
        for base, prefix in ((self.data_root, ""), (self.database_backups, rules.BACKUP_DATABASE_DIR + "/")):
            try:
                relative = os.path.relpath(path, base)
            except ValueError:
                continue
            if not relative.startswith(".."):
                return prefix + ("" if relative == "." else relative.replace(os.sep, "/"))
        return path

    def _save_last(self, result: dict[str, object]) -> None:
        self.settings.set(LAST, result)

    # ------------------------------------------------------------ 狀態

    def status(self) -> dict[str, object]:
        folder = self.folder
        progress = self._progress
        return {
            "enabled": self.enabled,
            "folder": folder,
            "interval_hours": int(self.settings.get(INTERVAL, rules.BACKUP_INTERVAL_HOURS[2])),
            "interval_limits": list(rules.BACKUP_INTERVAL_HOURS),
            "files_dir": rules.BACKUP_FILES_DIR,
            "database_dir": rules.BACKUP_DATABASE_DIR,
            "same_drive": bool(folder) and rules.same_drive(folder, self.data_root),
            # 剛按「馬上備份」或剛改設定、還沒開始跑的也算在跑，畫面不會先顯示「沒在跑」。
            "running": progress is not None or (self._run_now and self.enabled),
            "progress": dict(progress) if progress is not None else None,
            "dirty": self._dirty,
            "next_at": to_iso(self.next_due()),
            "last": self.settings.get(LAST),
        }


# ---------------------------------------------------------------- 工具


def prepare_folder(folder: str) -> None:
    """備份位置不存在就建立（上一層要在：外接硬碟沒接上時不要在別處亂建）。"""
    if os.path.isdir(extended(folder)):
        return
    parent = os.path.dirname(folder.rstrip("\\/"))
    if not parent or not os.path.isdir(extended(parent)):
        raise ValueError(f"備份位置的上一層不存在：{parent or folder}（外接硬碟沒接上？）")
    try:
        os.mkdir(extended(folder))
    except OSError as exc:
        raise ValueError(f"沒辦法建立備份位置：{exc}") from exc


def _ensure_dir(target: str, result: dict[str, object]) -> None:
    try:
        os.makedirs(extended(target), exist_ok=True)
    except FileExistsError:
        # 雲端資料夾裡原本是檔案、現在換成同名的資料夾：舊的檔案改名留著。
        _set_aside(target)
        os.makedirs(extended(target), exist_ok=True)


def _set_aside(path: str) -> None:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    base, extension = os.path.splitext(path)
    candidate, n = f"{base} (備份時被取代 {stamp}){extension}", 1
    while os.path.lexists(extended(candidate)):
        n += 1
        candidate = f"{base} (備份時被取代 {stamp} {n}){extension}"
    os.replace(extended(path), extended(candidate))
    log.info("備份裡同一個位置的東西換了種類，舊的改名留著：%s", candidate)


TEMPORARY_PREFIX = ".arthur-backup-"
PROBE_MTIME_NS = 1_700_000_000_123_456_700
"""試寫修改時間用的值：秒以下有零頭（100 奈秒的倍數），只記到 2 秒或 10 毫秒的檔案系統存不回一樣的值。"""


def _mtime_tolerance(folder: str) -> int:
    """備份位置記不記得住精確的修改時間：試寫一個暫存檔、設修改時間再讀回來。記得住（NTFS）就幾乎不容許誤差，
    同樣大小、2 秒內再存一次的檔案也會再複製；記不住（FAT／exFAT）或試不了就照 2 秒的容許誤差。"""
    probe = os.path.join(folder, f"{TEMPORARY_PREFIX}{secrets.token_hex(6)}.tmp")
    try:
        open(extended(probe), "xb").close()
        try:
            os.utime(extended(probe), ns=(PROBE_MTIME_NS, PROBE_MTIME_NS))
            precise = os.stat(extended(probe)).st_mtime_ns == PROBE_MTIME_NS
        finally:
            _remove_quietly(probe)
    except OSError:
        return rules.BACKUP_MTIME_TOLERANCE_NS
    return rules.BACKUP_MTIME_PRECISE_TOLERANCE_NS if precise else rules.BACKUP_MTIME_TOLERANCE_NS


def _sweep_temporaries(target: str) -> None:
    """清掉上次複製到一半（當機、拔掉硬碟）留下的暫存檔。只在剛啟動或上一輪沒做完時掃。"""
    try:
        with os.scandir(extended(target)) as entries:
            leftovers = [e.path for e in entries if e.name.startswith(TEMPORARY_PREFIX) and e.name.endswith(".tmp")]
    except OSError:
        return
    for path in leftovers:
        _remove_quietly(path)


def _remove_quietly(path: str) -> None:
    try:
        os.remove(extended(path))
    except OSError:
        pass


def _describe(exc: OSError) -> str:
    if isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33):
        return "檔案正被其他程式使用，或沒有權限讀取（下一輪再試）"
    return exc.strerror or str(exc)
