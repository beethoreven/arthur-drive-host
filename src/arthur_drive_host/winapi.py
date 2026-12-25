"""用 ctypes 呼叫的幾個 Windows API。只在 Windows 上匯入。

- 撐住不睡：SetThreadExecutionState。設定跟著呼叫的執行緒走，執行緒結束就失效，
  所以只能由清醒管理那一條常駐執行緒呼叫。
- 定時叫醒：可喚醒的計時器（SetWaitableTimer，fResume=TRUE），用絕對時間。
- 事件：設定改了、或有傳輸開始／結束時，叫醒清醒管理的執行緒重新判斷，不用輪詢。
- 具名 mutex：同一個設定資料夾只能有一個服務在跑。
- 共用讀取：開檔時允許別人同時改名或刪除，下載中的檔案不會擋住覆蓋與刪除。
- 「從網路來的」標記：跟瀏覽器下載的檔案一樣，打開時 Windows 與 Office 會先提醒。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import datetime as dt
import msvcrt
import os

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
INFINITE = 0xFFFFFFFF
WAIT_OBJECT_0 = 0x0
WAIT_TIMEOUT = 0x102
WAIT_FAILED = 0xFFFFFFFF
ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_NOT_SUPPORTED = 50
ERROR_ALREADY_EXISTS = 183

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

SYNCHRONIZE = 0x00100000

GENERIC_READ = 0x80000000
DELETE = 0x00010000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
FILE_SHARE_DELETE = 0x4
OPEN_EXISTING = 3
FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
INVALID_FILE_ATTRIBUTES = 0xFFFFFFFF

FILE_RENAME_INFO_EX = 22  # FILE_INFO_BY_HANDLE_CLASS 的 FileRenameInfoEx
FILE_RENAME_FLAG_REPLACE_IF_EXISTS = 0x1
FILE_RENAME_FLAG_POSIX_SEMANTICS = 0x2

kernel32.SetThreadExecutionState.argtypes = [wt.DWORD]
kernel32.SetThreadExecutionState.restype = wt.DWORD
kernel32.CreateWaitableTimerW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
kernel32.CreateWaitableTimerW.restype = wt.HANDLE
kernel32.SetWaitableTimer.argtypes = [
    wt.HANDLE,
    ctypes.POINTER(ctypes.c_longlong),
    wt.LONG,
    wt.LPVOID,
    wt.LPVOID,
    wt.BOOL,
]
kernel32.SetWaitableTimer.restype = wt.BOOL
kernel32.CancelWaitableTimer.argtypes = [wt.HANDLE]
kernel32.CancelWaitableTimer.restype = wt.BOOL
kernel32.CreateEventW.argtypes = [wt.LPVOID, wt.BOOL, wt.BOOL, wt.LPCWSTR]
kernel32.CreateEventW.restype = wt.HANDLE
kernel32.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
kernel32.CreateMutexW.restype = wt.HANDLE
kernel32.SetEvent.argtypes = [wt.HANDLE]
kernel32.SetEvent.restype = wt.BOOL
kernel32.WaitForMultipleObjects.argtypes = [wt.DWORD, ctypes.POINTER(wt.HANDLE), wt.BOOL, wt.DWORD]
kernel32.WaitForMultipleObjects.restype = wt.DWORD
kernel32.CloseHandle.argtypes = [wt.HANDLE]
kernel32.CloseHandle.restype = wt.BOOL
kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
kernel32.CreateFileW.restype = wt.HANDLE
kernel32.GetFileAttributesW.argtypes = [wt.LPCWSTR]
kernel32.GetFileAttributesW.restype = wt.DWORD
kernel32.SetFileAttributesW.argtypes = [wt.LPCWSTR, wt.DWORD]
kernel32.SetFileAttributesW.restype = wt.BOOL
kernel32.SetFileInformationByHandle.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD]
kernel32.SetFileInformationByHandle.restype = wt.BOOL

_FILETIME_EPOCH = dt.datetime(1601, 1, 1, tzinfo=dt.timezone.utc)


def _error() -> OSError:
    return ctypes.WinError(ctypes.get_last_error())


def to_filetime(value: dt.datetime) -> int:
    """UTC 時間 → FILETIME（從 1601 年起算的 100 奈秒單位）。"""
    delta = value.astimezone(dt.timezone.utc) - _FILETIME_EPOCH
    return delta.days * 864_000_000_000 + delta.seconds * 10_000_000 + delta.microseconds * 10


def set_thread_execution_state(hold: bool) -> None:
    flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED if hold else ES_CONTINUOUS
    if kernel32.SetThreadExecutionState(flags) == 0:
        raise OSError("SetThreadExecutionState 失敗")


def poke_idle_timer() -> None:
    """重設系統的閒置計時（從現在起重新算閒置多久後睡眠），不改變撐住與否的狀態。"""
    if kernel32.SetThreadExecutionState(ES_SYSTEM_REQUIRED) == 0:
        raise OSError("SetThreadExecutionState 失敗")


class _Handle:
    def __init__(self, handle: int) -> None:
        self.handle = handle

    def close(self) -> None:
        if self.handle:
            kernel32.CloseHandle(self.handle)
            self.handle = 0


class Event(_Handle):
    """自動重設的事件：一次 set 只叫醒一個等待者，叫醒後自己回到未觸發。"""

    @classmethod
    def create(cls) -> Event:
        """建立沒有名字的事件（只在這個行程裡用）。"""
        handle = kernel32.CreateEventW(None, False, False, None)
        if not handle:
            raise _error()
        return cls(handle)

    def set(self) -> None:
        if not kernel32.SetEvent(self.handle):
            raise _error()


class NamedMutex(_Handle):
    """確保同一個設定資料夾只有一個服務在跑。"""

    @classmethod
    def acquire(cls, name: str) -> NamedMutex | None:
        """建立具名的 mutex；已經有別的行程建立過（服務已經在跑）就回 None。"""
        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, False, name)
        if not handle:
            raise _error()
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        return cls(handle)


class WaitableTimer(_Handle):
    """自動重設的計時器；resume=True 時，到時間會把睡眠中的電腦叫醒。"""

    @classmethod
    def create(cls) -> WaitableTimer:
        handle = kernel32.CreateWaitableTimerW(None, False, None)
        if not handle:
            raise _error()
        return cls(handle)

    def set_at(self, when: dt.datetime, *, resume: bool) -> bool:
        """設定在絕對時間 when 觸發。回傳 False 代表這台電腦不支援用計時器喚醒。"""
        due = ctypes.c_longlong(to_filetime(when))
        ctypes.set_last_error(0)
        if not kernel32.SetWaitableTimer(self.handle, ctypes.byref(due), 0, None, None, resume):
            raise _error()
        return not (resume and ctypes.get_last_error() == ERROR_NOT_SUPPORTED)

    def cancel(self) -> None:
        if not kernel32.CancelWaitableTimer(self.handle):
            raise _error()


def wait_any(handles: list[int], timeout: float | None) -> int | None:
    """等其中一個 handle 觸發，回傳它的索引；逾時回 None。"""
    array = (wt.HANDLE * len(handles))(*handles)
    if timeout is None:
        milliseconds = INFINITE
    else:
        milliseconds = max(0, min(int(timeout * 1000), INFINITE - 1))
    result = kernel32.WaitForMultipleObjects(len(handles), array, False, milliseconds)
    if result == WAIT_TIMEOUT:
        return None
    if result == WAIT_FAILED:
        raise _error()
    index = result - WAIT_OBJECT_0
    if 0 <= index < len(handles):
        return index
    raise OSError(f"WaitForMultipleObjects 回傳了預期外的值：{result:#x}")


def open_shared_read(path: str):
    """以「允許別人同時讀、寫、改名、刪除」的方式開檔讀取。

    Python 內建的 open() 不允許別人在檔案開著時改名或刪除，下載中的檔案
    就會擋住覆蓋與刪除。這裡開的 handle 不會擋。
    """
    handle = kernel32.CreateFileW(
        path,
        GENERIC_READ,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        FILE_ATTRIBUTE_NORMAL | FILE_FLAG_SEQUENTIAL_SCAN,
        None,
    )
    if handle is None or handle == INVALID_HANDLE_VALUE:
        code = ctypes.get_last_error()
        if code in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
            raise FileNotFoundError(2, "找不到檔案", path)
        raise ctypes.WinError(code)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except Exception:
        kernel32.CloseHandle(handle)
        raise
    return os.fdopen(fd, "rb")


def replace_posix(source: str, destination: str) -> None:
    """把 source 改名成 destination，取代已經存在的檔案；destination 正被別人開著也可以。

    os.replace（MoveFileExW）遇到目標檔正被讀取時會回「存取被拒」，即使讀取的
    一方允許刪除也一樣。改用 POSIX 語意的改名（FileRenameInfoEx，Windows 10
    1809 起、NTFS）：目標的名稱立刻換成新檔，已經開著的 handle 繼續讀到舊的
    內容。Rust 標準函式庫的 fs::rename 在 Windows 上遇到同樣的錯誤也是這樣重試。
    """
    handle = kernel32.CreateFileW(
        source,
        DELETE | SYNCHRONIZE,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None,
        OPEN_EXISTING,
        FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    if handle is None or handle == INVALID_HANDLE_VALUE:
        raise _error()
    try:
        target = os.path.abspath(destination)

        class FileRenameInfo(ctypes.Structure):
            _fields_ = [
                ("Flags", wt.DWORD),  # 原本是 BOOLEAN ReplaceIfExists 與 DWORD Flags 的 union
                ("RootDirectory", wt.HANDLE),
                ("FileNameLength", wt.DWORD),  # 位元組數，不含結尾的 NUL
                ("FileName", wt.WCHAR * (len(target) + 1)),
            ]

        info = FileRenameInfo(
            FILE_RENAME_FLAG_REPLACE_IF_EXISTS | FILE_RENAME_FLAG_POSIX_SEMANTICS,
            None,
            len(target) * ctypes.sizeof(wt.WCHAR),
            target,
        )
        if not kernel32.SetFileInformationByHandle(
            handle, FILE_RENAME_INFO_EX, ctypes.byref(info), ctypes.sizeof(info)
        ):
            raise _error()
    finally:
        kernel32.CloseHandle(handle)


def set_hidden(path: str) -> None:
    attributes = kernel32.GetFileAttributesW(path)
    if attributes == INVALID_FILE_ATTRIBUTES:
        raise _error()
    if not attributes & FILE_ATTRIBUTE_HIDDEN:
        if not kernel32.SetFileAttributesW(path, attributes | FILE_ATTRIBUTE_HIDDEN):
            raise _error()


def mark_from_internet(path: str) -> None:
    """替檔案加上「從網路來的」標記（NTFS 的 Zone.Identifier 資料流，3 是網際網路，跟瀏覽器下載的一樣）。

    有這個標記，SmartScreen 會檢查執行檔、Office 會用「受保護的檢視」打開而且不執行巨集。標記跟著檔案，改名、
    在同一顆磁碟上搬移都還在。磁碟不支援資料流（例如 exFAT）時丟 OSError。"""
    with open(path + ":Zone.Identifier", "w", encoding="ascii", newline="\r\n") as stream:
        stream.write("[ZoneTransfer]\nZoneId=3\n")


# ---------------------------------------------------------------- 檔案的類型名稱

shell32 = ctypes.WinDLL("shell32", use_last_error=True)
ole32 = ctypes.WinDLL("ole32", use_last_error=True)

SHGFI_TYPENAME = 0x400
SHGFI_USEFILEATTRIBUTES = 0x10
COINIT_APARTMENTTHREADED = 0x2
COINIT_DISABLE_OLE1DDE = 0x4


class SHFILEINFOW(ctypes.Structure):
    _fields_ = [
        ("hIcon", wt.HANDLE),
        ("iIcon", ctypes.c_int),
        ("dwAttributes", wt.DWORD),
        ("szDisplayName", wt.WCHAR * 260),
        ("szTypeName", wt.WCHAR * 80),
    ]


shell32.SHGetFileInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.POINTER(SHFILEINFOW), wt.UINT, wt.UINT]
shell32.SHGetFileInfoW.restype = ctypes.c_size_t
ole32.CoInitializeEx.argtypes = [wt.LPVOID, wt.DWORD]
ole32.CoInitializeEx.restype = ctypes.c_long
ole32.CoUninitialize.argtypes = []
ole32.CoUninitialize.restype = None


def shell_type_name(extension: str) -> str | None:
    """副檔名（例如 ".pdf"）在檔案總管的「類型」名稱。SHGFI_USEFILEATTRIBUTES：不碰磁碟，只看名稱。"""
    # Shell 的函式要求呼叫的執行緒初始化過 COM；用完照次數還回去（這條執行緒原本已經初始化過也沒關係）。
    initialized = ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE) in (0, 1)
    try:
        info = SHFILEINFOW()
        found = shell32.SHGetFileInfoW(
            "x" + extension, FILE_ATTRIBUTE_NORMAL, ctypes.byref(info), ctypes.sizeof(info),
            SHGFI_TYPENAME | SHGFI_USEFILEATTRIBUTES,
        )
        return info.szTypeName.strip() or None if found else None
    finally:
        if initialized:
            ole32.CoUninitialize()


# ---------------------------------------------------------------- 監看資料夾的改動

FILE_LIST_DIRECTORY = 0x1
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_NOTIFY_CHANGE_FILE_NAME = 0x1
FILE_NOTIFY_CHANGE_DIR_NAME = 0x2
FILE_NOTIFY_CHANGE_SIZE = 0x8
FILE_NOTIFY_CHANGE_LAST_WRITE = 0x10
ERROR_NOTIFY_ENUM_DIR = 1022


class OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_size_t),
        ("InternalHigh", ctypes.c_size_t),
        ("Offset", wt.DWORD),
        ("OffsetHigh", wt.DWORD),
        ("hEvent", wt.HANDLE),
    ]


kernel32.ReadDirectoryChangesW.argtypes = [
    wt.HANDLE, wt.LPVOID, wt.DWORD, wt.BOOL, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.POINTER(OVERLAPPED), wt.LPVOID
]
kernel32.ReadDirectoryChangesW.restype = wt.BOOL
kernel32.GetOverlappedResult.argtypes = [wt.HANDLE, ctypes.POINTER(OVERLAPPED), ctypes.POINTER(wt.DWORD), wt.BOOL]
kernel32.GetOverlappedResult.restype = wt.BOOL
kernel32.CancelIoEx.argtypes = [wt.HANDLE, ctypes.POINTER(OVERLAPPED)]
kernel32.CancelIoEx.restype = wt.BOOL
kernel32.ResetEvent.argtypes = [wt.HANDLE]
kernel32.ResetEvent.restype = wt.BOOL

OVERFLOW = object()
"""DirectoryChanges.read 的回傳值：緩衝區不夠，這段期間的改動沒有收到。"""


class DirectoryChanges:
    """ReadDirectoryChangesW（含子資料夾）。用重疊 I/O：等的時候同時等停止的事件，不必靠逾時輪詢。

    回報的是相對於監看的資料夾的路徑（反斜線分隔）與動作代碼：1 新增、2 刪除、3 修改、4 改名前、5 改名後。
    """

    FILTER = (
        FILE_NOTIFY_CHANGE_FILE_NAME | FILE_NOTIFY_CHANGE_DIR_NAME | FILE_NOTIFY_CHANGE_SIZE | FILE_NOTIFY_CHANGE_LAST_WRITE
    )

    def __init__(self, path: str, *, buffer_size: int = 256 * 1024) -> None:
        self.handle = kernel32.CreateFileW(
            path,
            FILE_LIST_DIRECTORY,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OVERLAPPED,
            None,
        )
        if self.handle is None or self.handle == INVALID_HANDLE_VALUE:
            raise _error()
        self._event = kernel32.CreateEventW(None, True, False, None)
        if not self._event:
            error = _error()
            kernel32.CloseHandle(self.handle)
            raise error
        self._buffer = ctypes.create_string_buffer(buffer_size)
        self._overlapped = OVERLAPPED()
        self._overlapped.hEvent = self._event
        self._pending = False

    def _start(self) -> None:
        kernel32.ResetEvent(self._event)
        if not kernel32.ReadDirectoryChangesW(
            self.handle, self._buffer, len(self._buffer), True, self.FILTER, None, ctypes.byref(self._overlapped), None
        ):
            raise _error()
        self._pending = True

    def read(self, stop_handle: int, timeout: float | None):
        """等改動。回傳 [(動作, 相對路徑)]、OVERFLOW，停止的事件觸發時回 None；逾時回 []。"""
        if not self._pending:
            self._start()
        which = wait_any([self._event, stop_handle], timeout)
        if which is None:
            return []
        if which == 1:
            return None
        transferred = wt.DWORD(0)
        ok = kernel32.GetOverlappedResult(self.handle, ctypes.byref(self._overlapped), ctypes.byref(transferred), False)
        self._pending = False
        if not ok:
            code = ctypes.get_last_error()
            if code == ERROR_NOTIFY_ENUM_DIR:
                return OVERFLOW
            raise ctypes.WinError(code)
        if transferred.value == 0:
            return OVERFLOW
        return _parse_notifications(self._buffer.raw[: transferred.value])

    def close(self) -> None:
        if not self.handle:
            return
        if self._pending:
            kernel32.CancelIoEx(self.handle, ctypes.byref(self._overlapped))
            transferred = wt.DWORD(0)
            # 等取消真的完成，才能放掉緩衝區與 OVERLAPPED（核心還可能寫進去）。
            kernel32.GetOverlappedResult(self.handle, ctypes.byref(self._overlapped), ctypes.byref(transferred), True)
            self._pending = False
        kernel32.CloseHandle(self.handle)
        kernel32.CloseHandle(self._event)
        self.handle = 0


def _parse_notifications(data: bytes) -> list[tuple[int, str]]:
    """FILE_NOTIFY_INFORMATION 串列：NextEntryOffset、Action、FileNameLength（位元組）、FileName（UTF-16）。"""
    found: list[tuple[int, str]] = []
    offset = 0
    while offset + 12 <= len(data):
        next_offset, action, length = (int.from_bytes(data[offset + i : offset + i + 4], "little") for i in (0, 4, 8))
        name = data[offset + 12 : offset + 12 + length].decode("utf-16-le", errors="replace")
        found.append((action, name))
        if next_offset == 0:
            break
        offset += next_offset
    return found


# ---------------------------------------------------------------- 目前使用者的 SID（找資源回收筒用）

advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
TOKEN_QUERY = 0x8
TOKEN_USER_CLASS = 1

kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wt.HANDLE
kernel32.LocalFree.argtypes = [wt.HLOCAL]
kernel32.LocalFree.restype = wt.HLOCAL
advapi32.OpenProcessToken.argtypes = [wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE)]
advapi32.OpenProcessToken.restype = wt.BOOL
advapi32.GetTokenInformation.argtypes = [wt.HANDLE, ctypes.c_int, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD)]
advapi32.GetTokenInformation.restype = wt.BOOL
advapi32.ConvertSidToStringSidW.argtypes = [wt.LPVOID, ctypes.POINTER(wt.LPWSTR)]
advapi32.ConvertSidToStringSidW.restype = wt.BOOL


def current_user_sid() -> str:
    token = wt.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise _error()
    try:
        needed = wt.DWORD(0)
        advapi32.GetTokenInformation(token, TOKEN_USER_CLASS, None, 0, ctypes.byref(needed))
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, TOKEN_USER_CLASS, buffer, needed, ctypes.byref(needed)):
            raise _error()
        sid_pointer = ctypes.c_void_p.from_buffer(buffer).value  # TOKEN_USER 的第一個欄位是 SID_AND_ATTRIBUTES.Sid
        text = wt.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid_pointer, ctypes.byref(text)):
            raise _error()
        try:
            return str(text.value)
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.CloseHandle(token)
