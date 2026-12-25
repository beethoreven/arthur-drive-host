"""縮圖：權限同預覽、WebP 長邊 320、ETag／304、原圖換了快取失效、壞圖與非圖片回 415、維護清快取。"""

from __future__ import annotations

import io
import os
import time

import pytest
from PIL import Image

from arthur_drive_host import thumbs
from test_api_web import FRIEND, OWNER, configured, events, login, share, web  # noqa: F401  (fixtures)


def png(width, height, color=(200, 30, 30)):
    out = io.BytesIO()
    Image.new("RGB", (width, height), color).save(out, "PNG")
    return out.getvalue()


@pytest.fixture
def pictures(data_dir):
    folder = data_dir / "相片"
    folder.mkdir()
    (folder / "大.png").write_bytes(png(1600, 800))
    (folder / "壞.jpg").write_bytes(b"not really a jpeg")
    (folder / "說明.txt").write_text("hello")
    return folder


def thumb(web, headers, path, space="drive", extra=None):
    return web.get(f"/web/v1/spaces/{space}/thumbnail/{path}", headers={**headers, **(extra or {})})


def test_thumbnail_is_small_webp_with_cache_headers(web, configured, pictures):
    headers = login(web, OWNER)
    reply = thumb(web, headers, "相片/大.png")
    assert reply.status_code == 200 and reply.mimetype == "image/webp"
    image = Image.open(io.BytesIO(reply.data))
    assert image.format == "WEBP" and max(image.size) == 320 and image.size == (320, 160)
    assert reply.headers["Cache-Control"] == "private, max-age=86400"
    etag = reply.headers["ETag"]
    again = thumb(web, headers, "相片/大.png", extra={"If-None-Match": etag})
    assert again.status_code == 304 and again.data == b""
    assert events(configured, "preview") == [] and events(configured, "download") == [], "不記活動紀錄"


def test_changed_picture_gets_a_new_thumbnail(web, configured, pictures):
    headers = login(web, OWNER)
    first = thumb(web, headers, "相片/大.png")
    (pictures / "大.png").write_bytes(png(400, 1200, (10, 200, 10)))
    stamp = time.time() + 5
    os.utime(pictures / "大.png", (stamp, stamp))
    second = thumb(web, headers, "相片/大.png", extra={"If-None-Match": first.headers["ETag"]})
    assert second.status_code == 200 and second.headers["ETag"] != first.headers["ETag"]
    assert Image.open(io.BytesIO(second.data)).size == (107, 320)


def test_no_thumbnail_for_broken_or_non_images(web, configured, pictures):
    headers = login(web, OWNER)
    for path in ("相片/壞.jpg", "相片/說明.txt", "相片"):
        reply = thumb(web, headers, path)
        assert reply.status_code == 415 and reply.json["error"] == "no_thumbnail", path


def test_too_large_picture_has_no_thumbnail(web, configured, pictures, monkeypatch):
    headers = login(web, OWNER)
    monkeypatch.setitem(thumbs.rules.PREVIEW_LIMITS, "image", 10)
    assert thumb(web, headers, "相片/大.png").status_code == 415


def test_decompression_bomb_is_refused(web, configured, pictures, monkeypatch):
    headers = login(web, OWNER)
    monkeypatch.setattr(thumbs, "MAX_PIXELS", 1000)
    assert thumb(web, headers, "相片/大.png").status_code == 415


def test_thumbnails_follow_permissions(web, configured, pictures, data_dir):
    (data_dir / "別的").mkdir()
    (data_dir / "別的" / "x.png").write_bytes(png(10, 10))
    space = share(configured, "相片")
    friend = login(web, FRIEND)
    assert thumb(web, friend, "大.png", space=space).status_code == 200
    assert thumb(web, friend, "../別的/x.png", space=space).status_code in (400, 403, 404)
    assert web.get("/web/v1/spaces/drive/thumbnail/別的/x.png", headers=friend).status_code == 403
    assert web.get("/web/v1/spaces/drive/thumbnail/相片/大.png").status_code == 401


def test_cache_is_written_and_pruned(configured, pictures, tmp_path, monkeypatch):
    cache = configured.require_thumbnails()
    target = configured.storage.resolve(("相片", "大.png"))
    st = os.stat(target.path)
    cache.get(target.segments, target.path, st.st_size, st.st_mtime_ns)
    files = [os.path.join(d, n) for d, _, names in os.walk(cache.directory) for n in names]
    assert len(files) == 1
    old = time.time() - thumbs.MAX_IDLE.total_seconds() - 60
    os.utime(files[0], (old, old))
    assert cache.prune() == 1 and not os.path.exists(files[0])
    cache.get(target.segments, target.path, st.st_size, st.st_mtime_ns)
    monkeypatch.setattr(thumbs, "MAX_TOTAL", 1)
    assert cache.prune() == 1, "總量超過上限從最久沒用的清"


def test_cache_is_not_written_when_the_disk_is_low(configured, pictures, disk):
    cache = configured.require_thumbnails()
    cache._min_free = lambda: 10**18
    target = configured.storage.resolve(("相片", "大.png"))
    st = os.stat(target.path)
    assert cache.get(target.segments, target.path, st.st_size, st.st_mtime_ns)[:4] == b"RIFF"
    assert not any(names for _, _, names in os.walk(cache.directory))


def test_only_the_listed_decoders_are_used(web, configured, pictures, monkeypatch):
    """副檔名是圖片、內容是別種格式的不做：不讓 Pillow 照內容去試其他解碼器（EPS 會執行外部程式）。"""
    headers = login(web, OWNER)
    tiff = io.BytesIO()
    Image.new("RGB", (8, 8)).save(tiff, "TIFF")
    (pictures / "其實是 TIFF.png").write_bytes(tiff.getvalue())
    eps = io.BytesIO()
    Image.new("RGB", (8, 8)).save(eps, "EPS")
    (pictures / "其實是 EPS.jpg").write_bytes(eps.getvalue())
    for name in ("其實是 TIFF.png", "其實是 EPS.jpg"):
        reply = thumb(web, headers, f"相片/{name}")
        assert reply.status_code == 415 and reply.json["error"] == "no_thumbnail", name


@pytest.mark.parametrize("name", thumbs.rules.IMAGE_DECODERS)
def test_every_listed_decoder_still_makes_thumbnails(web, configured, pictures, name):
    headers = login(web, OWNER)
    extension = {"JPEG": "jpg"}.get(name, name.lower())
    out = io.BytesIO()
    Image.new("RGB", (640, 320), (20, 120, 200)).save(out, name)
    (pictures / f"一般.{extension}").write_bytes(out.getvalue())
    reply = thumb(web, headers, f"相片/一般.{extension}")
    assert reply.status_code == 200 and Image.open(io.BytesIO(reply.data)).size == (320, 160)


def test_a_decoder_missing_from_this_build_does_not_break_the_others(web, configured, pictures, monkeypatch):
    headers = login(web, OWNER)
    monkeypatch.setattr(thumbs.rules, "IMAGE_DECODERS", ("PNG", "NOT-IN-THIS-BUILD"))
    assert thumb(web, headers, "相片/大.png").status_code == 200
