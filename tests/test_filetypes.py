"""檔案的類型名稱：服務算好放進清單的回應，網頁與阿舍雲管理顯示同一個字。"""

from __future__ import annotations

import pytest

from arthur_drive_host import filetypes


def test_folders_files_without_extension_and_dotfiles():
    assert filetypes.type_name("任何名稱", is_dir=True) == "資料夾"
    assert filetypes.type_name("README") == "檔案"
    assert filetypes.type_name(".gitignore") == "檔案", "開頭的句點不算副檔名（跟檔案總管一樣）"
    assert filetypes.extension_of("a.Tar.GZ") == ".gz"


def test_unregistered_extension_reads_like_explorer(monkeypatch):
    monkeypatch.setattr(filetypes, "_shell_type_name", lambda extension: None)
    monkeypatch.setattr(filetypes, "_cache", {})
    assert filetypes.type_name("x.zqzq") == "ZQZQ 檔案"


def test_one_lookup_per_extension(monkeypatch):
    calls = []
    monkeypatch.setattr(filetypes, "_cache", {})
    monkeypatch.setattr(filetypes, "_shell_type_name", lambda extension: calls.append(extension) or "測試類型")
    assert [filetypes.type_name(n) for n in ("a.abc", "B.ABC", "c.abc")] == ["測試類型"] * 3
    assert calls == [".abc"]


@pytest.mark.windows
def test_windows_gives_a_real_type_name():
    name = filetypes.type_name("x.txt")
    assert name and name != "TXT 檔案", "文字文件是 Windows 一定有登記的類型"


def test_listings_carry_the_type_name(storage, data_dir):
    (data_dir / "資料夾一").mkdir()
    (data_dir / "a.txt").write_bytes(b"x")
    entries = {entry["name"]: entry for entry in storage.list_dir(storage.resolve(()))}
    assert entries["資料夾一"]["type_name"] == "資料夾"
    assert entries["a.txt"]["type_name"] == filetypes.type_name("a.txt")
    assert storage.describe(storage.resolve(("a.txt",)))["type_name"] == entries["a.txt"]["type_name"]
