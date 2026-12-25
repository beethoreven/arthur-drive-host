"""端對端：用指令起真的服務、用真的 client 模組連線。先走一次正常的存取，再故意製造斷線、
沒有回應、當機、空間已滿，確認正式位置不會出現壞掉的檔案、寫入不會遺失、host 回來後照順序補送。"""

from __future__ import annotations

import concurrent.futures
import contextlib
import hashlib
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from arthur_drive import HostOffline, KeyRejected, NotFound
from arthur_drive_host.core.rules import GB, item_cost

from e2e_harness import APP, STALL_TIMEOUT, clean_env, run_host, run_python, wait_until

pytestmark = pytest.mark.e2e

log = logging.getLogger(__name__)

MB = 1024 * 1024


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(MB), b""):
            digest.update(chunk)
    return digest.hexdigest()


def random_file(path: Path, size: int) -> str:
    """寫一個 size bytes 的隨機內容檔案，回傳它的 SHA-256。"""
    digest = hashlib.sha256()
    with open(path, "wb") as handle:
        remaining = size
        while remaining:
            chunk = os.urandom(min(MB, remaining))
            handle.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------- 正常存取


def test_round_trip(cloud, make_drive, tmp_path):
    drive = make_drive(cloud.url, cloud.key)
    assert drive.list() == [], "程式的根資料夾一開始是空的"
    status = drive.status(probe=True)
    assert status.online and status.app == APP and status.root == f"apps/{APP}", status.message
    assert status.next_window is not None, "host 的清醒時段有傳過來"

    content = "第一份報告\n".encode() * 1000
    stored = drive.put(content, "2026/報告.txt")
    assert stored.state == "stored" and stored.change == "created", stored.message
    on_disk = cloud.app_dir / "2026" / "報告.txt"
    assert on_disk.read_bytes() == content, "檔案就放在雲端資料夾裡，檔案總管看得到"

    [folder] = drive.list()
    assert (folder.name, folder.type) == ("2026", "dir")
    [entry] = drive.list("2026")
    assert (entry.name, entry.size, entry.pending) == ("報告.txt", len(content), False)
    assert drive.stat("2026").type == "dir"
    assert drive.stat("2026/報告.txt", checksum=True).sha256 == sha(content)
    assert drive.read("2026/報告.txt") == content
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    assert drive.get("2026/報告.txt", downloads).read_bytes() == content
    assert [path.name for path in downloads.iterdir()] == ["報告.txt"], "下載完不留暫存檔"

    replaced = drive.put(b"v2", "2026/報告.txt")
    assert replaced.state == "stored" and replaced.change == "replaced", replaced.message
    assert drive.put(b"v2", "2026/報告.txt").change == "unchanged", "內容相同就不再傳一次"
    deleted = drive.delete("2026/報告.txt")
    assert deleted.state == "deleted" and deleted.existed, deleted.message
    assert not on_disk.exists()
    again = drive.delete("2026/報告.txt")
    assert again.state == "deleted" and again.existed is False, "本來就不在也算刪除成功"

    assert cloud.trash_contents("報告.txt") == sorted([content, b"v2"]), "被蓋掉的舊版與被刪掉的檔案都進了垃圾桶"
    trash = cloud.host("trash", "list").stdout
    assert f"apps/{APP}/2026/報告.txt" in trash and "被覆蓋" in trash and "刪除" in trash, trash


def test_large_file(cloud, make_drive, tmp_path):
    source = tmp_path / "video.mp4"
    digest = random_file(source, 100 * MB)
    drive = make_drive(cloud.url, cloud.key)
    started = time.monotonic()
    result = drive.put(source, "videos/video.mp4")
    assert result.state == "stored" and result.sha256 == digest, result.message
    uploaded = time.monotonic()
    assert file_sha(drive.get("videos/video.mp4", tmp_path / "back.mp4")) == digest
    log.info("100 MB：存進去 %.1f 秒，拿回來 %.1f 秒", uploaded - started, time.monotonic() - uploaded)


# ---------------------------------------------------------------- 連線出問題


def test_download_resumes_where_the_connection_dropped(cloud, make_drive, proxy, tmp_path):
    content = os.urandom(3 * MB)
    cloud.app_dir.mkdir(parents=True)
    (cloud.app_dir / "big.bin").write_bytes(content)
    drive = make_drive(proxy.url, cloud.key)
    drive.status(probe=True)  # 先打過招呼：接下來經過轉送站的就只有下載本身
    proxy.forget_traffic()
    proxy.cut_download(after=MB)
    saved = drive.get("big.bin", tmp_path / "big.bin")
    assert saved.read_bytes() == content
    assert proxy.cuts == 1
    assert b"range: bytes=" in proxy.upstream.lower(), "從斷掉的地方接著下載，不是整個重來"


