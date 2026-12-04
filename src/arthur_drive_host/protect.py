"""把要能再顯示、又不能明文存在資料庫裡的字串（公開連結的隨機碼）加密。

Windows 上用 DPAPI（CryptProtectData，目前的 Windows 使用者）：只有這台電腦上的這個使用者解得開，
資料庫或備份檔被複製走，裡面的東西不能直接用。換一台電腦、或用別的使用者還原備份時解不開，
這時連結照樣能用（查的是雜湊），只是阿舍雲管理沒辦法再顯示它的網址，要重新建一條。

不是 Windows 時（只有測試會遇到）不加密，原樣存。
"""

from __future__ import annotations

import base64
import os

_ENTROPY = b"arthur-drive link code"
_PREFIX_DPAPI = "dpapi:"
_PREFIX_PLAIN = "plain:"

if os.name == "nt":
    import ctypes
    import ctypes.wintypes as wt

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_Blob), wt.LPCWSTR, ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, wt.DWORD,
        ctypes.POINTER(_Blob),
    ]
    _crypt32.CryptProtectData.restype = wt.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p, wt.DWORD,
        ctypes.POINTER(_Blob),
    ]
    _crypt32.CryptUnprotectData.restype = wt.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p
    _CRYPTPROTECT_UI_FORBIDDEN = 0x1

    def _blob(data: bytes) -> tuple[_Blob, ctypes.Array]:
        buffer = ctypes.create_string_buffer(data, len(data))
        return _Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char))), buffer

    def _call(function, data: bytes) -> bytes:
        source, _keep = _blob(data)
        entropy, _keep_entropy = _blob(_ENTROPY)
        out = _Blob()
        if not function(ctypes.byref(source), None, ctypes.byref(entropy), None, None,
                        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)):
            raise OSError(ctypes.get_last_error(), "DPAPI 失敗")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))

    def protect(text: str) -> str:
        sealed = _call(_crypt32.CryptProtectData, text.encode("utf-8"))
        return _PREFIX_DPAPI + base64.b64encode(sealed).decode("ascii")

else:

    def protect(text: str) -> str:
        return _PREFIX_PLAIN + text


def unprotect(value: str | None) -> str | None:
    """解不開（別台電腦、別的使用者、壞掉的值）時回 None。"""
    if not value:
        return None
    if value.startswith(_PREFIX_PLAIN):
        return value[len(_PREFIX_PLAIN):]
    if value.startswith(_PREFIX_DPAPI) and os.name == "nt":
        try:
            return _call(_crypt32.CryptUnprotectData, base64.b64decode(value[len(_PREFIX_DPAPI):])).decode("utf-8")
        except (OSError, ValueError):
            return None
    return None
