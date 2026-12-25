"""阿舍雲服務的指令：啟動服務，以及在命令列做管理工作。

管理工作都經過執行中服務的管理入口（跟阿舍雲管理用同一組 API），所以服務要先啟動；
指令從設定資料夾裡的 runtime.json 找到管理入口的埠號與權杖。服務沒在執行時只有三個例外：
setup 直接記下雲端資料夾（第一次設定）、status 直接讀資料庫（唯讀）、doctor 只檢查 Tailscale。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import os
import signal
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence

from arthur_drive_host import __version__
from arthur_drive_host.awake import REASON_NAMES, format_local
from arthur_drive_host.core import rules
from arthur_drive_host.home import Home
from arthur_drive_host.logs import configure_stdio, setup_logging
from arthur_drive_host.timeutil import from_iso, to_iso, utcnow

log = logging.getLogger("arthur_drive_host")

EXIT_ERROR = 1
EXIT_ALREADY_RUNNING = 3
"""serve：同一個設定資料夾已經有服務在執行。阿舍雲管理靠這個結束代碼分辨。"""

ADMIN_TOKEN_ENV = "ARTHUR_DRIVE_ADMIN_TOKEN"
"""阿舍雲管理用這個環境變數把管理入口的權杖交給服務（服務讀了就從環境變數裡拿掉）。"""

LONG_TIMEOUT = 600.0
"""重新計算用量、檢查 Tailscale 這類可能要跑一陣子的請求。"""


class CliError(Exception):
    """可以直接告訴使用者的錯誤。"""

    def __init__(self, message: str, exit_code: int = EXIT_ERROR) -> None:
        super().__init__(message)
        self.exit_code = exit_code


# ---------------------------------------------------------------- 管理入口的用戶端


class AdminClient:
    """經過管理入口操作執行中的服務。"""

    def __init__(self, port: int, token: str) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self._token = token
        # 不經過代理伺服器：系統的代理設定不一定會略過 127.0.0.1。
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    @classmethod
    def find(cls, home: Home) -> AdminClient | None:
        """找執行中的服務：讀 runtime.json，再問一次管理入口確認它還在。沒在執行回 None。"""
        try:
            with open(home.runtime_path, encoding="utf-8") as handle:
                info = json.load(handle)
            client = cls(int(info["admin_port"]), str(info["token"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None
        try:
            reply = client.call("GET", "/admin/v1/ping", timeout=5)
        except CliError:
            return None  # 例如服務當掉留下了舊的 runtime.json
        return client if reply.get("service") == "arthur-drive" else None

    def call(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        query: dict[str, object] | None = None,
        timeout: float = 30.0,
    ) -> dict:
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode({key: value for key, value in query.items() if value is not None})
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self._token}", "User-Agent": f"arthur-drive-host-cli/{__version__}"},
        )
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self._opener.open(request, timeout=timeout) as reply:
                return json.loads(reply.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as exc:
            try:
                message = json.loads(exc.read().decode("utf-8")).get("message")
            except (ValueError, OSError, AttributeError):
                message = None
            raise CliError(message or f"服務回應 HTTP {exc.code}") from None
        except (OSError, ValueError) as exc:
            raise CliError(f"連不到服務的管理入口：{exc}") from None


class Context:
    def __init__(self, home: Home) -> None:
        self.home = home
        self._client: AdminClient | None = None
        self._looked = False

    def running(self) -> AdminClient | None:
        if not self._looked:
            self._client = AdminClient.find(self.home)
            self._looked = True
        return self._client

    def admin(self) -> AdminClient:
        client = self.running()
        if client is None:
            raise CliError("阿舍雲服務沒有在執行：先打開阿舍雲管理，或執行 arthur-drive-host serve")
        return client


# ---------------------------------------------------------------- 輸出


def local_text(iso: str | None) -> str:
    return format_local(from_iso(iso)) if iso else "—"


def print_table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> None:
    texts = [[str(cell) for cell in row] for row in rows]
    widths = [max([_width(header)] + [_width(row[index]) for row in texts]) for index, header in enumerate(headers)]
    print("  ".join(_pad(header, widths[index]) for index, header in enumerate(headers)).rstrip())
    for row in texts:
        print("  ".join(_pad(cell, widths[index]) for index, cell in enumerate(row)).rstrip())


def _width(text: str) -> int:
    # 中文字在終端機裡佔兩格。
    return sum(2 if ord(char) > 0x2E7F else 1 for char in text)


def _pad(text: str, width: int) -> str:
    return text + " " * (width - _width(text))


def windows_text(windows: Sequence[dict[str, str]]) -> str:
    return "、".join(f"{window['start']}–{window['end']}" for window in windows)


def print_awake(awake: dict) -> None:
    """清醒時段與現在的判斷（awake_report 的內容）。"""
    print(f"清醒時段：{windows_text(awake['windows']) or '（沒有，不會自動叫醒電腦）'}")
    if awake["hold"]:
        reasons = "、".join(REASON_NAMES.get(reason, reason) for reason in awake["reasons"])
        print(f"現在：撐住不睡（{reasons}）")
    else:
        print("現在：放手，電腦照平常的設定睡眠")
    if awake.get("current_window_end"):
        print(f"  目前的時段到 {local_text(awake['current_window_end'])}")
    now = to_iso(utcnow()) or ""
    if awake.get("keep_awake_until") and awake["keep_awake_until"] > now:
        print(f"  保持清醒到 {local_text(awake['keep_awake_until'])}")
    if awake.get("skip_until") and awake["skip_until"] > now:
        print(f"  已按「現在可以睡了」，到 {local_text(awake['skip_until'])} 前不因時段撐住")
    if awake.get("next_wake"):
        print(f"  下一次叫醒電腦：{local_text(awake['next_wake'])}")
    else:
        print("  不會自動叫醒電腦")
    if awake.get("wake_supported") is False:
        print("  ⚠ 這台電腦不支援用計時器從睡眠叫醒：時段開始時電腦要本來就醒著")


def print_usage(usage: dict) -> None:
    line = f"空間：已用 {rules.format_bytes(int(usage['used']))}，上限 {usage['quota_gb']} GB"
    scanned = usage.get("scanned_at")
    print(line + (f"（{local_text(scanned)} 重新計算過）" if scanned else "（還沒重新計算過）"))
    if usage["over_quota"]:
        print("  ⚠ 已超過上限：經過阿舍雲的上傳會被拒絕；直接放進資料夾的不受影響，也不會自動刪任何東西")
    if "trash_count" in usage:
        print(f"垃圾桶：{usage['trash_count']} 項，共 {rules.format_bytes(int(usage['trash_size']))}（含在用量裡）")


def write_key(key: str, key_file: str | None) -> None:
    if key_file:
        try:
            with open(key_file, "x", encoding="utf-8") as handle:
                handle.write(key + "\n")
        except FileExistsError:
            raise CliError(f"{key_file} 已經存在，不覆蓋；請指定新的檔案") from None
        print(f"金鑰已寫進 {key_file}（只有這一次拿得到，請妥善保存）")
    else:
        print("金鑰（只顯示這一次，請存進那個程式的設定）：")
        print(key)


def quoted(text: str) -> str:
    """放進網址路徑的一段（程式名稱、電子郵件、垃圾桶編號）。"""
    return urllib.parse.quote(text, safe="")


# ---------------------------------------------------------------- 啟動服務


def cmd_serve(ctx: Context, args: argparse.Namespace) -> None:
    from arthur_drive_host.service import Service

    home = ctx.home
    home.ensure()
    setup_logging(home.logs_dir)
    token = os.environ.pop(ADMIN_TOKEN_ENV, "") or None
    instance = None
    if os.name == "nt":
        from arthur_drive_host import winapi

        instance = winapi.NamedMutex.acquire(home.mutex_name)
        if instance is None:
            raise CliError("阿舍雲服務已經在執行了（同一個設定資料夾只能有一個服務）", EXIT_ALREADY_RUNNING)
    try:
        try:
            service = Service(home, manage_power=not args.no_power_management, admin_token=token)
        except (ValueError, RuntimeError) as exc:
            raise CliError(str(exc)) from None

        def request_stop(*_args: object) -> None:
            service.stop_requested.set()

        # 先接好停止的訊號，才印出埠號：看到埠號的一方（例如阿舍雲管理）可能馬上就要它停，
        # 這時還用預設的處理方式，行程會被直接結束，來不及收尾。
        for name in ("SIGTERM", "SIGBREAK"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), request_stop)
        log.info("阿舍雲服務 %s 啟動中，設定資料夾：%s", __version__, home.path)
        try:
            ports = service.start(admin_port=args.admin_port, private_port=args.port, public_port=args.public_port)
        except OSError as exc:
            raise CliError(str(exc)) from None
        print_lock = threading.Lock()

        def announce_state() -> None:
            # 狀態行之後可能再印：第一次設定完成（或失敗）時，阿舍雲管理照最新的一行更新。
            with print_lock:
                print(f"ARTHUR_DRIVE_STATE={service.state}", flush=True)
                current = service.ports()
                if current["private"] is not None:
                    print(f"ARTHUR_DRIVE_PRIVATE_PORT={current['private']}", flush=True)
                    print(f"ARTHUR_DRIVE_PUBLIC_PORT={current['public']}", flush=True)

        try:
            # 阿舍雲管理讀這幾行（格式要兩邊一起改）。管理入口的埠號一定最先印。
            # 先登記再印：印出埠號之後送來的 setup 一定會通知到（最多多印一次相同的狀態）。
            service.state_listeners.append(announce_state)
            with print_lock:
                print(f"ARTHUR_DRIVE_ADMIN_PORT={ports['admin']}", flush=True)
            announce_state()
            _log_started(service)
            log.info("按 Ctrl+C 停止服務")
            # 每秒醒來一次：Windows 上主執行緒等待中收不到 Ctrl+C（CPython gh-74157），醒來時才處理得到。
            while not service.stop_requested.wait(1.0):
                pass
            log.info("收到停止的要求")
        except KeyboardInterrupt:
            log.info("收到 Ctrl+C")
        finally:
            service.stop()
    finally:
        if instance is not None:
            instance.close()


def _log_started(service) -> None:
    from arthur_drive_host.tailscale import funnel_command, serve_command

    if service.state == "setup_required":
        log.info("還沒設定雲端資料夾：在阿舍雲管理裡選一個，或執行 arthur-drive-host setup --data <資料夾>")
        return
    if service.state == "problem":
        log.error("只開了管理入口：%s", service.setup_problem)
        return
    log.info("雲端資料夾：%s", service.root.path)
    log.info("私人入口：http://127.0.0.1:%d；開給你的其他裝置：%s", service.private_port, serve_command(service.private_port))
    log.info(
        "公開入口：http://127.0.0.1:%d（%s）；開到網際網路：%s",
        service.public_port,
        "開啟" if service.settings.public_enabled else "關閉中",
        funnel_command(service.public_port),
    )


# ---------------------------------------------------------------- 第一次設定與狀態


def cmd_setup(ctx: Context, args: argparse.Namespace) -> None:
    folder = os.path.abspath(args.data)
    client = ctx.running()
    if client is not None:
        if args.port is not None:
            client.call("PATCH", "/admin/v1/settings", {"private_port": args.port})
        result = client.call("POST", "/admin/v1/setup", {"data_root": folder}, timeout=LONG_TIMEOUT)
        print(f"雲端資料夾：{result['data_root']}")
        print(f"服務已開始：私人入口 127.0.0.1:{result['ports']['private']}，公開入口 127.0.0.1:{result['ports']['public']}")
        return

    from arthur_drive_host.backup import Backups
    from arthur_drive_host.db import Database
    from arthur_drive_host.service import SetupRequired, configure_data_root
    from arthur_drive_host.settings import Settings

    ctx.home.ensure()
    db = Database(ctx.home.db_path)
    try:
        settings = Settings(db)
        try:
            root = configure_data_root(settings, folder, create=True)
        except SetupRequired as exc:
            raise CliError(str(exc)) from None
        if args.port is not None:
            settings.private_port = args.port
        Backups(os.path.join(ctx.home.path, "backups"), db).save(dt.datetime.now().astimezone().date())
        print(f"雲端資料夾：{root.path}")
        print(f"私人入口：127.0.0.1:{settings.private_port}")
    finally:
        db.close()
    print()
    print("接下來：")
    print("  arthur-drive-host serve                 啟動服務")
    print("  arthur-drive-host app add <程式名稱>    建立程式與金鑰（服務啟動後）")


def cmd_status(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.running()
    if client is None:
        _status_offline(ctx.home)
        return
    info = client.call("GET", "/admin/v1/overview")
    state = {"running": "執行中", "setup_required": "等你設定雲端資料夾", "problem": "只開了管理入口"}[info["state"]]
    print(f"阿舍雲服務：{state}（版本 {info['version']}，從 {local_text(info['started_at'])} 開始）")
    if info.get("setup_problem"):
        print(f"  ⚠ {info['setup_problem']}")
    print(f"設定資料夾：{info['home']}")
    print(f"雲端資料夾：{info['data_root'] or '（還沒設定）'}")
    ports = info["ports"]
    if ports["private"] is not None:
        public = info["public"]
        print(f"私人入口：127.0.0.1:{ports['private']}")
        print(f"公開入口：127.0.0.1:{ports['public']}（{'開啟' if public['enabled'] else '關閉中'}）")
    if "usage" in info:
        print_usage(info["usage"])
    print_awake(info["awake"])
    apps = client.call("GET", "/admin/v1/apps")["apps"]
    _print_app_summary(apps)
    counts = info["counts"]
    if "shares" in counts:
        print(f"分享：{counts['shares']} 筆使用中" + (f"、{counts['shares_disabled']} 筆已停用" if counts["shares_disabled"] else ""))
        print(f"連結：{counts['links']} 條可以用")


def _status_offline(home: Home) -> None:
    from arthur_drive_host.authz import Apps
    from arthur_drive_host.awake import awake_report
    from arthur_drive_host.db import Database
    from arthur_drive_host.settings import Settings

    print("阿舍雲服務：沒有在執行")
    print(f"設定資料夾：{home.path}")
    home.ensure()
    db = Database(home.db_path)
    try:
        settings = Settings(db)
        print(f"雲端資料夾：{settings.data_root or '（還沒設定，先執行 setup）'}")
        print(f"私人入口：127.0.0.1:{settings.private_port}")
        count, size = db.connection().execute("SELECT COUNT(*), COALESCE(SUM(size), 0) FROM trash").fetchone()
        print_usage(
            {
                "used": settings.usage_bytes,
                "quota_gb": settings.quota_gb,
                "over_quota": settings.usage_bytes > settings.quota_bytes,
                "scanned_at": to_iso(settings.usage_scanned_at),
                "trash_count": count,
                "trash_size": size,
            }
        )
        print_awake(awake_report(settings, now=utcnow()))
        _print_app_summary([app.to_dict() for app in Apps(db).list()])
    finally:
        db.close()


def _print_app_summary(apps: list[dict]) -> None:
    enabled = [str(app["name"]) for app in apps if app["enabled"]]
    print(f"程式：{len(apps)} 個" + (f"（使用中：{'、'.join(enabled)}）" if enabled else ""))


# ---------------------------------------------------------------- 管理工作（經過管理入口）


def cmd_app(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.admin()
    if args.app_command == "add":
        body: dict[str, object] = {"name": args.name}
        if args.root is not None:
            body["root"] = args.root
        result = client.call("POST", "/admin/v1/apps", body)
        app = result["app"]
        print(f"已建立程式「{app['name']}」，可讀寫的資料夾：{app['root'] or '（整個雲端資料夾）'}")
        write_key(result["key"], args.key_file)
    elif args.app_command == "list":
        apps = client.call("GET", "/admin/v1/apps")["apps"]
        if not apps:
            print("還沒有程式。用 arthur-drive-host app add <名稱> 建立。")
            return
        rows = [
            (
                app["name"],
                app["root"] or "/",
                app["key_hint"] + "…",
                "使用中" if app["enabled"] else "已停用",
                "允許" if app.get("public") else "不允許",
                app_space(app),
                local_text(app["last_seen_at"]),
                app["last_client"] or "—",
            )
            for app in apps
        ]
        print_table(["名稱", "資料夾", "金鑰開頭", "狀態", "從網際網路連", "空間", "最後上線", "用戶端"], rows)
    elif args.app_command in ("disable", "enable"):
        app = client.call("POST", f"/admin/v1/apps/{quoted(args.name)}/{args.app_command}")["app"]
        print(f"「{app['name']}」{'已啟用' if app['enabled'] else '已停用，它的下一個請求就會被拒絕'}")
    elif args.app_command == "public-on":
        body = {} if args.quota_gb is None else {"quota_bytes": int(args.quota_gb * rules.GB)}
        app = client.call("POST", f"/admin/v1/apps/{quoted(args.name)}/public-on", body)["app"]
        print(
            f"「{app['name']}」可以從網際網路（公開入口）連了，最多用 {rules.format_bytes(app['quota_bytes'])}；"
            "公開入口本身也要打開才連得到。"
        )
    elif args.app_command == "public-off":
        app = client.call("POST", f"/admin/v1/apps/{quoted(args.name)}/public-off")["app"]
        print(f"「{app['name']}」只能從私人入口連，從公開入口來的下一個請求就會被拒絕。")
    elif args.app_command == "quota":
        body = {"quota_bytes": None if args.none else int(args.gigabytes * rules.GB)}
        app = client.call("PUT", f"/admin/v1/apps/{quoted(args.name)}/quota", body)["app"]
        print(f"「{app['name']}」的空間：{app_space(app)}")
    elif args.app_command == "rotate-key":
        result = client.call("POST", f"/admin/v1/apps/{quoted(args.name)}/rotate-key")
        print(f"已替「{result['app']['name']}」換了新金鑰，舊的立刻失效。")
        write_key(result["key"], args.key_file)
    elif args.app_command == "remove":
        if not args.yes:
            raise CliError(f"會刪掉「{args.name}」的設定與金鑰（它存過的檔案不動）；確定的話加上 --yes")
        app = client.call("DELETE", f"/admin/v1/apps/{quoted(args.name)}")["app"]
        print(f"已刪除「{app['name']}」。它存過的檔案還在 {app['root'] or '雲端資料夾'}。")


def app_space(app: dict) -> str:
    """程式的空間：用了多少／上限，或不設上限。"""
    if app.get("quota_bytes") is None:
        return "不設上限"
    return f"{rules.format_bytes(app.get('used_bytes') or 0)} / {rules.format_bytes(app['quota_bytes'])}"


def cmd_quota(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.admin()
    if args.gigabytes is not None:
        client.call("PATCH", "/admin/v1/settings", {"quota_gb": args.gigabytes})
    settings = client.call("GET", "/admin/v1/settings")
    quota, limit = settings["values"]["quota_gb"], settings["limits"]["quota_gb"]
    if args.gigabytes is not None:
        print(f"空間上限改成 {quota} GB。")
    print(f"上限 {quota} GB（可設 {limit['min']}–{limit['max']}，預設 {limit['default']}）")
    info = client.call("GET", "/admin/v1/overview")
    if "usage" in info:
        usage = info["usage"]
        print(f"已用 {rules.format_bytes(int(usage['used']))}" + ("，已超過上限" if usage["over_quota"] else ""))


SETTING_HELP = {
    "data_root": "雲端資料夾（改了要重新啟動服務）",
    "owner_email": "你的 Google 帳號（用它登入網頁的人看得到全部檔案）",
    "google_client_id": "Google 用戶端 ID（…apps.googleusercontent.com）",
    "web_url": "網頁的網址（例如 https://<帳號>.github.io/arthur-drive-web/）",
    "web_origins": "另外允許的網頁來源，用逗號分開（例如本機測試的 http://localhost:8000）",
    "app_client_ids": "App（阿舍雲端硬碟）用的 Google 用戶端 ID，用逗號分開（Windows、Mac 版的桌面用戶端）",
    "public_enabled": "公開入口的總開關：on 或 off",
}


def cmd_settings(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.admin()
    if args.settings_command == "set":
        name, raw = args.name, args.value
        value: object
        if name == "public_enabled":
            if raw.lower() not in ("on", "off", "true", "false"):
                raise CliError("public_enabled 要是 on 或 off")
            value = raw.lower() in ("on", "true")
        elif name in ("web_origins", "app_client_ids"):
            value = [item.strip() for item in raw.split(",") if item.strip()]
        elif name in rules.SETTING_LIMITS:
            value = raw
        elif name in SETTING_HELP:
            value = raw if raw not in ("", "-") else None
        else:
            raise CliError(f"不認得的設定：{name}（可以設的：{'、'.join(list(rules.SETTING_LIMITS) + list(SETTING_HELP))}）")
        result = client.call("PATCH", "/admin/v1/settings", {name: value})
        print(f"已改好 {name}。")
        if result["restart_required"]:
            print("要重新啟動服務才會生效。")
        for note in result.get("notes", []):
            print(f"注意：{note}")
        return
    info = client.call("GET", "/admin/v1/settings")
    values, limits = info["values"], info["limits"]
    rows = []
    for name, limit in limits.items():
        rows.append((name, values[name], f"{limit['label']}（{limit['min']}–{limit['max']}，預設 {limit['default']}）"))
    for name, text in SETTING_HELP.items():
        value = values.get(name)
        if isinstance(value, bool):
            value = "on" if value else "off"
        elif isinstance(value, list):
            value = ", ".join(value) or "—"
        rows.append((name, value if value not in (None, "") else "—", text))
    print_table(["名稱", "目前的值", "說明"], rows)


def cmd_schedule(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.admin()
    if args.none and args.windows:
        raise CliError("--none 不能跟時段一起用")
    if args.none or args.windows:
        awake = client.call("PUT", "/admin/v1/schedule", {"windows": [] if args.none else list(args.windows)})
        print(f"清醒時段改成：{windows_text(awake['windows']) or '（沒有）'}，馬上生效。")
    else:
        awake = client.call("GET", "/admin/v1/awake")
    print_awake(awake)


def cmd_awake(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.admin()
    if args.awake_command == "until":
        awake = client.call("POST", "/admin/v1/awake", {"action": "until", "time": args.time})
        print(f"保持清醒到 {local_text(awake['keep_awake_until'])}。")
    elif args.awake_command == "sleep-now":
        awake = client.call("POST", "/admin/v1/awake", {"action": "sleep_now"})
        if awake["skip_until"]:
            print(f"這一段時段（到 {local_text(awake['skip_until'])}）不再撐住，電腦會照平常的設定睡眠。")
        else:
            print("現在不在清醒時段內，已取消手動延長。")
    else:
        awake = client.call("POST", "/admin/v1/awake", {"action": "clear"})
        print("已取消「保持清醒」與「現在可以睡了」，回到照時段。")
    print_awake(awake)


TRASH_REASONS = {"delete": "刪除", "overwrite": "被覆蓋"}


def cmd_trash(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.admin()
    if args.trash_command == "list":
        info = client.call("GET", "/admin/v1/trash")
        items = info["items"]
        if not items:
            print("垃圾桶是空的。")
            return
        rows = [
            (
                item["id"],
                local_text(item["deleted_at"]),
                TRASH_REASONS.get(item["reason"], item["reason"]),
                item["deleted_by"],
                rules.format_bytes(int(item["size"])),
                item["original_path"],
            )
            for item in items
        ]
        print_table(["編號", "時間", "原因", "誰", "大小", "原本的位置"], rows)
        days = info["retention_days"]
        print(f"保留 {days} 天後自動清掉。" if days else "不會自動清掉（要清的話用 trash empty）。")
    elif args.trash_command == "restore":
        body = {"to": args.to} if args.to else {}
        result = client.call("POST", f"/admin/v1/trash/{quoted(args.id)}/restore", body)
        print(f"已救回到 {result['path']}")
    elif args.trash_command == "empty":
        if not args.yes:
            items = client.call("GET", "/admin/v1/trash")["items"]
            total = sum(int(item["size"]) for item in items)
            raise CliError(
                f"會永久刪除垃圾桶裡的 {len(items)} 項（共 {rules.format_bytes(total)}），無法復原；確定的話加上 --yes"
            )
        removed = client.call("POST", "/admin/v1/trash/empty", {}, timeout=LONG_TIMEOUT)["removed"]
        print(f"已永久刪除 {removed} 項。")


def cmd_usage(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.admin()
    if args.rescan:
        print("重新計算中（整個雲端資料夾掃一次）…", flush=True)
        usage = client.call("POST", "/admin/v1/usage/rescan", {}, timeout=LONG_TIMEOUT)
    else:
        info = client.call("GET", "/admin/v1/overview")
        if "usage" not in info:
            raise CliError(info.get("setup_problem") or "還沒設定雲端資料夾")
        usage = info["usage"]
    used = int(usage["used"])
    print(f"已用 {rules.format_bytes(used)}（{used:,} bytes），上限 {usage['quota_gb']} GB")
    print(f"重新計算的時間：{local_text(usage['scanned_at'])}")
    if usage["over_quota"]:
        print("已超過上限：經過阿舍雲的上傳會被拒絕，直到清出空間或調高上限。")


def cmd_share(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.admin()
    if args.share_command == "add":
        share = client.call("POST", "/admin/v1/shares", {"path": args.path, "email": args.email, "role": args.role})[
            "share"
        ]
        print(f"已把 {share['path']} 開給 {share['email']}（{rules.ROLE_NAMES[share['role']]}）。")
        if share.get("url"):
            print(f"請自己把網頁的網址傳給對方：{share['url']}")
        else:
            print("還沒設定網頁的網址（arthur-drive-host settings set web_url …）。")
    elif args.share_command == "list":
        shares = client.call("GET", "/admin/v1/shares")["shares"]
        if not shares:
            print("還沒有分享。")
            return
        rows = [
            (
                share["id"],
                share["path"],
                share["email"],
                rules.ROLE_NAMES.get(share["role"], share["role"]),
                "使用中" if share["active"] else f"已停用（{share['disabled_reason_text']}）",
            )
            for share in shares
        ]
        print_table(["編號", "項目", "給誰", "權限", "狀態"], rows)
    elif args.share_command == "remove":
        share = client.call("DELETE", f"/admin/v1/shares/{args.id}")["share"]
        print(f"已收回 {share['email']} 對 {share['path']} 的權限，對方下一個動作就會被拒絕。")


def cmd_link(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.admin()
    if args.link_command == "add":
        body: dict[str, object] = {"path": args.path, "expires_days": None if args.no_expiry else args.days}
        if args.signed_in or args.edit:
            body["access"] = rules.LINK_SIGNED_IN
        if args.edit:
            body.update(role=rules.EDITOR, quota_bytes=int(args.quota_mb * 1024**2))
        link = client.call("POST", "/admin/v1/links", body)["link"]
        kind = "不公開（要登入）" if link["access"] == rules.LINK_SIGNED_IN else "公開（不用登入）"
        print(f"已建立 {link['path']} 的{kind}連結（{'不會到期' if not link['expires_at'] else '到 ' + local_text(link['expires_at'])}）。")
        print(link["url"] or "還沒設定網頁的網址：設好之後用 link list 看連結。")
    elif args.link_command == "list":
        links = client.call("GET", "/admin/v1/links")["links"]
        if not links:
            print("還沒有連結。")
            return
        rows = [
            (
                link["id"],
                link["path"],
                "不公開" if link["access"] == rules.LINK_SIGNED_IN else "公開",
                local_text(link["expires_at"]) if link["expires_at"] else "不會到期",
                f"編輯（上限 {rules.format_bytes(link['quota_bytes'])}，已用 {rules.format_bytes(link['used_bytes'] or 0)}）"
                if link["role"] == rules.EDITOR
                else ("檢視（升級時從編輯降成檢視）" if link.get("downgraded") else "檢視"),
                local_text(link["last_opened_at"]),
                "可以用" if link["active"] else ("已到期" if link["expired"] else f"已停用（{link['disabled_reason_text'] or '手動'}）"),
                link["url"] or "—",
            )
            for link in links
        ]
        print_table(["編號", "項目", "種類", "到期", "權限", "最後打開", "狀態", "網址"], rows)
    elif args.link_command in ("disable", "enable"):
        link = client.call("POST", f"/admin/v1/links/{args.id}/{args.link_command}")["link"]
        print(f"{link['path']} 的連結{'已啟用' if link['active'] else '已停用'}。")
    elif args.link_command == "remove":
        client.call("DELETE", f"/admin/v1/links/{args.id}")
        print("已刪除這條連結。")


def cmd_events(ctx: Context, args: argparse.Namespace) -> None:
    query = {"limit": args.limit, "actor": args.actor, "action": args.action, "q": args.search}
    events = ctx.admin().call("GET", "/admin/v1/events", query=query)["events"]
    if not events:
        print("沒有符合的紀錄。")
        return
    rows = [
        (
            local_text(event["at"]),
            event["actor"],
            event["action"],
            event["path"] or "",
            json.dumps(event["detail"], ensure_ascii=False) if event["detail"] else "",
        )
        for event in events
    ]
    print_table(["時間", "誰", "動作", "位置", "細節"], rows)


def cmd_stop(ctx: Context, args: argparse.Namespace) -> None:
    ctx.admin().call("POST", "/admin/v1/shutdown", {})
    print("已要求服務停止。")


MARKS = {True: "✓", False: "✗", None: "!"}


def cmd_doctor(ctx: Context, args: argparse.Namespace) -> None:
    client = ctx.running()
    if client is not None:
        items = client.call("GET", "/admin/v1/checks", timeout=LONG_TIMEOUT)["items"]
        items.insert(0, {"name": "阿舍雲服務", "ok": True, "detail": "執行中", "fix": None})
    else:
        from arthur_drive_host.db import Database
        from arthur_drive_host.settings import Settings
        from arthur_drive_host.tailscale import run_checks

        ctx.home.ensure()
        db = Database(ctx.home.db_path)
        try:
            settings = Settings(db)
            ports = (settings.private_port, settings.public_port, settings.public_enabled)
        finally:
            db.close()
        items = [{"name": "阿舍雲服務", "ok": False, "detail": "沒有在執行", "fix": "打開阿舍雲管理，或執行 arthur-drive-host serve"}]
        for check in run_checks(ports[0], public_port=ports[1], public_enabled=ports[2]):
            items.append({"name": f"Tailscale：{check.name}", "ok": check.ok, "detail": check.detail, "fix": check.fix})
    for item in items:
        print(f"{MARKS[item['ok']]} {item['name']}：{item['detail']}")
        if item.get("fix") and item["ok"] is not True:
            print(f"    → {item['fix']}")
    if any(item["ok"] is False for item in items):
        raise CliError("有項目需要處理（見上方 ✗）")


# ---------------------------------------------------------------- 參數


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="arthur-drive-host", description="阿舍雲服務")
    parser.add_argument("--home", help="設定資料夾（預設 %%LocalAppData%%\\ArthurDrive）")
    parser.add_argument("--version", action="version", version=f"arthur-drive-host {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="指令")

    serve = commands.add_parser("serve", help="啟動服務（按 Ctrl+C 停止）")
    serve.add_argument("--port", type=int, help="這次私人入口用的埠號（0 由系統挑選；預設用設定的埠號）")
    serve.add_argument("--public-port", type=int, help="這次公開入口用的埠號（0 由系統挑選；預設用設定的埠號）")
    serve.add_argument("--admin-port", type=int, default=0, help="管理入口的埠號（預設由系統挑選）")
    serve.add_argument(
        "--no-power-management", action="store_true", help="不撐住、不叫醒電腦（測試，或不想讓服務管睡眠時用）"
    )
    serve.set_defaults(handler=cmd_serve)

    commands.add_parser("stop", help="停止執行中的服務").set_defaults(handler=cmd_stop)

    setup = commands.add_parser("setup", help="第一次設定：雲端資料夾的位置")
    setup.add_argument("--data", required=True, help="雲端資料夾（不存在會建立）")
    setup.add_argument("--port", type=int, help=f"私人入口的埠號（預設 {rules.DEFAULT_PRIVATE_PORT}）")
    setup.set_defaults(handler=cmd_setup)

    commands.add_parser("status", help="目前的狀態").set_defaults(handler=cmd_status)

    settings = commands.add_parser("settings", help="設定（網頁登入、公開入口、上限、埠號）")
    settings_commands = settings.add_subparsers(dest="settings_command", metavar="動作")
    settings_commands.add_parser("show", help="列出設定（不給動作時也是這個）")
    set_ = settings_commands.add_parser("set", help="改一項設定")
    set_.add_argument("name")
    set_.add_argument("value", help="清掉文字設定用 -")
    settings.set_defaults(handler=cmd_settings, settings_command="show")

    app = commands.add_parser("app", help="程式與金鑰")
    app_commands = app.add_subparsers(dest="app_command", required=True, metavar="動作")
    add = app_commands.add_parser("add", help="建立程式與金鑰（金鑰只顯示一次）")
    add.add_argument("name")
    add.add_argument("--root", help="可讀寫的資料夾（預設 apps/<名稱>；/ 代表整個雲端資料夾）")
    add.add_argument("--key-file", help="把金鑰寫進這個新檔案，不顯示在畫面上")
    app_commands.add_parser("list", help="列出程式")
    for action, text in (
        ("disable", "停用"),
        ("enable", "重新啟用"),
        ("public-off", "只允許私人入口"),
    ):
        app_commands.add_parser(action, help=text).add_argument("name")
    public_on = app_commands.add_parser("public-on", help="允許從網際網路（公開入口）連；一定要有空間上限")
    public_on.add_argument("name")
    public_on.add_argument("--quota-gb", type=float, help="它的資料夾最多用幾 GB（還沒設過上限時一定要給）")
    app_quota = app_commands.add_parser("quota", help="設程式的空間上限")
    app_quota.add_argument("name")
    app_quota_value = app_quota.add_mutually_exclusive_group(required=True)
    app_quota_value.add_argument("gigabytes", nargs="?", type=float, help="最多用幾 GB")
    app_quota_value.add_argument("--none", action="store_true", help="不設上限（允許從網際網路連的不能不設）")
    rotate = app_commands.add_parser("rotate-key", help="換新金鑰（舊的立刻失效）")
    rotate.add_argument("name")
    rotate.add_argument("--key-file", help="把金鑰寫進這個新檔案，不顯示在畫面上")
    remove = app_commands.add_parser("remove", help="刪掉程式的設定與金鑰（檔案不動）")
    remove.add_argument("name")
    remove.add_argument("--yes", action="store_true")
    app.set_defaults(handler=cmd_app)

    quota = commands.add_parser("quota", help="空間上限（GB）")
    low, high, _default = rules.SETTING_LIMITS["quota_gb"]
    quota.add_argument("gigabytes", nargs="?", help=f"新的上限，{low}–{high}")
    quota.set_defaults(handler=cmd_quota)

    schedule = commands.add_parser("schedule", help="清醒時段（本地時間）")
    schedule.add_argument("windows", nargs="*", help="例如 09:00-24:00；可以給好幾段")
    schedule.add_argument("--none", action="store_true", help="不設時段（不自動叫醒電腦）")
    schedule.set_defaults(handler=cmd_schedule)

    awake = commands.add_parser("awake", help="保持清醒到幾點、現在可以睡了")
    awake_commands = awake.add_subparsers(dest="awake_command", required=True, metavar="動作")
    awake_commands.add_parser("until", help="保持清醒到某個時間").add_argument("time", help="例如 02:00")
    awake_commands.add_parser("sleep-now", help="這一段時段不再撐住")
    awake_commands.add_parser("clear", help="取消手動設定，回到照時段")
    awake.set_defaults(handler=cmd_awake)

    trash = commands.add_parser("trash", help="垃圾桶")
    trash_commands = trash.add_subparsers(dest="trash_command", required=True, metavar="動作")
    trash_commands.add_parser("list", help="列出垃圾桶")
    restore = trash_commands.add_parser("restore", help="救回")
    restore.add_argument("id")
    restore.add_argument("--to", help="救回到別的位置（原本的位置已經有東西時用）")
    trash_commands.add_parser("empty", help="清空（永久刪除）").add_argument("--yes", action="store_true")
    trash.set_defaults(handler=cmd_trash)

    usage = commands.add_parser("usage", help="空間用量")
    usage.add_argument("--rescan", action="store_true", help="現在把整個雲端資料夾掃一次")
    usage.set_defaults(handler=cmd_usage)

    share = commands.add_parser("share", help="把檔案或資料夾開給別人（用 Google 帳號登入網頁）")
    share_commands = share.add_subparsers(dest="share_command", required=True, metavar="動作")
    share_add = share_commands.add_parser("add", help="開給某個 Google 帳號")
    share_add.add_argument("path", help="雲端資料夾裡的位置，例如 相片/2026")
    share_add.add_argument("email")
    share_add.add_argument("--role", choices=rules.SHARE_ROLES, default=rules.VIEWER, help="viewer（檢視，預設）或 editor（編輯）")
    share_commands.add_parser("list", help="列出分享")
    share_commands.add_parser("remove", help="收回").add_argument("id", type=int)
    share.set_defaults(handler=cmd_share)

    link = commands.add_parser("link", help="連結（公開：有連結就能看；不公開：有連結再登入）")
    link_commands = link.add_subparsers(dest="link_command", required=True, metavar="動作")
    link_add = link_commands.add_parser("add", help="建立連結（預設公開、只能檢視）")
    link_add.add_argument("path")
    link_add.add_argument("--days", type=int, default=rules.LINK_DEFAULT_DAYS, help=f"幾天後到期（預設 {rules.LINK_DEFAULT_DAYS}）")
    link_add.add_argument("--no-expiry", action="store_true", help="不會到期")
    link_add.add_argument("--signed-in", action="store_true", help="不公開：拿到連結的人要用 Google 帳號登入才能看")
    link_add.add_argument(
        "--edit", action="store_true", help="可以上傳、覆蓋、刪除（只限資料夾；一定是不公開，資料夾上限見 --quota-mb）"
    )
    link_add.add_argument(
        "--quota-mb", type=float, default=rules.LINK_QUOTA_DEFAULT_BYTES / 1024**2,
        help=f"可以編輯時資料夾的上限，單位 MB（預設 {rules.LINK_QUOTA_DEFAULT_BYTES // 1024**2}）",
    )
    link_commands.add_parser("list", help="列出連結")
    for action, text in (("disable", "停用"), ("enable", "重新啟用"), ("remove", "刪除")):
        link_commands.add_parser(action, help=text).add_argument("id", type=int)
    link.set_defaults(handler=cmd_link)

    events = commands.add_parser("events", help="活動紀錄")
    events.add_argument("--limit", type=int, default=30)
    events.add_argument("--actor", help="只看某個身分，例如 admin、app:diary、web:someone@gmail.com")
    events.add_argument("--action", help="只看某種動作，例如 rejected、delete、login")
    events.add_argument("--search", help="比對位置與細節")
    events.set_defaults(handler=cmd_events)

    commands.add_parser("doctor", help="檢查服務、Tailscale 與兩個入口").set_defaults(handler=cmd_doctor)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    configure_stdio()
    args = build_parser().parse_args(argv)
    ctx = Context(Home.locate(args.home))
    handler: Callable[[Context, argparse.Namespace], None] = args.handler
    try:
        handler(ctx, args)
    except CliError as exc:
        print(f"錯誤：{exc}", file=sys.stderr)
        return exc.exit_code
    except ValueError as exc:
        # 例如輸入的數字不合規則（在送出之前就檢查的那些）。
        print(f"錯誤：{exc}", file=sys.stderr)
        return EXIT_ERROR
    return 0
