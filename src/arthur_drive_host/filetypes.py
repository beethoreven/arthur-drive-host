"""檔案的類型名稱（檔案總管「類型」欄的那個字，例如「PDF 文件」「文字文件」）。

只看副檔名、不讀檔案：Windows 上用 SHGetFileInfo 加 SHGFI_USEFILEATTRIBUTES | SHGFI_TYPENAME，
跟檔案總管同一個來源（跟著這台電腦裝了哪些程式、用什麼語言）。照副檔名快取，同一個副檔名只問一次。
資料夾一律是「資料夾」，沒有副檔名的是「檔案」。網頁與阿舍雲管理顯示的都是服務算好的這個字。
"""

from __future__ import annotations

import os
import threading

FOLDER = "資料夾"
PLAIN_FILE = "檔案"
_MAX_CACHE = 4096

_cache: dict[str, str] = {}
_lock = threading.Lock()

if os.name == "nt":
    from arthur_drive_host.winapi import shell_type_name as _shell_type_name
else:  # 測試用；正式的服務只跑在 Windows 上

    def _shell_type_name(extension: str) -> str | None:
        return None


def extension_of(name: str) -> str:
    """副檔名（含句點、小寫）。開頭的句點不算（例如 .gitignore 沒有副檔名，跟檔案總管一樣算「檔案」）。"""
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem or not extension:
        return ""
    return "." + extension.lower()


def type_name(name: str, *, is_dir: bool = False) -> str:
    if is_dir:
        return FOLDER
    extension = extension_of(name)
    if not extension:
        return PLAIN_FILE
    with _lock:
        cached = _cache.get(extension)
    if cached is not None:
        return cached
    try:
        found = _shell_type_name(extension)
    except OSError:
        found = None
    # 沒有登記的副檔名，檔案總管顯示「XYZ 檔案」。
    result = found or f"{extension[1:].upper()} {PLAIN_FILE}"
    with _lock:
        if len(_cache) >= _MAX_CACHE:
            _cache.clear()
        _cache[extension] = result
    return result