def test_upload_cut_midway_is_sent_again_without_partial_files(cloud, make_drive, proxy):
    content = os.urandom(4 * MB)
    drive = make_drive(proxy.url, cloud.key)
    drive.status(probe=True)
    proxy.cut_upload(after=MB)
    result = drive.put(content, "cut.bin")
    # 斷在重用的連線上：模組換一條新連線重送一次（瀏覽器對重用的連線也這樣做）。
    assert result.state == "stored" and proxy.cuts == 1, result.message
    assert file_sha(cloud.app_dir / "cut.bin") == sha(content)
    wait_until(lambda: not cloud.tmp_files(), message="服務刪掉斷掉那一次的暫存檔")


def test_host_that_accepts_but_never_answers(cloud, make_drive, proxy):
    proxy.black_hole = True
    drive = make_drive(proxy.url, cloud.key)
    started = time.monotonic()
    result = drive.put(b"hello", "hole.txt")
    elapsed = time.monotonic() - started
    assert result.state == "queued" and result.reason == "stalled", result.message
    assert elapsed < STALL_TIMEOUT + 3, f"等了 {elapsed:.1f} 秒才放棄"
    status = drive.status()
    assert status.online is False and status.pending == 1, status.message

    proxy.black_hole = False
    flushed = drive.flush()
    assert flushed.delivered == 1 and flushed.pending == 0, flushed.message
    assert (cloud.app_dir / "hole.txt").read_bytes() == b"hello"


def test_writes_wait_while_the_host_is_down_and_replay_in_order(cloud, make_drive):
    drive = make_drive(cloud.url, cloud.key)
    assert drive.put(b"v1", "notes/a.txt").state == "stored"
    assert cloud.service.stop(), "服務收到 Ctrl+Break 會收尾後結束"

    started = time.monotonic()
    v2 = drive.put(b"v2", "notes/a.txt")
    assert v2.state == "queued" and v2.reason in ("refused", "timeout"), v2.message
    assert time.monotonic() - started < 10, "連不上時幾秒內就回來，不會卡住"
    assert v2.next_window is not None and v2.retry_at is not None, "告訴程式 host 什麼時候會回來"
    assert drive.put(b"b", "notes/b.txt").state == "queued"
    assert drive.delete("notes/a.txt").state == "queued"
    assert drive.put(b"v3", "notes/a.txt").state == "queued"
    assert [(op.kind, op.path) for op in drive.queue()] == [
        ("put", "notes/b.txt"),
        ("delete", "notes/a.txt"),
        ("put", "notes/a.txt"),
    ], "v2 被後面的刪除取代，不用送"
    assert drive.read("notes/a.txt") == b"v3", "自己還在排隊的寫入讀得到"
    started = time.monotonic()
    with pytest.raises(HostOffline):
        drive.list("notes")
    assert time.monotonic() - started < 1, "已經知道 host 不在，不再等連線逾時"

    cloud.service.start()
    flushed = drive.flush()
    assert (flushed.delivered, flushed.pending, flushed.blocked) == (3, 0, 0), flushed.message
    assert (cloud.app_dir / "notes" / "a.txt").read_bytes() == b"v3"
    assert (cloud.app_dir / "notes" / "b.txt").read_bytes() == b"b"
    assert cloud.trash_contents("a.txt") == [b"v1"], "照順序重播：先刪掉 v1（進垃圾桶），再放上 v3"


def test_service_killed_mid_upload(cloud, make_drive, proxy, tmp_path):
    source = tmp_path / "upload.bin"
    digest = random_file(source, 8 * MB)
    drive = make_drive(proxy.url, cloud.key)
    proxy.throttle = (64 * 1024, 0.05)  # 大約每秒 1.3 MB：上傳要好幾秒

    def partial_uploads() -> list[Path]:
        found = []
        for path in cloud.tmp_files():
            with contextlib.suppress(FileNotFoundError):
                if path.stat().st_size >= MB:
                    found.append(path)
        return found

    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        future = pool.submit(drive.put, source, "upload.bin")
        partial = wait_until(partial_uploads, timeout=30, message="服務開始把上傳的內容寫進暫存區")
        cloud.service.kill()
        result = future.result(timeout=60)
    assert result.state == "queued", result.message
    final = cloud.app_dir / "upload.bin"
    assert not final.exists(), "當機時正式位置不能出現半個檔案"
    assert all(path.exists() for path in partial), "當機留下的只有暫存檔"

    proxy.throttle = None
    cloud.service.start()
    assert not cloud.tmp_files(), "重新啟動時清掉上次留下的暫存檔"
    flushed = drive.flush()
    assert flushed.delivered == 1 and flushed.pending == 0, flushed.message
    assert file_sha(final) == digest


