"""用項目的身分（磁碟區序號＋檔案編號）找它現在在哪裡。

在檔案總管改名或搬移（同一顆磁碟裡）時，檔案與資料夾的 NTFS 檔案編號都不變，所以分享、連結、
網址代號記下的身分，可以用 OpenFileById 找回現在的位置，不用靠監看有沒有看到那次改名。
實測（NTFS，一般權限）：
- 改名、搬到別的資料夾、只改大小寫：編號不變，用舊編號找得到新的路徑。
- 存檔（寫暫存檔再取代、ReplaceFile、原檔改名成備份再寫新檔）會換成新的編號，舊的找不到。
  所以檔案的編號要在每次看到時更新（見 access.py）。
- 刪掉後，記錄的位置馬上被新檔案用走，但序號每次加 1，完整的編號不會重複。
- 丟進資源回收筒編號不變，找到的位置在 $RECYCLE.BIN 裡（雲端資料夾外），算是不見了。
- NTFS 的變更日誌（USN）要系統管理員權限才能讀，服務用不了，所以只用這個方法。

不是 Windows、或檔案系統不支援時一律找不到（回 None），呼叫的人照舊把對不上的當成不見了。
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence

from arthur_drive_host.core.paths import INTERNAL_DIR_NAME, DataRoot, PathError

_FILE_READ_ATTRIBUTES = 0x80
_SHARE_ALL = 0x1 | 0x2 | 0x4  # 讀、寫、刪除：不擋別人正在用的檔案
_OPEN_EXISTING = 3
_BACKUP_SEMANTICS = 0x02000000  # 打開資料夾一定要帶
_FILE_ID_TYPE = 0  # 64 位元的檔案編號
_EXTENDED_FILE_ID_TYPE = 2  # 128 位元的（ReFS）


def parse_item_id(value: str) -> tuple[int, int] | None:
    """item_id（"<磁碟區序號>-<檔案編號>"，都是十六進位）拆回兩個數字。格式不對回 None。"""
    device, sep, inode = str(value or "").partition("-")
    if not sep:
        return None
    try:
        return int(device, 16), int(inode, 16)
    except ValueError:
        return None


def relative_segments(root_path: str, final_path: str) -> tuple[str, ...] | None:
    """GetFinalPathNameByHandle 給的完整路徑換成雲端資料夾裡的各段。在雲端資料夾外、或就是阿舍雲自己用的
    .arthur-drive（垃圾桶、暫存區）底下，都回 None。根目錄本身回 ()。"""
    path = final_path
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\"):
        path = path[4:]
    root = os.path.normcase(os.path.normpath(root_path))
    full = os.path.normpath(path)
    if os.path.normcase(full) == root:
        return ()
    prefix = root.rstrip("\\/") + os.sep
    if not os.path.normcase(full).startswith(prefix):
        return None
    segments = tuple(part for part in full[len(prefix) :].split(os.sep) if part)
    if not segments or segments[0].casefold() == INTERNAL_DIR_NAME:
        return None
    return segments


def locate(root: DataRoot, recorded_id: str) -> tuple[str, ...] | None:
    """用記下的身分找項目現在在雲端資料夾裡的位置。找不到、在別的磁碟、在雲端資料夾外、在 .arthur-drive 底下，
    或路徑不合阿舍雲的規則（例如經過連結），都回 None。回傳的位置還要由呼叫的人核對種類。"""
    parsed = parse_item_id(recorded_id)
    if parsed is None or sys.platform != "win32":
        return None
    device, inode = parsed
    try:
        if os.stat(root.path).st_dev != device:
            return None
        final = _final_path_by_id(root.path, inode)
    except OSError:
        return None
    if final is None:
        return None
    segments = relative_segments(root.path, final)
    if not segments:
        return None
    try:
        target = root.resolve(segments)
    except PathError:
        return None
    if not target.exists:
        return None
    return segments


def _final_path_by_id(hint_path: str, inode: int) -> str | None:
    """在 hint_path 所在的磁碟區上，用檔案編號打開項目（只要屬性的權限），回傳它現在的完整路徑。"""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class _FileIdDescriptor(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("type", wintypes.DWORD), ("id", ctypes.c_ubyte * 16)]

    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.OpenFileById.restype = wintypes.HANDLE
    kernel32.OpenFileById.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_FileIdDescriptor), wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    kernel32.GetFinalPathNameByHandleW.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    invalid = wintypes.HANDLE(-1).value

    if inode < 0 or inode >= 1 << 128:
        return None
    descriptor = _FileIdDescriptor()
    # FILE_ID_DESCRIPTOR 的大小照 Windows 的定義（union 裡最大的是 16 位元組的 FILE_ID_128）。
    descriptor.size = ctypes.sizeof(_FileIdDescriptor)
    descriptor.type = _FILE_ID_TYPE if inode < 1 << 64 else _EXTENDED_FILE_ID_TYPE
    ctypes.memmove(descriptor.id, inode.to_bytes(16, "little"), 16)

    hint = kernel32.CreateFileW(hint_path, _FILE_READ_ATTRIBUTES, _SHARE_ALL, None, _OPEN_EXISTING, _BACKUP_SEMANTICS, None)
    if hint == invalid:
        return None
    try:
        handle = kernel32.OpenFileById(
            hint, ctypes.byref(descriptor), _FILE_READ_ATTRIBUTES, _SHARE_ALL, None, _BACKUP_SEMANTICS
        )
        if handle == invalid:
            return None
        try:
            size = 1024
            while True:
                buffer = ctypes.create_unicode_buffer(size)
                length = kernel32.GetFinalPathNameByHandleW(handle, buffer, size, 0)  # 0：VOLUME_NAME_DOS
                if length == 0:
                    return None
                if length < size:
                    return buffer.value
                size = length + 1
        finally:
            kernel32.CloseHandle(handle)
    finally:
        kernel32.CloseHandle(hint)


def same_kind(root: DataRoot, segments: Sequence[str], kind: str) -> bool:
    """那個位置上是不是這個種類（資料夾或檔案）。"""
    try:
        target = root.resolve(segments)
    except PathError:
        return False
    return target.is_dir if kind == "dir" else target.is_file
