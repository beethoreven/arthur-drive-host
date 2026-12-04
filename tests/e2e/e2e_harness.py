"""端對端測試的工具：用指令起真的服務行程，在 client 與服務之間放一個會故意出錯的轉送站。"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TypeVar

import pytest

from arthur_drive_host.db import Database
from arthur_drive_host.home import Home
from arthur_drive_host.settings import Settings

log = logging.getLogger(__name__)

APP = "e2e"
"""每一套臨時的阿舍雲裡都有一個叫這個名字的程式，根資料夾是 apps/e2e。"""

STALL_TIMEOUT = 3.0
"""測試用的 client 太久沒有進度就放棄的秒數（正式的是 30 秒，測試等不了那麼久）。"""

STARTUP_TIMEOUT = 60.0
"""服務要在這麼多秒內印出埠號。第一次啟動時防毒軟體可能會先掃過 Python 與套件，給寬一點。"""

STOP_TIMEOUT = 15.0
PORT_LINE = "ARTHUR_DRIVE_PRIVATE_PORT="
STATE_LINE = "ARTHUR_DRIVE_STATE="
RECORD_LIMIT = 4 * 1024 * 1024

T = TypeVar("T")


AMBIENT_ENCODING = ("PYTHONIOENCODING", "PYTHONUTF8", "PYTHONLEGACYWINDOWSSTDIO")
"""改變 Python 輸出編碼的環境變數。開發的電腦常設了這些，使用者的電腦通常沒有。"""


def clean_env() -> dict[str, str]:
    """子行程的環境變數：拿掉 ARTHUR_DRIVE 開頭的，免得讀到這台電腦上真正的設定；也拿掉改變輸出編碼的，
    讓兩個命令列在系統預設的編碼下跑（繁體中文的 Windows 是 cp950，印不出「众」這類字），跟剛裝好的電腦一樣。"""
    return {
        name: value
        for name, value in os.environ.items()
        if not name.upper().startswith("ARTHUR_DRIVE") and name.upper() not in AMBIENT_ENCODING
    }


HOST_EXE = os.environ.get("ARTHUR_DRIVE_TEST_HOST_EXE") or None
"""設了的話，服務改用這個打包好的執行檔跑（dist\\arthur-drive-host\\arthur-drive-host.exe），驗證打包的結果；
沒設的話用原始碼（python -m arthur_drive_host）。client 一律用原始碼。"""


def host_command(*args: str) -> list[str]:
    """執行服務的命令列：arthur-drive-host args。"""
    return [HOST_EXE, *args] if HOST_EXE else [sys.executable, "-m", "arthur_drive_host", *args]


def run_host(*args: str, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    """執行服務的指令，收下輸出（UTF-8）。"""
    return _run(host_command(*args), timeout)


def run_python(*args: str, timeout: float = 120.0) -> subprocess.CompletedProcess[str]:
    """用跑測試的同一個 Python 執行指令，收下輸出（UTF-8）。"""
    return _run([sys.executable, *args], timeout)


def _run(command: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=clean_env(),
        timeout=timeout,
        check=False,
    )


def press_ctrl_c(command: list[str], *, ready: str, log_path: Path) -> dict[str, float | int | None]:
    """在新的、隱藏的主控台裡執行 command，看到 ready 這段文字就送 Ctrl+C，跟在命令列視窗按下 Ctrl+C 一樣。

    回傳 {"exit_code": 結束代碼, "seconds": 按下 Ctrl+C 到結束的秒數}；command 的輸出寫在 log_path。
    做法見 console_ctrl_c.py。只在 Windows 上用。
    """
    startupinfo = subprocess.STARTUPINFO()  # type: ignore[attr-defined]
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # type: ignore[attr-defined]
    startupinfo.wShowWindow = 0  # SW_HIDE：不跳出視窗
    result = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("console_ctrl_c.py")), ready, str(log_path), *command],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=clean_env(),
        timeout=120,
        creationflags=subprocess.CREATE_NEW_CONSOLE,  # type: ignore[attr-defined]
        startupinfo=startupinfo,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def wait_until(predicate: Callable[[], T], *, timeout: float = 10.0, message: str) -> T:
    """每 0.05 秒看一次，成立就回傳它的值；時間到還不成立就讓測試失敗。"""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            pytest.fail(f"等了 {timeout:g} 秒還沒有：{message}", pytrace=False)
        time.sleep(0.05)


# ---------------------------------------------------------------- 服務行程


def _read_lines(stream: IO[bytes], lines: queue.Queue[str | None]) -> None:
    try:
        for raw in stream:
            lines.put(raw.decode("utf-8", "replace").strip())
    finally:
        lines.put(None)


class ServiceProcess:
    """用指令啟動的阿舍雲服務，跟在命令列執行 arthur-drive-host serve 一樣。"""

    def __init__(self, home: Path, log_path: Path) -> None:
        self.home = home
        self.log_path = log_path
        self.port = 0
        self.started_at: dt.datetime | None = None
        self.proc: subprocess.Popen[bytes] | None = None
        self._log_file: IO[bytes] | None = None

    def start(self) -> int:
        """啟動並等它印出埠號。第一次由系統挑埠號，之後沿用同一個，client 的網址不用改。"""
        assert self.proc is None, "服務已經在跑了"
        deadline = time.monotonic() + STARTUP_TIMEOUT
        retry_until = time.monotonic() + 10
        while True:
            self.started_at = dt.datetime.now(dt.timezone.utc)
            port = self._read_port(self._launch(), deadline)
            if port is not None:
                self.port = port
                log.info("服務已啟動：127.0.0.1:%d", port)
                return port
            # 行程自己結束了。剛停掉的服務有時還佔著埠號一下子，等一下再試。
            if self.port == 0 or time.monotonic() >= retry_until:
                pytest.fail(f"服務啟動失敗：\n{self.log_tail()}", pytrace=False)
            time.sleep(0.5)

    def stop(self) -> bool:
        """正常停止（跟在命令列按 Ctrl+Break 一樣），讓服務收尾。回傳是不是正常停下來的。"""
        if self.proc is None:
            return True
        graceful = True
        try:
            if os.name == "nt":
                self.proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                self.proc.terminate()
            self.proc.wait(timeout=STOP_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("服務沒有正常停止（%s），直接結束它", exc)
            self.proc.kill()
            graceful = False
        self._reap()
        log.info("服務已停止")
        return graceful

    def wait_exit(self, timeout: float = STOP_TIMEOUT) -> int:
        """等服務自己結束（例如收到管理入口的停止要求），回傳結束代碼。"""
        assert self.proc is not None, "服務沒有在跑"
        code = self.proc.wait(timeout=timeout)
        self._reap()
        return code

    def kill(self) -> None:
        """直接砍掉，不讓它收尾（當機、斷電的情形）。"""
        if self.proc is None:
            return
        self.proc.kill()
        self._reap()
        log.info("服務被砍掉了")

    def log_tail(self, count: int = 40) -> str:
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return "（沒有服務的輸出）"
        return "\n".join(text.splitlines()[-count:])

    def _launch(self) -> queue.Queue[str | None]:
        command = host_command("--home", str(self.home), "serve", "--port", str(self.port), "--public-port", "0", "--no-power-management")
        self._log_file = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=self._log_file,
            env=clean_env(),
            # 自己一個行程群組：Ctrl+Break 只送給它，不會送到跑測試的這個行程。
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        lines: queue.Queue[str | None] = queue.Queue()
        assert self.proc.stdout is not None
        threading.Thread(target=_read_lines, args=(self.proc.stdout, lines), daemon=True).start()
        return lines

    def _read_port(self, lines: queue.Queue[str | None], deadline: float) -> int | None:
        """回傳埠號；行程自己結束了回傳 None。"""
        while True:
            try:
                line = lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                self.kill()
                pytest.fail(f"服務 {STARTUP_TIMEOUT:g} 秒內沒有印出埠號：\n{self.log_tail()}", pytrace=False)
            if line is None:
                self._reap()
                return None
            if line.startswith(STATE_LINE) and line != f"{STATE_LINE}running":
                # 只開了管理入口（例如剛停掉的服務還佔著私人入口的埠號）：停掉，交給呼叫的一方決定要不要再試。
                self.stop()
                return None
            if line.startswith(PORT_LINE):
                return int(line[len(PORT_LINE) :])

    def _reap(self) -> None:
        assert self.proc is not None
        self.proc.wait(timeout=STOP_TIMEOUT)
        if self.proc.stdout is not None:
            self.proc.stdout.close()
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None
        self.proc = None


# ---------------------------------------------------------------- 故障轉送站


def _close(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


class _Link:
    """一條轉送中的連線（client 那一端＋服務那一端）。任一邊斷了，兩邊一起關。"""

    def __init__(self, client: socket.socket, server: socket.socket) -> None:
        self.client = client
        self.server = server
        self._lock = threading.Lock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        _close(self.client)
        _close(self.server)


class FaultProxy:
    """client 與服務之間的 TCP 轉送站，可以故意製造故障：

    - cut_download(after)：服務傳給 client 的資料，從現在起再轉送 after bytes 就切斷那條連線（只切一次）。
    - cut_upload(after)：client 傳給服務的資料，同上。
    - throttle = (每次幾 bytes, 停幾秒)：client 傳給服務的資料慢慢送。
    - black_hole = True：接受連線，但什麼都不轉送、也不回應（像睡到一半的網路）。
    - 服務不在時，接受連線後馬上關掉。
    """

    def __init__(self, target_port: int) -> None:
        self.target_port = target_port
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port: int = self.listener.getsockname()[1]
        self.black_hole = False
        self.throttle: tuple[int, float] | None = None
        self.connections = 0
        self.cuts = 0
        self._upstream = bytearray()
        self._budget: dict[str, int | None] = {"up": None, "down": None}
        self._lock = threading.Lock()
        self._sockets: list[socket.socket] = []
        threading.Thread(target=self._accept, name="proxy-accept", daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def upstream(self) -> bytes:
        """client 送給服務的資料（最多前 4 MB，從上次 forget_traffic 算起）。"""
        with self._lock:
            return bytes(self._upstream)

    def forget_traffic(self) -> None:
        with self._lock:
            self._upstream.clear()

    def cut_download(self, *, after: int) -> None:
        with self._lock:
            self._budget["down"] = after

    def cut_upload(self, *, after: int) -> None:
        with self._lock:
            self._budget["up"] = after

    def close(self) -> None:
        _close(self.listener)
        with self._lock:
            sockets = list(self._sockets)
        for sock in sockets:
            _close(sock)

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            with self._lock:
                self.connections += 1
                self._sockets.append(client)
            if not self.black_hole:
                threading.Thread(target=self._connect, args=(client,), daemon=True).start()

    def _connect(self, client: socket.socket) -> None:
        try:
            server = socket.create_connection(("127.0.0.1", self.target_port), timeout=5)
        except OSError:
            _close(client)  # 服務不在：client 看到的是連線被關掉
            return
        server.settimeout(None)
        with self._lock:
            self._sockets.append(server)
        link = _Link(client, server)
        threading.Thread(target=self._pump, args=(link, client, server, "up"), daemon=True).start()
        threading.Thread(target=self._pump, args=(link, server, client, "down"), daemon=True).start()

    def _pump(self, link: _Link, source: socket.socket, sink: socket.socket, direction: str) -> None:
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    return
                keep, cut = self._take(direction, len(data))
                data = data[:keep]
                if direction == "up":
                    self._record(data)
                    self._send_slowly(sink, data)
                else:
                    sink.sendall(data)
                if cut:
                    with self._lock:
                        self.cuts += 1
                    log.info("轉送站切斷了一條連線（%s）", "上傳" if direction == "up" else "下載")
                    return
        except OSError:
            return
        finally:
            link.close()

    def _send_slowly(self, sink: socket.socket, data: bytes) -> None:
        throttle = self.throttle
        if throttle is None:
            sink.sendall(data)
            return
        step, pause = throttle
        for start in range(0, len(data), step):
            sink.sendall(data[start : start + step])
            time.sleep(pause)

    def _take(self, direction: str, size: int) -> tuple[int, bool]:
        """這一段資料可以轉送多少，以及送完要不要切斷。"""
        with self._lock:
            budget = self._budget[direction]
            if budget is None:
                return size, False
            if size < budget:
                self._budget[direction] = budget - size
                return size, False
            self._budget[direction] = None
            return budget, True

    def _record(self, data: bytes) -> None:
        with self._lock:
            room = RECORD_LIMIT - len(self._upstream)
            if room > 0:
                self._upstream += data[:room]


# ---------------------------------------------------------------- 一套臨時的阿舍雲


@dataclass
class Cloud:
    """臨時的設定資料夾與雲端資料夾、一個叫 e2e 的程式與它的金鑰、服務行程。"""

    home: Path
    data: Path
    key_file: Path
    service: ServiceProcess

    @property
    def key(self) -> str:
        return self.key_file.read_text(encoding="utf-8").strip()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.service.port}"

    @property
    def app_dir(self) -> Path:
        return self.data / "apps" / APP

    @property
    def tmp_dir(self) -> Path:
        return self.data / ".arthur-drive" / "tmp"

    @property
    def trash_dir(self) -> Path:
        return self.data / ".arthur-drive" / "trash"

    def host(self, *args: str) -> subprocess.CompletedProcess[str]:
        """執行服務的管理指令（arthur-drive-host --home … args），要成功。"""
        result = run_host("--home", str(self.home), *args)
        assert result.returncode == 0, f"arthur-drive-host {' '.join(args)} 失敗：\n{result.stdout}{result.stderr}"
        return result

    @contextlib.contextmanager
    def settings(self) -> Iterator[Settings]:
        """直接讀寫服務的設定與用量：跟管理指令一樣，開同一個資料庫。"""
        db = Database(Home(self.home).db_path)
        try:
            yield Settings(db)
        finally:
            db.close()

    def wait_for_scan(self) -> None:
        """等服務啟動時的用量重新計算做完。它會覆蓋掉在那之前改的用量。"""
        started = self.service.started_at
        assert started is not None, "服務還沒啟動過"

        def scanned() -> bool:
            with self.settings() as settings:
                at = settings.usage_scanned_at
            return at is not None and at >= started

        wait_until(scanned, timeout=30, message="服務啟動時的用量重新計算")

    def tmp_files(self) -> list[Path]:
        return sorted(self.tmp_dir.iterdir())

    def trash_contents(self, name: str) -> list[bytes]:
        """垃圾桶裡叫這個名字的檔案內容（排序過）。"""
        return sorted(path.read_bytes() for path in self.trash_dir.glob(f"*/{name}"))
