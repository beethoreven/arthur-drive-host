"""路徑安全層：所有入口收到的路徑都經過這裡，才碰得到磁碟。

做法：先照 Windows 的命名規則逐段檢查，再從雲端資料夾的根目錄一段一段
往下走，確認每一段都不是連結（symlink、junction 等 reparse point），也不
是服務自己用的 .arthur-drive 資料夾。

不使用框架的 safe_join：Werkzeug 的 safe_join 在 Windows 上連續被找到繞
過的方法（UNC 路徑、裝置名稱、帶副檔名的裝置名稱、多段路徑），檔案服務
FileBrowser 也在 2026 年出過「先檢查、後正規化」與連續斜線繞過規則的弱
點。這裡的規則比 Windows 本身更嚴：寧可拒絕少數合法但怪異的名稱，也不讓
同一個位置有兩種寫法。
"""

from __future__ import annotations

import dataclasses
import os
import stat
from collections.abc import Sequence

INTERNAL_DIR_NAME = ".arthur-drive"
MAX_SEGMENT_LENGTH = 255
# 這台電腦沒有開啟 Windows 的長路徑支援，檔案總管也只認得 260 個字元以內的
# 路徑，所以對外的路徑一律限制在這個長度內（260 含結尾的 NUL）。
MAX_FULL_PATH = 259

_INVALID_CHARS = frozenset('<>:"/\\|?*') | frozenset(chr(code) for code in range(32))
# Windows 10 把這些名稱（不分大小寫，也不管後面接什麼副檔名）當成裝置。
_DEVICE_NAMES = frozenset(
    ["CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"]
    + [f"COM{suffix}" for suffix in "0123456789¹²³"]
    + [f"LPT{suffix}" for suffix in "0123456789¹²³"]
)


class PathError(ValueError):
    """路徑不合規則。code 對應到 API 的錯誤代碼：bad_path、forbidden、conflict。"""

    def __init__(self, message: str, *, code: str = "bad_path") -> None:
        super().__init__(message)
        self.code = code


def check_segment(segment: str) -> None:
    """檢查路徑中的一段（一個檔案或資料夾名稱）。"""
    if segment == "":
        raise PathError("路徑裡不能有空的段落（例如連續的斜線）")
    if segment in (".", ".."):
        raise PathError("路徑裡不能有 . 或 ..")
    if len(segment) > MAX_SEGMENT_LENGTH:
        raise PathError(f"名稱太長，最多 {MAX_SEGMENT_LENGTH} 個字元")
    bad = sorted({char for char in segment if char in _INVALID_CHARS})
    if bad:
        shown = " ".join(char if ord(char) >= 32 else f"\\x{ord(char):02x}" for char in bad)
        raise PathError(f"名稱裡有 Windows 不允許的字元：{shown}")
    if segment[-1] in ". ":
        # Windows 會默默去掉結尾的句點與空白，「a.txt.」跟「a.txt」會變成同一個檔案。
        raise PathError("名稱不能以句點或空白結尾")
    stem = segment.split(".", 1)[0].rstrip(" ").upper()
    if stem in _DEVICE_NAMES or segment.upper() in _DEVICE_NAMES:
        raise PathError(f"「{segment}」是 Windows 保留給裝置的名稱")


def split_path(raw: str | None) -> tuple[str, ...]:
    """把對外收到、以 / 分隔的相對路徑拆成段落並逐段檢查。空字串代表根目錄。"""
    if raw is None:
        return ()
    if "\\" in raw:
        raise PathError("路徑請用 / 分隔，不能有反斜線")
    trimmed = raw.strip("/")
    if trimmed == "":
        return ()
    segments = tuple(trimmed.split("/"))
    for segment in segments:
        check_segment(segment)
    return segments


def join_path(segments: Sequence[str]) -> str:
    return "/".join(segments)


