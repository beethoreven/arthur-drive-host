# -*- mode: python ; coding: utf-8 -*-
# 把阿舍雲服務打包成一個資料夾：dist\arthur-drive-host\arthur-drive-host.exe 加上它用到的檔案。
# 在 arthur-drive-host 資料夾裡執行（venv 先照 requirements-build.txt 裝好）：
#   .venv\Scripts\python -m PyInstaller packaging\arthur-drive-host.spec --noconfirm
#   .venv\Scripts\python packaging\smoke_test.py dist\arthur-drive-host\arthur-drive-host.exe
#
# 為什麼這樣設定：
# - 一個資料夾（onedir），不打成單一檔案（onefile）：單一檔案每次啟動都要把整包解壓到暫存資料夾，
#   啟動慢、防毒每次重掃，被強制結束時暫存資料夾也不會清掉。服務一直開著，當掉時還會被重新啟動。
# - 主控台程式：阿舍雲管理從標準輸出讀管理入口的埠號與狀態（啟動時不顯示主控台視窗）。
# - UTF-8 模式（等於 python -X utf8，開發時也這樣跑）：雲端資料夾的路徑、檔名、紀錄都可能有中文；
#   不開的話，沒指定編碼的 open() 與子行程的輸出照系統字碼頁（繁體中文的 Windows 是 cp950）讀寫。
# - 不用 UPX 壓縮：省下的空間不多，壓縮過的執行檔更容易被防毒誤判。
# - 檔案內容（工作管理員顯示的「阿舍雲服務」）寫在這裡，版本號從 arthur_drive_host/__init__.py 讀，
#   跟服務自己回報的版本一定相同。
# - 圖示跟阿舍雲管理同一個（arthur-drive-manager 的 packaging\make_icon.ps1 產生的 AppIcon.ico）。
import os
import re

from PyInstaller.utils.hooks import copy_metadata
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo,
    StringFileInfo,
    StringStruct,
    StringTable,
    VarFileInfo,
    VarStruct,
    VSVersionInfo,
)

root = os.path.dirname(SPECPATH)
src = os.path.join(root, "src")

with open(os.path.join(src, "arthur_drive_host", "__init__.py"), encoding="utf-8") as handle:
    version = re.search(r'^__version__ = "([^"]+)"', handle.read(), re.MULTILINE).group(1)
numbers = [int(part) for part in re.findall(r"\d+", version)[:4]]
numbers += [0] * (4 - len(numbers))

version_info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=tuple(numbers), prodvers=tuple(numbers), mask=0x3F, flags=0x0, OS=0x40004, fileType=0x1, subtype=0x0, date=(0, 0)),
    kids=[
        StringFileInfo(
            [
                # 0404 = 繁體中文（台灣），04B0 = Unicode
                StringTable(
                    "040404B0",
                    [
                        StringStruct("FileDescription", "阿舍雲服務"),
                        StringStruct("FileVersion", version),
                        StringStruct("InternalName", "arthur-drive-host"),
                        StringStruct("OriginalFilename", "arthur-drive-host.exe"),
                        StringStruct("ProductName", "阿舍雲"),
                        StringStruct("ProductVersion", version),
                    ],
                )
            ]
        ),
        VarFileInfo([VarStruct("Translation", [0x0404, 1200])]),
    ],
)

a = Analysis(
    [os.path.join(src, "arthur_drive_host", "__main__.py")],
    pathex=[src],
    binaries=[],
    # cheroot 用自己的中繼資料取得版本號（讀不到時是 unknown）：帶上，跟開發時一樣。
    datas=copy_metadata("cheroot"),
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter"],
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data)

exe = EXE(
    pyz,
    a.scripts,
    [("X utf8", None, "OPTION")],
    exclude_binaries=True,
    name="arthur-drive-host",
    icon=os.path.join(SPECPATH, "arthur-drive-host.ico"),
    version=version_info,
    debug=False,
    strip=False,
    upx=False,
    console=True,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="arthur-drive-host",
)
