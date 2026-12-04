"""路徑安全層：攻擊案例整組，加上連結、8.3 短檔名、大小寫。"""

from __future__ import annotations

import ctypes
import os

import pytest

from arthur_drive_host.core.paths import (
    MAX_FULL_PATH,
    PathError,
    check_segment,
    extended,
    path_key,
    split_path,
)

# ---------------------------------------------------------------- 單一名稱


@pytest.mark.parametrize(
    "segment",
    [
        "",
        ".",
        "..",
        "a" * 256,
        "a<b",
        "a>b",
        'a"b',
        "a|b",
        "a?b",
        "a*b",
        "a:b",
        "file.txt:secret",
        "file.txt::$DATA",
        "a\x00b",
        "a\x1fb",
        "trailing.",
        "trailing ",
        "...",
        "CON",
        "con",
        "Con.txt",
        "CON .txt",
        "nul.tar.gz",
        "AUX",
        "PRN.log",
        "COM1",
        "com9.txt",
        "COM¹",
        "LPT³.txt",
        "CONIN$",
        "conout$",
        "CLOCK$",
    ],
)
def test_segment_rejects(segment):
    with pytest.raises(PathError) as caught:
        check_segment(segment)
    assert caught.value.code == "bad_path"


@pytest.mark.parametrize(
    "segment",
    ["report.pdf", "中文檔名.pdf", " leading space", ".hidden", "CONSOLE", "COM10", "nul_file", "a" * 255, "~$temp.docx"],
)
def test_segment_accepts(segment):
    check_segment(segment)


# ---------------------------------------------------------------- 整條路徑


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ()),
        ("", ()),
        ("/", ()),
        ("a/b.txt", ("a", "b.txt")),
        ("/a/b/", ("a", "b")),
        ("//server/share", ("server", "share")),
    ],
)
def test_split_path(raw, expected):
    assert split_path(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["a//b", "a\\b", "..\\x", "../a", "a/../b", "a/./b", "C:/x", "C:", "a/CON", "a/b./c", "\\\\server\\share"],
)
def test_split_path_rejects(raw):
    with pytest.raises(PathError):
        split_path(raw)


def test_path_key_ignores_case():
    assert path_key(("Docs", "Report.PDF")) == path_key(("docs", "report.pdf"))


@pytest.mark.windows
def test_extended_paths():
    assert extended("C:\\x\\y") == "\\\\?\\C:\\x\\y"
    assert extended("\\\\server\\share\\x") == "\\\\?\\UNC\\server\\share\\x"
    assert extended("\\\\?\\C:\\x") == "\\\\?\\C:\\x"


# ---------------------------------------------------------------- 在磁碟上解析


def test_resolve_root_and_missing(root):
    top = root.resolve(())
    assert top.exists and top.is_dir and top.display == ""
    missing = root.resolve(("new", "deep", "file.txt"))
    assert not missing.exists, "不存在的位置回傳 stat=None，不是錯誤"
    assert missing.path == os.path.join(root.path, "new", "deep", "file.txt")


@pytest.mark.parametrize("segments", [(".arthur-drive",), (".ARTHUR-DRIVE",), (".arthur-drive", "trash")])
def test_resolve_refuses_internal_dir(root, segments):
    with pytest.raises(PathError) as caught:
        root.resolve(segments)
    assert caught.value.code == "forbidden"


def test_resolve_file_in_the_middle_is_conflict(root, data_dir):
    (data_dir / "a.txt").write_bytes(b"x")
    with pytest.raises(PathError) as caught:
        root.resolve(("a.txt", "b"))
    assert caught.value.code == "conflict"


def test_resolve_too_long(root):
    with pytest.raises(PathError) as caught:
        root.resolve(("x" * 200, "y" * (MAX_FULL_PATH - 200)))
    assert caught.value.code == "bad_path"


def test_resolve_checks_segments_before_touching_disk(root):
    for segments in (("CON",), ("a", ".."), ("file.txt:stream",)):
        with pytest.raises(PathError):
            root.resolve(segments)


@pytest.mark.windows
def test_resolve_is_case_insensitive(root, data_dir):
    (data_dir / "Docs").mkdir()
    (data_dir / "Docs" / "A.txt").write_bytes(b"x")
    found = root.resolve(("docs", "a.TXT"))
    assert found.is_file, "NTFS 不分大小寫，換個大小寫也要找得到同一個檔案"


@pytest.mark.windows
def test_resolve_refuses_junction(root, data_dir, tmp_path):
    import _winapi

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"secret")
    _winapi.CreateJunction(str(outside), str(data_dir / "link"))
    for segments in (("link",), ("link", "secret.txt")):
        with pytest.raises(PathError) as caught:
            root.resolve(segments)
        assert caught.value.code == "forbidden", f"{segments} 經過 junction，必須拒絕"


def test_resolve_refuses_symlink(root, data_dir, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    try:
        os.symlink(outside, data_dir / "link.txt")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"這個帳號不能建立符號連結：{exc}")
    with pytest.raises(PathError) as caught:
        root.resolve(("link.txt",))
    assert caught.value.code == "forbidden"


def _short_name(path: str) -> str:
    buffer = ctypes.create_unicode_buffer(1024)
    if not ctypes.windll.kernel32.GetShortPathNameW(path, buffer, len(buffer)):
        return path
    return buffer.value


@pytest.mark.windows
def test_resolve_refuses_internal_dir_by_short_name(root):
    short = os.path.basename(_short_name(root.internal))
    if short.casefold() == ".arthur-drive":
        pytest.skip("這個磁碟沒有產生 8.3 短檔名")
    with pytest.raises(PathError) as caught:
        root.resolve((short,))
    assert caught.value.code == "forbidden", f"短檔名 {short} 指到的是阿舍雲自己的資料夾"
