"""網頁大圖示模式用的縮圖：長邊 320px 的 WebP，做好放在服務自己的資料夾（不放雲端資料夾）。

- 只做 rules.PREVIEW_TYPES 裡的圖片、而且在預覽的大小上限內；其他（太大、壞檔、看不懂的格式）回 NoThumbnail，
  網頁改顯示檔案類型的圖示。
- 快取的檔名是「位置＋大小＋修改時間」的雜湊：原圖換過，名稱就不同，舊的縮圖不會被拿出來用。
- 只用 rules.IMAGE_DECODERS 列的解碼器：內容是別種格式、只有副檔名像圖片的檔案一律不做。
- 解壓縮炸彈：先只讀檔頭看尺寸，像素超過 MAX_PIXELS 就不做（Pillow 本身超過兩倍也會拒絕）。
- 同時最多 WORKERS 張在做（解碼大圖很吃 CPU 與記憶體），其他的排隊，最多等 WAIT_SECONDS（之後回 busy，下次再要）。
- 硬碟剩下的空間低於「硬碟至少要留的空間」時，只做出來回傳、不寫快取。
- 維護時清掉 MAX_IDLE 沒被用過的，總量超過 MAX_TOTAL 時從最久沒用的開始清。
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime as dt
import functools
import hashlib
import io
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable

from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import path_key
from arthur_drive_host.storage import Busy

log = logging.getLogger(__name__)

SIZE = 320
"""縮圖的長邊（px）。"""
QUALITY = 80
MAX_PIXELS = 100_000_000
"""原圖的像素上限（一億，約 10000×10000）。"""
WORKERS = 2
WAIT_SECONDS = 20
MAX_IDLE = dt.timedelta(days=30)
MAX_TOTAL = 500 * rules.MB


@functools.cache
def available() -> bool:
    """這份程式做得出縮圖嗎：在記憶體裡把一張 JPEG 轉成 WebP。打包漏了 Pillow 或它的解碼器時是 False。

    管理入口的 ping 會帶這個值，打包後的冒煙測試靠它確認縮圖能用。
    """
    try:
        from PIL import Image

        source = io.BytesIO()
        Image.new("RGB", (8, 8), (200, 100, 50)).save(source, "JPEG")
        source.seek(0)
        with Image.open(source) as image:
            image.thumbnail((4, 4))
            image.save(io.BytesIO(), "WEBP", quality=QUALITY)
        return True
    except Exception:  # noqa: BLE001  任何原因做不出來都算不能用，詳情寫進紀錄
        log.exception("做不出縮圖：Pillow 或它的 JPEG／WebP 支援不在")
        return False


class NoThumbnail(Exception):
    """這個檔案做不出縮圖（不是圖片、太大、壞檔、看不懂的格式）。"""


class Thumbnails:
    def __init__(
        self,
        directory: str,
        *,
        disk_free: Callable[[str], int],
        min_free: Callable[[], int],
        now: Callable[[], float] = time.time,
    ) -> None:
        self.directory = directory
        self._disk_free = disk_free
        self._min_free = min_free
        self._now = now
        self._pool = concurrent.futures.ThreadPoolExecutor(WORKERS, thread_name_prefix="thumbnail")
        self._lock = threading.Lock()

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def eligible(name: str, size: int) -> bool:
        kind = rules.preview_type(name)
        return kind is not None and kind[0] == "image" and size <= rules.PREVIEW_LIMITS["image"]

    def _cache_path(self, segments: tuple[str, ...], size: int, mtime_ns: int) -> str:
        key = hashlib.sha256(f"{path_key(segments)}\0{size}\0{mtime_ns}".encode()).hexdigest()
        return os.path.join(self.directory, key[:2], key + ".webp")

    def cached(self, segments: tuple[str, ...], size: int, mtime_ns: int) -> bytes | None:
        """已經做好的縮圖；還沒做過回 None。不是能做縮圖的檔案丟 NoThumbnail。"""
        if not segments or not self.eligible(segments[-1], size):
            raise NoThumbnail(segments[-1] if segments else "")
        path = self._cache_path(segments, size, mtime_ns)
        with contextlib.suppress(OSError):
            with open(path, "rb") as handle:
                data = handle.read()
            now = self._now()
            os.utime(path, (now, now))  # 記下最後被用的時間（清快取時從最久沒用的開始）
            return data
        return None

    def get(self, segments: tuple[str, ...], path: str, size: int, mtime_ns: int) -> bytes:
        """這張圖的縮圖（WebP 的內容）。做不出來丟 NoThumbnail。"""
        data = self.cached(segments, size, mtime_ns)
        if data is not None:
            return data
        future = self._pool.submit(_render, path)
        try:
            data = future.result(timeout=WAIT_SECONDS)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise Busy("正在做別的縮圖，請稍後再試", retry_after=rules.BUSY_RETRY_SECONDS) from None
        self._store(self._cache_path(segments, size, mtime_ns), data)
        return data

    def _store(self, cached: str, data: bytes) -> None:
        try:
            if self._disk_free(os.path.dirname(self.directory) or self.directory) - len(data) < self._min_free():
                return
            os.makedirs(os.path.dirname(cached), exist_ok=True)
            tmp = f"{cached}.{secrets.token_hex(4)}.tmp"
            with open(tmp, "wb") as handle:
                handle.write(data)
            os.replace(tmp, cached)
        except OSError as exc:
            log.warning("縮圖寫不進快取：%s", exc)
            with contextlib.suppress(OSError, UnboundLocalError):
                os.remove(tmp)

    def prune(self) -> int:
        """維護：清掉太久沒用的，總量太大時從最久沒用的開始清。回傳清掉幾個。"""
        files: list[tuple[float, int, str]] = []
        removed = 0
        cutoff = self._now() - MAX_IDLE.total_seconds()
        for folder, _dirs, names in os.walk(self.directory):
            for name in names:
                path = os.path.join(folder, name)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                if name.endswith(".tmp") and st.st_mtime < self._now() - 3600:
                    removed += _remove(path)
                elif st.st_mtime < cutoff:
                    removed += _remove(path)
                elif name.endswith(".webp"):
                    files.append((st.st_mtime, st.st_size, path))
        total = sum(size for _, size, _ in files)
        for _mtime, size, path in sorted(files):
            if total <= MAX_TOTAL:
                break
            removed += _remove(path)
            total -= size
        if removed:
            log.info("清掉 %d 個縮圖快取", removed)
        return removed


def _remove(path: str) -> int:
    try:
        os.remove(path)
        return 1
    except OSError:
        return 0


def _render(path: str) -> bytes:
    from PIL import Image, ImageOps, UnidentifiedImageError

    Image.MAX_IMAGE_PIXELS = MAX_PIXELS
    Image.init()  # 載入全部的格式；只做一次，之後呼叫什麼都不做
    # 這份 Pillow 沒有的格式要先拿掉：指名一個沒登記的格式，Image.open 會丟 KeyError。
    decoders = [name for name in rules.IMAGE_DECODERS if name in Image.OPEN]
    try:
        with Image.open(path, formats=decoders) as image:
            width, height = image.size
            if width <= 0 or height <= 0 or width * height > MAX_PIXELS:
                raise NoThumbnail("圖片太大")
            image.draft("RGB", (SIZE * 2, SIZE * 2))  # JPEG 直接用縮小的解碼，快很多
            image = ImageOps.exif_transpose(image)
            image.thumbnail((SIZE, SIZE), Image.Resampling.LANCZOS)
            if image.mode not in ("RGB", "RGBA"):
                image = image.convert("RGBA" if "A" in image.getbands() or "transparency" in image.info else "RGB")
            out = io.BytesIO()
            image.save(out, "WEBP", quality=QUALITY, method=4)
            return out.getvalue()
    except NoThumbnail:
        raise
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError, SyntaxError, EOFError, MemoryError) as exc:
        raise NoThumbnail(str(exc)) from None