def path_key(segments: Sequence[str]) -> str:
    """比對用的鍵。NTFS 不分大小寫，所以大小寫不同的寫法得到同一個鍵。"""
    return "/".join(segment.casefold() for segment in segments)


def is_link(st: os.stat_result) -> bool:
    """symlink、junction 與其他 reparse point 一律當成連結，不跟隨。"""
    if getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return stat.S_ISLNK(st.st_mode)


def extended(path: str) -> str:
    """內部操作（垃圾桶、掃描用量）用的長路徑寫法，不受 260 個字元的限制。

    垃圾桶裡的資料夾比原本的位置多了一層，裡面深處的檔案可能超過 260 個
    字元；對外的路徑仍然限制在 MAX_FULL_PATH 以內。
    """
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    path = os.path.abspath(path)
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


@dataclasses.dataclass(frozen=True)
class Resolved:
    """解析過、確認安全的位置。stat 是 None 代表還不存在。"""

    segments: tuple[str, ...]
    path: str
    stat: os.stat_result | None

    @property
    def exists(self) -> bool:
        return self.stat is not None

    @property
    def is_dir(self) -> bool:
        return self.stat is not None and stat.S_ISDIR(self.stat.st_mode)

    @property
    def is_file(self) -> bool:
        return self.stat is not None and stat.S_ISREG(self.stat.st_mode)

    @property
    def size(self) -> int:
        return self.stat.st_size if self.is_file and self.stat is not None else 0

    @property
    def mtime_ns(self) -> int:
        return self.stat.st_mtime_ns if self.stat is not None else 0

    @property
    def display(self) -> str:
        return join_path(self.segments)


class DataRoot:
    """雲端資料夾。根目錄本身在啟動時解析一次，之後的路徑都從這裡往下走。"""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        real = os.path.realpath(os.fspath(root))
        if not os.path.isdir(real):
            raise FileNotFoundError(f"雲端資料夾不存在：{real}")
        self.path = real
        self.internal = os.path.join(real, INTERNAL_DIR_NAME)
        self.tmp_dir = os.path.join(self.internal, "tmp")
        self.trash_dir = os.path.join(self.internal, "trash")
        os.makedirs(self.tmp_dir, exist_ok=True)
        os.makedirs(self.trash_dir, exist_ok=True)
        self._internal_stat = os.stat(self.internal)

    def resolve(self, segments: Sequence[str]) -> Resolved:
        segments = tuple(segments)
        for segment in segments:
            check_segment(segment)
        if segments and segments[0].casefold() == INTERNAL_DIR_NAME:
            raise PathError("這個位置是阿舍雲自己用的，不能存取", code="forbidden")
        full = os.path.join(self.path, *segments)
        if len(full) > MAX_FULL_PATH:
            raise PathError(f"路徑太長：Windows 只認得 {MAX_FULL_PATH} 個字元以內的路徑")
        if not segments:
            return Resolved(segments, full, os.stat(self.path))

        current = self.path
        st: os.stat_result | None = None
        for index, segment in enumerate(segments):
            current = os.path.join(current, segment)
            try:
                st = os.lstat(current)
            except FileNotFoundError:
                st = None
                break
            except NotADirectoryError:
                raise PathError("路徑中有一段是檔案，不是資料夾", code="conflict") from None
            except PermissionError:
                raise PathError("沒有權限讀取這個位置", code="forbidden") from None
            if is_link(st):
                raise PathError("阿舍雲不跟隨連結（符號連結、junction）", code="forbidden")
            # 名稱比對擋不住 8.3 短檔名（例如 ARTHUR~1），所以再比一次是不是同一個資料夾。
            if index == 0 and os.path.samestat(st, self._internal_stat):
                raise PathError("這個位置是阿舍雲自己用的，不能存取", code="forbidden")
            if index < len(segments) - 1 and not stat.S_ISDIR(st.st_mode):
                raise PathError("路徑中有一段是檔案，不是資料夾", code="conflict")
        return Resolved(segments, full, st)