# ---------------------------------------------------------------- 空間上限與直接操作資料夾


def test_over_quota_uploads_wait_in_the_queue_and_nothing_is_deleted(cloud, make_drive):
    cloud.wait_for_scan()
    drive = make_drive(cloud.url, cloud.key)
    assert drive.put(b"kept", "kept.txt").state == "stored"
    direct = cloud.app_dir / "直接放的.bin"
    direct.write_bytes(b"d" * 1000)
    cloud.host("quota", "100")
    with cloud.settings() as settings:
        settings.add_usage(100 * GB)  # 當成已經用掉 100 GB（比真的塞 100 GB 快）
    assert "已超過上限" in cloud.host("status").stdout

    result = drive.put(b"new" * 1000, "new.txt")
    assert result.state == "queued" and result.reason == "quota_exceeded", result.message
    assert result.retry_at is not None
    assert not (cloud.app_dir / "new.txt").exists()
    assert not cloud.tmp_files(), "空間已滿在收內容之前就拒絕，暫存區沒有東西"
    assert direct.exists() and (cloud.app_dir / "kept.txt").exists(), "超過上限不會刪任何東西"
    status = drive.status()
    assert status.pending == 1 and status.head_error, status.message

    with cloud.settings() as settings:
        settings.add_usage(-100 * GB)  # 清出空間
    flushed = drive.flush()
    assert flushed.delivered == 1 and flushed.pending == 0, flushed.message
    assert (cloud.app_dir / "new.txt").read_bytes() == b"new" * 1000


def test_files_put_into_the_folder_directly_are_in_the_cloud(cloud, make_drive):
    cloud.wait_for_scan()
    with cloud.settings() as settings:
        before = settings.usage_bytes
    folder = cloud.app_dir / "掃描"
    folder.mkdir(parents=True)
    content = b"%PDF-1.7 from explorer\n" * 200
    (folder / "收據.pdf").write_bytes(content)

    drive = make_drive(cloud.url, cloud.key)
    [entry] = drive.list("掃描")
    assert (entry.name, entry.size) == ("收據.pdf", len(content)), "沒有匯入或同步的步驟，馬上就看得到"
    assert drive.read("掃描/收據.pdf") == content
    out = cloud.host("usage", "--rescan").stdout
    with cloud.settings() as settings:
        folders = 3  # apps、這個程式的資料夾、掃描：都是上面一起建的
        assert settings.usage_bytes == before + len(content) + folders * item_cost(), out


def test_files_deleted_from_the_folder_directly_skip_the_trash(cloud, make_drive):
    drive = make_drive(cloud.url, cloud.key)
    assert drive.put(b"bye", "old.txt").state == "stored"
    os.remove(cloud.app_dir / "old.txt")
    with pytest.raises(NotFound):
        drive.stat("old.txt")
    assert drive.list() == []
    assert not list(cloud.trash_dir.iterdir())
    assert "垃圾桶是空的" in cloud.host("trash", "list").stdout


# ---------------------------------------------------------------- 金鑰、背景送件、命令列


def test_wrong_key_is_reported_and_logged(cloud, make_drive):
    drive = make_drive(cloud.url, "ad_" + "w" * 43, spool="wrong-key-spool")
    result = drive.put(b"x", "x.txt")
    assert result.state == "queued" and result.reason == "auth", result.message
    with pytest.raises(KeyRejected):
        drive.list()
    events = cloud.host("events").stdout
    assert "rejected" in events and "bad_key" in events, events


def test_agent_thread_delivers_and_stops_with_close(cloud, make_drive):
    drive = make_drive(cloud.url, cloud.key)
    assert drive.put(b"later", "later.txt", wait=0).state == "queued"
    drive.start_agent()
    target = cloud.app_dir / "later.txt"
    wait_until(target.exists, message="背景送件把排隊的檔案送到")
    assert target.read_bytes() == b"later"
    started = time.monotonic()
    drive.close()
    assert time.monotonic() - started < 2, "關閉時不用等背景送件睡醒"


@pytest.mark.windows
def test_second_service_for_the_same_home_exits_with_code_3(cloud):
    """阿舍雲管理靠結束代碼 3 分辨「已經有服務在跑」（例如你從命令列啟動了一個）。

    只在 Windows 上跑：同一個設定資料夾只能有一個服務，靠的是 Windows 的具名 mutex（cli.py 的 cmd_serve），
    其他系統不檢查，第二個服務會一直跑下去。
    """
    second = run_host(
        "--home", str(cloud.home),
        "serve", "--port", "0", "--public-port", "0", "--no-power-management",
        timeout=60,
    )  # fmt: skip
    assert second.returncode == 3 and "已經在執行" in second.stderr, second.stdout + second.stderr
    assert "ARTHUR_DRIVE_ADMIN_PORT" not in second.stdout, "沒有開任何入口"
    assert "執行中" in cloud.host("status").stdout, "原本的服務不受影響"


def test_stop_command_stops_the_service_gracefully(cloud):
    cloud.host("stop")
    assert cloud.service.wait_exit() == 0
    assert "服務已停止" in cloud.service.log_tail()
    assert not (cloud.home / "runtime.json").exists(), "結束時刪掉 runtime.json"
    status = cloud.host("status").stdout
    assert "沒有在執行" in status, status


def test_command_line_client(cloud, tmp_path):
    home = tmp_path / "client-home"

    def client(*args: str) -> subprocess.CompletedProcess[str]:
        return run_python("-m", "arthur_drive", "--home", str(home), "--profile", "diary", *args)

    setup = client("setup", "--url", cloud.url, "--key-file", str(cloud.key_file))
    assert setup.returncode == 0 and f"連線成功：程式「{APP}」" in setup.stdout, setup.stdout + setup.stderr
    assert cloud.key not in setup.stdout + setup.stderr, "金鑰不會印在畫面上"

    # 檔名裡的「众」是繁體中文 Windows 預設的編碼（cp950）沒有的字：輸出導到管線時也要印得出來，不能當掉。
    note = tmp_path / "家中众人.txt"
    note.write_text("今天天氣很好", encoding="utf-8")
    put = client("put", str(note), "diary/")
    assert put.returncode == 0 and "已存到阿舍雲：diary/家中众人.txt" in put.stdout, put.stdout + put.stderr
    assert (cloud.app_dir / "diary" / "家中众人.txt").read_text(encoding="utf-8") == "今天天氣很好"
    assert "家中众人.txt" in client("ls", "diary").stdout

    cloud.service.stop()
    later = tmp_path / "明天.txt"
    later.write_text("明天也是", encoding="utf-8")
    queued = client("put", str(later), "diary/")
    assert queued.returncode == 0 and "已存進本機佇列" in queued.stdout, queued.stdout + queued.stderr
    assert "1 筆等著送" in client("status").stdout
    offline = client("ls", "diary")
    assert offline.returncode == 1 and "連不上阿舍雲" in offline.stderr, offline.stdout + offline.stderr

    cloud.service.start()
    flush = client("flush")
    assert flush.returncode == 0 and "佇列已經送完（這次送出 1 筆）" in flush.stdout, flush.stdout + flush.stderr
    assert (cloud.app_dir / "diary" / "明天.txt").read_text(encoding="utf-8") == "明天也是"


def test_command_line_agent(cloud, tmp_path):
    home = tmp_path / "client-home"
    base = [sys.executable, "-m", "arthur_drive", "--home", str(home), "--profile", "diary"]
    setup = run_python(*base[1:], "setup", "--url", cloud.url, "--key-file", str(cloud.key_file))
    assert setup.returncode == 0, setup.stdout + setup.stderr
    note = tmp_path / "週記.txt"
    note.write_text("這週很忙", encoding="utf-8")
    queued = run_python(*base[1:], "put", str(note), "diary/", "--wait", "0")
    assert queued.returncode == 0, queued.stdout + queued.stderr

    output = tmp_path / "agent.log"
    with open(output, "wb") as sink:
        agent = subprocess.Popen(
            [*base, "agent"],
            stdin=subprocess.DEVNULL,
            stdout=sink,
            stderr=subprocess.STDOUT,
            env=clean_env(),
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        try:
            target = cloud.app_dir / "diary" / "週記.txt"
            wait_until(target.exists, timeout=30, message="背景送件把排隊的檔案送到")
            assert target.read_text(encoding="utf-8") == "這週很忙"
            agent.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGTERM)
            assert agent.wait(timeout=15) == 0, "收到 Ctrl+Break 會正常結束"
        finally:
            if agent.poll() is None:
                agent.kill()
                agent.wait(timeout=15)
    assert "停止在背景送佇列" in output.read_text(encoding="utf-8", errors="replace")
