"""管理入口：阿舍雲管理與管理指令用的 API（/admin/v1）。

只聽 127.0.0.1，埠號由系統挑。照 Syncthing 的做法擋掉「惡意網頁借瀏覽器打本機」：
- 每個請求都要帶權杖（每次啟動才產生；阿舍雲管理用環境變數交給服務，或由服務自己產生並寫在
  %LocalAppData%\\ArthurDrive\\runtime.json，只有這台電腦上的你讀得到）。
- Host 標頭只接受 127.0.0.1 或 localhost 加上這個埠號（擋 DNS rebinding）。
- 帶 Origin 或 Sec-Fetch-Site 標頭的請求一律拒絕：阿舍雲管理與管理指令發的請求沒有這兩個標頭，
  有的就是瀏覽器裡的網頁在打。
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hmac
import logging
import os
from collections.abc import Callable
from typing import TYPE_CHECKING

from flask import Flask, g, request

from arthur_drive_host import PROTOCOL_VERSION, __version__, thumbs
from arthur_drive_host.access import REASON_NAMES
from arthur_drive_host.api_common import error, install_common, read_json
from arthur_drive_host.api_program import receive_upload
from arthur_drive_host.authz import DEFAULT_APPS_DIR, parse_root
from arthur_drive_host.awake import awake_report, clear_manual, keep_awake_until, sleep_now
from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import PathError, join_path, path_key, split_path
from arthur_drive_host.limits import RejectionLog
from arthur_drive_host.storage import SHA256_PATTERN, BadRequest, NotFound, StorageError
from arthur_drive_host.timeutil import from_iso, to_iso

if TYPE_CHECKING:
    from arthur_drive_host.service import Service


class AccessWillReturn(StorageError):
    """救回會讓分享或連結跟著恢復：要擁有者先決定（送 restore_access）。"""

    status, code = 409, "access_will_return"


log = logging.getLogger(__name__)

ACTOR = "admin"
ADMIN_REJECTIONS_PER_MINUTE = 10

INT_SETTINGS = tuple(rules.SETTING_LIMITS)
TEXT_SETTINGS = (
    "data_root",
    "owner_email",
    "google_client_id",
    "app_client_ids",
    "web_url",
    "web_origins",
    "public_enabled",
    "min_app_version",
)
RESTART_SETTINGS = ("data_root", "private_port", "public_port")
"""改了要重新啟動服務才生效的設定。"""

BACKUP_AFTER = ("/admin/v1/setup", "/admin/v1/restore", "/admin/v1/settings", "/admin/v1/apps", "/admin/v1/schedule",
                "/admin/v1/backup", "/admin/v1/shares", "/admin/v1/share-groups", "/admin/v1/people", "/admin/v1/sessions",
                "/admin/v1/links")
"""這些路徑的寫入成功之後存一份資料庫的備份。檔案操作、垃圾桶、用量不在裡面：檔案本身在雲端資料夾裡。"""


def create_admin_app(service: Service) -> Flask:
    app = Flask("arthur_drive_host.admin")
    install_common(app)
    settings = service.settings
    rejections = RejectionLog(service.events, ADMIN_REJECTIONS_PER_MINUTE)

    @app.before_request
    def guard():
        g.body_consumed = False
        port = service.admin_port
        if request.host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            rejections.record("anonymous", request.path[:300], reason="admin_host", host=request.host[:200])
            return error(403, "forbidden", "管理入口只接受 127.0.0.1 或 localhost")
        if "Origin" in request.headers or "Sec-Fetch-Site" in request.headers:
            rejections.record("anonymous", request.path[:300], reason="admin_browser")
            return error(403, "forbidden", "管理入口不接受瀏覽器裡的網頁發的請求")
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(token.strip().encode(), service.admin_token.encode()):
            rejections.record("anonymous", request.path[:300], reason="admin_token")
            return error(401, "unauthorized", "管理入口的權杖不對")
        return None

    @app.after_request
    def backup_after_change(response):
        if request.method != "GET" and response.status_code < 400 and request.path.startswith(BACKUP_AFTER):
            service.save_backup()
        return response

    @app.errorhandler(ValueError)
    def value_error(exc: ValueError):
        # 規則檢查（rules.validate_*、程式名稱、時間格式）不合時丟 ValueError：都是填的值不對。
        return error(400, "bad_request", str(exc))

    def storage():
        return service.require_storage()

    def with_actor_names(events: list[dict[str, object]]) -> list[dict[str, object]]:
        """紀錄的操作者有信箱（web:<信箱>、link:<編號>:<信箱>）時，附上那個人顯示的名字（actor_name）。"""
        names = service.people.names() if service.storage is not None else {}
        for event in events:
            actor = str(event["actor"])
            email = None
            if actor.startswith("web:"):
                email = actor[4:]
            elif actor.startswith("link:") and actor.count(":") >= 2:
                email = actor.split(":", 2)[2]
            event["actor_name"] = names.get(email, email) if email else None
        return events

    def body() -> dict:
        return read_json() if (request.content_length or 0) > 0 else {}

    def segments_of(value: object, *, allow_root: bool = True) -> tuple[str, ...]:
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise BadRequest("路徑要是字串")
        segments = split_path(value)
        if not segments and not allow_root:
            raise BadRequest("要指定位置")
        return segments

    def notify_awake() -> None:
        # 等清醒管理用新設定判斷完再回應：回應裡的「現在撐不撐住」才是改過之後的。
        if service.awake is not None:
            service.awake.refresh()

    # ------------------------------------------------------------ 服務

    @app.get("/admin/v1/ping")
    def ping():
        return {"service": "arthur-drive", "version": __version__, "state": service.state, "pid": os.getpid(),
                "thumbnails": thumbs.available()}

    @app.post("/admin/v1/shutdown")
    def shutdown():
        log.info("管理入口要求停止服務")
        service.stop_requested.set()
        return {"stopping": True}, 202

    @app.get("/admin/v1/overview")
    def overview():
        now = service.clock()
        info: dict[str, object] = {
            "service": "arthur-drive",
            "version": __version__,
            "protocol": PROTOCOL_VERSION,
            "state": service.state,
            "setup_problem": service.setup_problem,
            "pid": os.getpid(),
            "started_at": to_iso(service.started_at),
            "home": service.home.path,
            "data_root": settings.data_root,
            "ports": service.ports(),
            "awake": awake_report(settings, now=now, manager=service.awake),
            "public": {
                "enabled": settings.public_enabled,
                "google_client_id": bool(settings.google_client_id),
                "owner_email": settings.owner_email,
                "web_url": settings.web_url,
            },
            "recent_events": with_actor_names(service.events.recent(10)),
            "last_checks": service.last_checks,
            # 還沒有雲端資料夾時（第一次，或資料庫被清空）才列：阿舍雲管理照這個提供還原。
            "restore_candidates": service.backups.candidates() if not settings.data_root else [],
        }
        apps = service.apps.list()
        info["counts"] = {"apps": len(apps), "apps_enabled": sum(1 for app in apps if app.enabled)}
        if service.storage is not None:
            info["usage"] = service.storage.usage_report(with_trash=True)
            info["maintenance"] = service.maintenance.last_result if service.maintenance else None
            shares = service.shares.list() if service.shares else []
            links = service.links.list() if service.links else []
            info["counts"].update(
                shares=sum(1 for share in shares if share.active),
                shares_disabled=sum(1 for share in shares if not share.active),
                links=sum(1 for link in links if link.usable(now)),
                people=len({share.email for share in shares} | set(service.people.rows())),
            )
        return info

    @app.post("/admin/v1/setup")
    def setup():
        data = body()
        folder = data.get("data_root")
        if not isinstance(folder, str) or not folder.strip():
            raise BadRequest("要給 data_root（雲端資料夾的位置）")
        service.setup(folder.strip(), create=bool(data.get("create", True)))
        service.events.record(ACTOR, "setup", None, data_root=settings.data_root)
        return {"state": service.state, "data_root": settings.data_root, "ports": service.ports()}

    @app.post("/admin/v1/restore")
    def restore_backup():
        name = body().get("name")
        if not isinstance(name, str) or not name:
            raise BadRequest("要給 name（備份的名稱，從 overview 的 restore_candidates 來）")
        try:
            restored = service.restore(name)
        except FileNotFoundError as exc:
            raise NotFound(str(exc)) from None
        counts = {key: len(value) if isinstance(value, list) else value for key, value in restored.items()}
        service.events.record(ACTOR, "restore_backup", None, backup=name, data_root=settings.data_root, **counts)
        # sessions_cleared：所有人都要重新登入；active_shares／active_links：請擁有者到分享、連結頁確認
        # （備份之後才收回的，在備份裡還是開著的）；active_people／active_apps：還能用的人員與程式的名稱，
        # 從較舊的備份還原時，之後才停用的人、停用或換掉的金鑰會回到備份時的樣子，請擁有者看一眼。
        return {
            "state": service.state, "data_root": settings.data_root, "ports": service.ports(),
            "sessions_cleared": True, **restored,
        }

    # ------------------------------------------------------------ 設定

    @app.get("/admin/v1/settings")
    def get_settings():
        values: dict[str, object] = {name: settings.get_int(name) for name in INT_SETTINGS}
        values.update(
            data_root=settings.data_root,
            owner_email=settings.owner_email,
            google_client_id=settings.google_client_id,
            app_client_ids=settings.app_client_ids,
            web_url=settings.web_url,
            web_origins=settings.web_origins,
            public_enabled=settings.public_enabled,
            min_app_version=settings.min_app_version,
        )
        limits = {
            name: {"min": low, "max": high, "default": default, "label": rules.SETTING_NAMES[name]}
            for name, (low, high, default) in rules.SETTING_LIMITS.items()
        }
        return {"values": values, "limits": limits, "restart_settings": list(RESTART_SETTINGS)}

    @app.patch("/admin/v1/settings")
    def patch_settings():
        data = body()
        unknown = set(data) - set(INT_SETTINGS) - set(TEXT_SETTINGS)
        if unknown:
            raise BadRequest(f"不認得的設定：{'、'.join(sorted(unknown))}")

        def text(name: str) -> str | None:
            value = data[name]
            if value is not None and not isinstance(value, str):
                raise BadRequest(f"{name} 要是字串")
            return (value or "").strip() or None

        # 先全部檢查過才寫入：有一項不對就一項都不改。
        staged: dict[str, object] = {}
        for name in INT_SETTINGS:
            if name in data:
                staged[name] = rules.validate_setting_int(name, data[name])
        if staged.get("private_port", settings.private_port) == staged.get("public_port", settings.public_port):
            raise BadRequest("私人入口與公開入口不能用同一個埠號")
        if "owner_email" in data:
            value = text("owner_email")
            staged["owner_email"] = rules.validate_email(value) if value else None
        if "google_client_id" in data:
            value = text("google_client_id")
            try:
                staged["google_client_id"] = rules.validate_client_id(value) if value else None
            except ValueError as exc:
                raise BadRequest(str(exc)) from None
        if "app_client_ids" in data:
            try:
                staged["app_client_ids"] = rules.validate_client_ids(data["app_client_ids"])
            except ValueError as exc:
                raise BadRequest(str(exc)) from None
        if "web_url" in data:
            value = text("web_url")
            staged["web_url"] = rules.validate_web_url(value) if value else None
        if "web_origins" in data:
            if not isinstance(data["web_origins"], list):
                raise BadRequest("web_origins 要是清單")
            origins: list[str] = []
            for item in data["web_origins"]:
                origin = rules.validate_origin(item)
                if origin not in origins:
                    origins.append(origin)
            staged["web_origins"] = origins
        if "public_enabled" in data:
            if not isinstance(data["public_enabled"], bool):
                raise BadRequest("public_enabled 要是 true 或 false")
            staged["public_enabled"] = data["public_enabled"]
        if "min_app_version" in data:
            try:
                staged["min_app_version"] = rules.validate_app_version(data["min_app_version"])
            except ValueError as exc:
                raise BadRequest(str(exc)) from None
        if "data_root" in data:
            folder = text("data_root")
            if not folder or not os.path.isdir(folder):
                raise BadRequest(f"資料夾不存在：{folder}")
            staged["data_root"] = os.path.realpath(folder)

        restart = [
            name
            for name in RESTART_SETTINGS
            if name in staged
            and staged[name] != settings.get(name, rules.SETTING_LIMITS[name][2] if name in rules.SETTING_LIMITS else None)
        ]
        previous_owner = settings.owner_email
        for name, value in staged.items():
            settings.set(name, value)
        notes = []
        if "owner_email" in staged and staged["owner_email"] != previous_owner:
            # 換擁有者：新地址原本登入的裝置會變成擁有者、舊地址的會降成一般人，兩邊都收回，請他們重新登入。
            for email in {previous_owner, staged["owner_email"]} - {None}:
                removed = service.sessions.revoke_all(str(email))
                if removed:
                    service.events.record(ACTOR, "sessions_revoke", None, email=email, count=removed, reason="owner_changed")
        if "data_root" in restart:
            # 檢查碼的快取以位置為準，換了資料夾就不能沿用。
            service.db.connection().execute("DELETE FROM hashes")
            notes.append(
                "換資料夾不會搬動任何檔案；舊資料夾裡的垃圾桶不會跟過來（還在舊資料夾的 .arthur-drive\\trash 裡），"
                "指到舊位置的分享與連結對不上新資料夾裡的項目時會自動停用"
            )
        if staged:
            service.events.record(ACTOR, "settings", None, **staged)
        if "public_enabled" in staged or "web_url" in staged:
            log.info("公開入口：%s，網頁：%s", "開啟" if settings.public_enabled else "關閉", settings.web_url)
        return {"changed": sorted(staged), "restart_required": restart, "notes": notes}

    # ------------------------------------------------------------ 程式與金鑰

    def app_dict(app_) -> dict[str, object]:
        """quota_bytes：空間上限（null 是不設上限）；有設時 used_bytes 是它的根資料夾現在用了多少。"""
        used = None
        if app_.quota_bytes is not None and service.folder_quotas is not None:
            with contextlib.suppress(PathError, OSError):
                used = service.folder_quotas.usage(app_.root)
        return {**app_.to_dict(), "used_bytes": used}

    @app.get("/admin/v1/apps")
    def list_apps():
        return {"apps": [app_dict(app_) for app_ in service.apps.list()]}

    @app.get("/admin/v1/apps/check")
    def check_app_root():
        """新增程式之前先看：根資料夾裡是不是已經有東西（例如刪掉的程式留下的檔案，新的程式會全部讀得到），
        有沒有跟別的程式的根資料夾重疊（彼此讀得到、改得到對方的檔案）。只看，不改任何東西。"""
        name = request.args.get("name", "")
        root = request.args.get("root")
        if root is None:
            root = f"{DEFAULT_APPS_DIR}/{name}"
        segments = parse_root(root)
        items = 0
        with contextlib.suppress(StorageError, OSError):
            target = storage().resolve(segments)
            if target.is_dir:
                items = len(storage().list_dir(target))
        return {
            "root": join_path(segments),
            "items": items,
            "overlaps": [{"name": other.name, "root": join_path(other.root)} for other in service.apps.overlapping(segments)],
        }

    @app.post("/admin/v1/apps")
    def add_app():
        data = body()
        root = data.get("root")
        created, key = service.apps.create(str(data.get("name", "")), root if isinstance(root, str) else None)
        service.events.record(ACTOR, "app_add", None, app=created.name, root=join_path(created.root))
        return {"app": app_dict(created), "key": key}, 201

    @app.get("/admin/v1/apps/<name>/quota")
    def get_app_quota(name: str):
        """設上限之前先看：現在的上限與根資料夾用了多少（沒設上限的程式，清單裡不算用量）。"""
        app_ = service.apps.get(name)
        storage()
        return {"quota_bytes": app_.quota_bytes, "used_bytes": service.require_folder_quotas().usage(app_.root)}

    @app.put("/admin/v1/apps/<name>/quota")
    def set_app_quota(name: str):
        """程式的空間上限。quota_bytes 給 null 是不設上限（允許從網際網路連的不能不設）。"""
        data = body()
        if "quota_bytes" not in data:
            raise BadRequest("要給 quota_bytes（位元組；null 是不設上限）")
        changed = service.apps.set_quota(name, data["quota_bytes"])
        service.events.record(ACTOR, "app_quota", None, app=changed.name, quota_bytes=changed.quota_bytes)
        return {"app": app_dict(changed)}

    @app.post("/admin/v1/apps/<name>/<action>")
    def app_action(name: str, action: str):
        if action in ("enable", "disable"):
            changed = service.apps.set_enabled(name, action == "enable")
            service.events.record(ACTOR, f"app_{action}", None, app=changed.name)
            return {"app": app_dict(changed)}
        if action == "public-on":
            # 允許從網際網路連的一定要有空間上限：還沒設過的，要在這裡一起給 quota_bytes。
            changed = service.apps.set_public(name, True, quota_bytes=body().get("quota_bytes"))
            service.events.record(ACTOR, "app_public_on", None, app=changed.name, quota_bytes=changed.quota_bytes)
            return {"app": app_dict(changed)}
        if action == "public-off":
            changed = service.apps.set_public(name, False)
            service.events.record(ACTOR, "app_public_off", None, app=changed.name)
            return {"app": app_dict(changed)}
        if action == "rotate-key":
            changed, key = service.apps.rotate_key(name)
            service.events.record(ACTOR, "app_rotate_key", None, app=changed.name)
            return {"app": app_dict(changed), "key": key}
        raise NotFound("沒有這個動作")

    @app.delete("/admin/v1/apps/<name>")
    def remove_app(name: str):
        removed = service.apps.remove(name)
        service.events.record(ACTOR, "app_remove", None, app=removed.name)
        return {"app": {**removed.to_dict(), "used_bytes": None}}

    # ------------------------------------------------------------ 清醒時段

    @app.get("/admin/v1/awake")
    def get_awake():
        return awake_report(settings, now=service.clock(), manager=service.awake)

    @app.put("/admin/v1/schedule")
    def put_schedule():
        data = body()
        windows = data.get("windows")
        if not isinstance(windows, list):
            raise BadRequest("windows 要是清單，例如 [\"09:00-24:00\"]")
        parsed = rules.parse_schedule(windows)
        settings.schedule = parsed
        service.events.record(ACTOR, "schedule", None, windows=[str(window) for window in parsed])
        notify_awake()
        return awake_report(settings, now=service.clock(), manager=service.awake)

    # ------------------------------------------------------------ 雲端資料夾的備份

    @app.get("/admin/v1/backup")
    def get_backup():
        return service.require_folder_backup().status()

    @app.put("/admin/v1/backup")
    def put_backup():
        data = body()
        unknown = set(data) - {"enabled", "folder", "interval_hours"}
        if unknown:
            raise BadRequest(f"不認得的欄位：{', '.join(sorted(unknown))}")
        backup = service.require_folder_backup()
        backup.configure(
            enabled=data.get("enabled"), folder=data.get("folder"), interval_hours=data.get("interval_hours")
        )
        status = backup.status()
        service.events.record(
            ACTOR, "backup_settings", None, enabled=status["enabled"], folder=status["folder"],
            interval_hours=status["interval_hours"],
        )
        return status

    @app.post("/admin/v1/backup/run")
    def run_backup():
        backup = service.require_folder_backup()
        if not backup.enabled:
            raise BadRequest("備份還沒打開")
        backup.request_run()
        return backup.status(), 202

    @app.post("/admin/v1/awake")
    def post_awake():
        data = body()
        action = data.get("action")
        now = service.clock()
        if action == "until":
            until = keep_awake_until(settings, str(data.get("time", "")), now=now)
            service.events.record(ACTOR, "keep_awake", None, until=to_iso(until))
        elif action == "sleep_now":
            until = sleep_now(settings, now=now)
            service.events.record(ACTOR, "sleep_now", None, until=to_iso(until))
        elif action == "clear":
            clear_manual(settings)
            service.events.record(ACTOR, "awake_clear", None)
        else:
            raise BadRequest("action 要是 until、sleep_now 或 clear")
        notify_awake()
        return awake_report(settings, now=service.clock(), manager=service.awake)

    # ------------------------------------------------------------ 檔案

    @app.get("/admin/v1/files")
    def files():
        store = storage()
        segments = segments_of(request.args.get("path", ""))
        target = store.resolve(segments)
        if not target.exists:
            raise NotFound(f"找不到：{target.display or '/'}")
        share_counts = service.shares.counts_by_path()
        link_counts = service.links.counts_by_path()
        signed_in_counts = service.links.counts_by_path(access=rules.LINK_SIGNED_IN)
        shared_with = service.shares.emails_by_path()
        names = service.people.names()

        def sharing(key: str) -> dict[str, object]:
            links = link_counts.get(key, 0)
            signed_in = signed_in_counts.get(key, 0)
            return {
                "shares": share_counts.get(key, 0),
                # 分享給誰（顯示的名字，照名字排序）：檔案頁的分享狀態寫名字，不只寫幾筆。
                "share_names": sorted((names.get(email, email) for email in shared_with.get(key, [])), key=str.casefold),
                "links": links,
                "public_links": links - signed_in,
                "signed_in_links": signed_in,
            }

        here = {"path": join_path(segments), "local_path": target.path, **sharing(path_key(segments))}
        if not target.is_dir:
            return {**store.describe(target), **here, "entries": None}
        entries = store.list_dir(target)
        for entry in entries:
            entry.update(sharing(path_key(segments + (str(entry["name"]),))))
            # 阿舍雲管理按「開啟」時照這個決定：可能是別人放的、打開就會執行的，改成在檔案總管裡顯示。
            entry["risky"] = entry["type"] == "file" and rules.risky_to_open(str(entry["name"]))
        return {"type": "dir", **here, "entries": entries}

    @app.post("/admin/v1/files/<action>")
    def file_action(action: str):
        store = storage()
        data = body()
        if action == "mkdir":
            return store.mkdir(segments_of(data.get("path"), allow_root=False), ACTOR)
        if action == "rename":
            return store.rename(segments_of(data.get("path"), allow_root=False), str(data.get("name", "")), ACTOR)
        if action == "move":
            return store.move(segments_of(data.get("path"), allow_root=False), segments_of(data.get("to")), ACTOR)
        if action == "delete":
            return store.delete(segments_of(data.get("path"), allow_root=False), ACTOR)
        raise NotFound("沒有這個動作")

    @app.put("/admin/v1/content/<path:subpath>")
    def upload(subpath: str):
        storage()
        segments = segments_of(subpath, allow_root=False)
        if request.content_length is None or "chunked" in request.headers.get("Transfer-Encoding", "").lower():
            return error(411, "length_required", "上傳要帶 Content-Length")
        digest = request.headers.get("X-Arthur-Sha256", "").strip().lower() or None
        if digest is not None and not SHA256_PATTERN.match(digest):
            raise BadRequest("X-Arthur-Sha256 要是 64 個十六進位字元")
        result = receive_upload(
            service,
            segments,
            request.content_length,
            digest,
            ACTOR,
            overwrite=request.headers.get("X-Arthur-Overwrite") == "1",
        )
        return {key: result[key] for key in ("path", "size", "sha256", "mtime", "state")}, (
            201 if result["state"] == "created" else 200
        )

    # ------------------------------------------------------------ 分享

    def item_url(segments) -> str | None:
        """一個位置的網址（#item=<代號>，誰複製都一樣，打開時照每個人自己的權限算）。項目不在了回 None。"""
        web_url = settings.web_url
        if not web_url or service.items is None:
            return None
        try:
            return f"{web_url}#item={service.items.code_for(tuple(segments))}"
        except StorageError:
            return None

    def share_url(share) -> str | None:
        # 分享的項目本身的網址（#item=）。停用了、項目不在的，退回舊的 #space=s<組的編號>（網頁照舊認得）。
        url = item_url(share.segments) if share.active else None
        if url is not None:
            return url
        web_url = settings.web_url
        return f"{web_url}#space={share.space}" if web_url else None

    @app.post("/admin/v1/items")
    def item_for_path():
        """檔案頁「複製網址」：任何項目的網址。沒設網頁的網址時 url 是 null。"""
        storage()
        data = body()
        segments = segments_of(data.get("path"), allow_root=True)
        code = service.items.code_for(segments)
        web_url = settings.web_url
        return {"item": code, "url": f"{web_url}#item={code}" if web_url else None}

    def share_dict(share, names: dict[str, str] | None = None) -> dict[str, object]:
        item = share.to_dict()
        item["disabled_reason_text"] = REASON_NAMES.get(share.disabled_reason or "", share.disabled_reason)
        item["url"] = share_url(share)
        item["person_name"] = service.people.label(share.email, names)
        return item

    def group_dicts(shares, names: dict[str, str]) -> list[dict[str, object]]:
        """同一個項目、同一個權限的分享合成一筆（分享頁一筆一行）。成員照名字排序。
        quota_bytes：空間上限（null 是不設上限）；有設時 used_bytes 是那個資料夾現在用了多少。"""
        quotas = service.shares.quotas()
        groups: dict[object, list] = {}
        for share in shares:
            groups.setdefault(share.group_id if share.group_id is not None else f"row{share.id}", []).append(share)
        result = []
        for members in groups.values():
            first = members[0]
            listed = sorted(
                (share_dict(member, names) for member in members), key=lambda m: (str(m["person_name"]).casefold(), m["email"])
            )
            active = [m for m in listed if m["active"]]
            result.append(
                {
                    "id": first.group_id,
                    "space": first.space,
                    "path": first.path,
                    "name": first.name,
                    "kind": first.kind,
                    "role": first.role,
                    "url": share_url(first),
                    "created_at": min(member.created_at for member in members),
                    "active": bool(active),
                    "members_text": "、".join(str(m["person_name"]) for m in listed),
                    "members": listed,
                    "quota_bytes": quotas.get(first.group_id) if first.group_id is not None else None,
                    "used_bytes": (
                        service.require_folder_quotas().usage(first.segments)
                        if first.group_id in quotas and first.active
                        else None
                    ),
                }
            )
        return result

    @app.get("/admin/v1/shares")
    def list_shares():
        storage()
        names = service.people.names()
        shares = service.shares.list()
        return {
            "shares": [share_dict(share, names) for share in shares],
            "groups": group_dicts(shares, names),
            "web_url": settings.web_url,
        }

    @app.post("/admin/v1/shares")
    def add_share():
        storage()
        data = body()
        # 不開放整個雲端硬碟：程式的資料夾也在裡面，要分享就分享其中的資料夾。
        share = service.shares.create(
            segments_of(data.get("path"), allow_root=False),
            str(data.get("email", "")),
            str(data.get("role", "")),
            actor=ACTOR,
        )
        return {"share": share_dict(share)}, 201

    @app.post("/admin/v1/shares/batch")
    def add_shares():
        """一次加好幾個人：emails 是用半形逗號分隔的信箱（也接受清單）。dry_run 時只回傳會怎樣、不寫入；
        正式送出時全部檢查過才在一個交易裡寫入。"""
        storage()
        data = body()
        segments = segments_of(data.get("path"), allow_root=False)
        emails = data.get("emails", "")
        if isinstance(emails, list) and all(isinstance(item, str) for item in emails):
            emails = ",".join(emails)
        if not isinstance(emails, str):
            raise BadRequest("emails 要是用半形逗號分隔的信箱（字串），或信箱的清單")
        role = str(data.get("role", ""))
        if data.get("dry_run"):
            result: dict[str, object] = {**service.shares.plan_many(segments, emails, role), "group_id": None}
        else:
            result = service.shares.create_many(segments, emails, role, actor=ACTOR)
        # 網址照真的加進去的那一組；沒加任何人（預覽、全部已經在裡面）時照這個項目現在使用中的那一組。
        # 不能只照位置與權限找：同一個位置可能還留著舊項目（檔案總管刪掉再建同名的）那一組停用的分享。
        group_id = result["group_id"]
        if group_id is None:
            group_id = service.shares.active_group_id(segments, rules.validate_role(role))
        members = service.shares.group(group_id) if group_id is not None else []
        result["url"] = share_url(members[0]) if members else None
        result["group_id"] = group_id
        return result

    @app.patch("/admin/v1/shares/<int:share_id>")
    def change_share(share_id: int):
        storage()
        data = body()
        return {"share": share_dict(service.shares.set_role(share_id, str(data.get("role", "")), actor=ACTOR))}

    @app.put("/admin/v1/share-groups/<int:group_id>/quota")
    def set_share_quota(group_id: int):
        """一組分享（同一個項目、可以編輯）的空間上限。quota_bytes 給 null 是不設上限。"""
        storage()
        data = body()
        if "quota_bytes" not in data:
            raise BadRequest("要給 quota_bytes（位元組；null 是不設上限）")
        quota = service.shares.set_quota(group_id, data["quota_bytes"], actor=ACTOR)
        return {"group_id": group_id, "quota_bytes": quota}

    @app.post("/admin/v1/shares/<int:share_id>/reapply")
    def reapply_share(share_id: int):
        storage()
        service.shares.reapply(share_id, actor=ACTOR)
        return {"share": share_dict(service.shares.get(share_id))}

    @app.delete("/admin/v1/shares/<int:share_id>")
    def remove_share(share_id: int):
        storage()
        return {"share": share_dict(service.shares.remove(share_id, actor=ACTOR))}

    # ------------------------------------------------------------ 人員

    @app.get("/admin/v1/people")
    def list_people():
        storage()
        owner = settings.owner_email
        bound = service.people.bound_emails()
        people: dict[str, dict[str, object]] = {}

        def person(email: str) -> dict[str, object]:
            return people.setdefault(
                email,
                {
                    "email": email,
                    "name": None,
                    "owner": email == owner,
                    "disabled": False,
                    "last_login_at": None,
                    "shares": [],
                    "sessions": [],
                    "identity_bound": email in bound,
                },
            )

        if owner:
            person(owner)
        names = service.people.names()
        for email, row in service.people.rows().items():
            entry = person(email)
            entry.update(
                name=row["name"],
                display_name=row["display_name"],
                disabled=row["disabled_at"] is not None,
                last_login_at=row["last_login_at"],
            )
        for share in service.shares.list():
            person(share.email)["shares"].append(share_dict(share, names))
        for session in service.sessions.list():
            person(session.email)["sessions"].append(session.to_dict())
        for entry in people.values():
            entry.setdefault("display_name", None)
            # 顯示的名字：擁有者設的 > Google 登入時拿到的 > 信箱。
            entry["label"] = names.get(str(entry["email"]), str(entry["email"]))
        ordered = sorted(people.values(), key=lambda item: (not item["owner"], str(item["email"])))
        return {"people": ordered}

    @app.patch("/admin/v1/people/<email>")
    def edit_person(email: str):
        """改這個人的名字（擁有者自己設的；空的＝不設）。"""
        email = rules.validate_email(email)
        data = body()
        if "display_name" not in data:
            raise BadRequest("要給 display_name（空字串或 null＝不設）")
        value = data["display_name"]
        if value is not None and not isinstance(value, str):
            raise BadRequest("display_name 要是字串")
        name = service.people.set_display_name(email, value)
        service.events.record(ACTOR, "person_name", None, email=email, name=name)
        return {"email": email, "display_name": name, "label": service.people.label(email)}

    @app.post("/admin/v1/people/<email>/<action>")
    def person_action(email: str, action: str):
        email = rules.validate_email(email)
        if action not in ("disable", "enable"):
            raise NotFound("沒有這個動作")
        if action == "disable" and email == settings.owner_email:
            raise BadRequest("不能停用擁有者")
        service.people.set_disabled(email, action == "disable")
        if action == "disable":
            service.sessions.revoke_all(email)
        service.events.record(ACTOR, f"person_{action}", None, email=email)
        return {"email": email, "disabled": action == "disable"}

    @app.delete("/admin/v1/people/<email>/identity")
    def forget_identity(email: str):
        """忘掉這個電子郵件第一次登入時記下的 Google 帳號：下一次用這個地址登入的帳號會重新記下。"""
        email = rules.validate_email(email)
        forgotten = service.people.forget_identity(email)
        service.sessions.revoke_all(email)
        service.events.record(ACTOR, "identity_reset", None, email=email)
        return {"email": email, "forgotten": forgotten}

    @app.delete("/admin/v1/people/<email>/sessions")
    def sign_out_everywhere(email: str):
        email = rules.validate_email(email)
        removed = service.sessions.revoke_all(email)
        service.events.record(ACTOR, "sessions_revoke", None, email=email, count=removed)
        return {"removed": removed}

    @app.delete("/admin/v1/sessions/<int:session_id>")
    def sign_out(session_id: int):
        if not service.sessions.revoke(session_id):
            raise NotFound("沒有這個登入中的裝置")
        service.events.record(ACTOR, "session_revoke", None, id=session_id)
        return {"removed": 1}

    # ------------------------------------------------------------ 連結

    def link_dict(link) -> dict[str, object]:
        item = link.to_dict(service.clock())
        item["disabled_reason_text"] = REASON_NAMES.get(link.disabled_reason or "", link.disabled_reason)
        web_url = settings.web_url
        item["url"] = f"{web_url}#link={link.code}" if web_url and link.code else None
        item["code_lost"] = link.code is None
        item["used_bytes"] = service.require_folder_quotas().usage(link.segments) if link.editable else None
        item["downgraded"] = link.downgraded_at is not None
        return item

    def expiry_from(data: dict) -> dt.datetime | None:
        if data.get("expires_at"):
            value = from_iso(str(data["expires_at"]))
            return value
        days = data.get("expires_days", rules.LINK_DEFAULT_DAYS)
        if days is None:
            return None
        if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 3650:
            raise BadRequest("expires_days 要是 1 到 3650 的整數，或 null（不會到期）")
        return service.clock() + dt.timedelta(days=days)

    @app.get("/admin/v1/links")
    def list_links():
        storage()
        return {"links": [link_dict(link) for link in service.links.list()], "web_url": settings.web_url}

    @app.post("/admin/v1/links")
    def add_link():
        storage()
        data = body()
        link = service.links.create(
            segments_of(data.get("path"), allow_root=False),
            expires_at=expiry_from(data),
            actor=ACTOR,
            role=data.get("role", rules.VIEWER),
            quota_bytes=data.get("quota_bytes"),
            access=data.get("access", rules.LINK_PUBLIC),
        )
        return {"link": link_dict(link)}, 201

    @app.post("/admin/v1/links/<int:link_id>/<action>")
    def link_action(link_id: int, action: str):
        storage()
        if action not in ("enable", "disable"):
            raise NotFound("沒有這個動作")
        return {"link": link_dict(service.links.set_enabled(link_id, action == "enable", actor=ACTOR))}

    @app.patch("/admin/v1/links/<int:link_id>")
    def change_link(link_id: int):
        storage()
        data = body()
        expiry = "expires_at" in data or "expires_days" in data
        permission = "role" in data
        if not expiry and not permission and "access" not in data:
            raise BadRequest("要給 expires_at、expires_days、access 或 role（可以編輯時再加 quota_bytes）")
        # 全部先檢查完才寫：到期時間填錯時，權限也不會先被改掉。
        link = service.links.update(
            link_id,
            permission=(data["role"], data.get("quota_bytes")) if permission else None,
            expiry=(expiry_from(data),) if expiry else None,
            access=data.get("access"),
            actor=ACTOR,
        )
        return {"link": link_dict(link)}

    @app.get("/admin/v1/links/<int:link_id>/visitors")
    def link_visitors(link_id: int):
        """不公開的連結：誰（信箱）打開過、第一次與最後一次的時間、打開了幾次。只看還留在活動紀錄裡的（90 天）。"""
        storage()
        service.links.get(link_id)
        visitors: dict[str, dict[str, object]] = {}
        names = service.people.names()
        before = None
        while True:
            batch = service.events.query(limit=1000, before_id=before, actor=f"link:{link_id}", action="link_open")
            for event in batch:
                email = event["detail"].get("email")
                if not email:
                    continue
                entry = visitors.setdefault(
                    str(email),
                    {"email": email, "name": names.get(str(email), str(email)), "first_at": event["at"], "last_at": event["at"], "count": 0},
                )
                # 同一個人一直打開會併成一筆（detail 的 count、last_at，見 Events.record_repeat）。
                entry["count"] = int(entry["count"]) + int(event["detail"].get("count") or 1)
                entry["last_at"] = max(str(entry["last_at"]), str(event["detail"].get("last_at") or event["at"]))
                entry["first_at"] = event["at"]  # 由新到舊，最後看到的是最早的
            if len(batch) < 1000:
                break
            before = batch[-1]["id"]
        ordered = sorted(visitors.values(), key=lambda item: str(item["last_at"]), reverse=True)
        return {"visitors": ordered}

    @app.delete("/admin/v1/links/<int:link_id>")
    def remove_link(link_id: int):
        storage()
        service.links.remove(link_id, actor=ACTOR)
        return {"removed": link_id}

    # ------------------------------------------------------------ 垃圾桶與用量

    @app.get("/admin/v1/trash")
    def list_trash():
        store = storage()
        return {
            "items": store.trash_list(),
            "retention_days": settings.get_int("trash_retention_days"),
            "folder": store.root.trash_dir,
        }

    def access_gate(
        trash_key: str, data: dict, target: tuple[str, ...] | None = None, *, rename: bool = False
    ) -> Callable[[tuple[str, ...]], object] | None:
        """救回會讓分享或連結跟著恢復時，先問擁有者（用刪除來收回權限的話，救回時權限會悄悄回來）。

        restore_access 沒給：丟 409 access_will_return，附 shares／links 筆數，管理程式問完再送一次。
        true：照舊一起恢復。false：回傳一個要在真的救回之後呼叫的函式（交給 on_restored），
        把那些分享與連結維持停用（改成手動停用）；救回失敗就不會改，下次救回照樣會問。
        target：指定救回到別的位置時的那個位置（跟著恢復的是救回位置底下的，筆數照它算）。
        rename：原位置被占了就改名救回（見 DeletedItems.restore）：那時救回的是別的位置，什麼都不會恢復，不用問。
        筆數只算真的會恢復的：垃圾桶裡的那一份就是它們記下的項目（跟 restored 同一個判斷）。
        """
        store = storage()
        row = store._trash_row(trash_key)
        if row is None:
            return None  # 讓救回本身回「已經清掉」
        segments = target or split_path(row["original_path"])
        if rename and target is None:
            with contextlib.suppress(PathError):
                if store.root.resolve(segments).exists:
                    return None
        source = store.trash_source(trash_key)
        shares = service.shares.would_restore(segments, source)
        links = service.links.would_restore(segments, source)
        if not (shares or links):
            return None
        choice = data.get("restore_access")
        if choice is None:
            parts = [f"{shares} 筆分享" if shares else "", f"{links} 條連結" if links else ""]
            raise AccessWillReturn(
                f"救回後，原本在這裡的{'、'.join(p for p in parts if p)}會一起恢復。要一起恢復嗎？",
                shares=shares, links=links,
            )
        if not isinstance(choice, bool):
            raise BadRequest("restore_access 要是 true 或 false")
        if choice:
            return None

        def keep_closed(restored_at: tuple[str, ...]) -> None:
            service.shares.keep_closed(restored_at, actor=ACTOR)
            service.links.keep_closed(restored_at, actor=ACTOR)

        return keep_closed

    def trash_key_of(item_id: str) -> str | None:
        source, _, key = item_id.partition(":")
        return key if source == "trash" else None

    @app.post("/admin/v1/trash/<trash_id>/restore")
    def restore(trash_id: str):
        data = body()
        to = data.get("to")
        target = segments_of(to, allow_root=False) if to else None
        on_restored = access_gate(trash_id, data, target)
        return storage().trash_restore(trash_id, target, actor=ACTOR, on_restored=on_restored)

    @app.delete("/admin/v1/trash/<trash_id>")
    def purge(trash_id: str):
        return storage().trash_remove(trash_id, actor=ACTOR)

    @app.post("/admin/v1/trash/empty")
    def empty_trash():
        return {"removed": storage().trash_empty(actor=ACTOR)}

    # ------------------------------------------------------------ 刪掉的東西（阿舍雲垃圾桶＋Windows 資源回收筒）

    @app.get("/admin/v1/deleted")
    def list_deleted():
        store = storage()
        items = service.require_deleted().list()
        report = store.usage_report(with_trash=True)
        return {
            "items": items,
            "retention_days": settings.get_int("trash_retention_days"),
            "trash_folder": store.root.trash_dir,
            "trash_count": report["trash_count"],
            "trash_size": report["trash_size"],
        }

    def rename_flag(data: dict) -> bool:
        value = data.get("rename", False)
        if not isinstance(value, bool):
            raise BadRequest("rename 要是 true 或 false")
        return value

    @app.post("/admin/v1/deleted/restore")
    def restore_deleted():
        data = body()
        item_id = data.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise BadRequest("要給 id（從 GET /admin/v1/deleted 來）")
        key = trash_key_of(item_id)
        on_restored = access_gate(key, data, rename=rename_flag(data)) if key is not None else None
        return service.require_deleted().restore(item_id, rename=rename_flag(data), actor=ACTOR, on_restored=on_restored)

    @app.post("/admin/v1/events/<int:event_id>/restore")
    def restore_event(event_id: int):
        data = body()
        event = service.events.get(event_id)
        if event is None:
            raise NotFound("活動紀錄裡沒有這一筆（可能超過 90 天被清掉了）")
        deleted = service.require_deleted()
        key = trash_key_of(deleted.find_for_event(event))
        on_restored = access_gate(key, data, rename=rename_flag(data)) if key is not None else None
        return deleted.restore_event(event, rename=rename_flag(data), actor=ACTOR, on_restored=on_restored)

    @app.post("/admin/v1/usage/rescan")
    def rescan():
        store = storage()
        store.scan_usage()
        return store.usage_report(with_trash=True)

    # ------------------------------------------------------------ 紀錄與檢查

    @app.get("/admin/v1/events")
    def events():
        def number(name: str) -> int | None:
            value = request.args.get(name)
            if value is None or value == "":
                return None
            try:
                return int(value)
            except ValueError:
                raise BadRequest(f"{name} 要是整數") from None

        return {
            "events": with_actor_names(service.events.query(
                limit=number("limit") or 100,
                before_id=number("before"),
                actor=request.args.get("actor") or None,
                action=request.args.get("action") or None,
                text=request.args.get("q") or None,
            ))
        }

    @app.get("/admin/v1/checks")
    def checks():
        from arthur_drive_host import tailscale

        items: list[dict[str, object]] = []

        def add(name: str, ok: bool | None, detail: str, fix: str | None = None) -> None:
            items.append({"name": name, "ok": ok, "detail": detail, "fix": fix})

        if service.storage is None:
            add("雲端資料夾", False, service.setup_problem or "還沒設定", "在阿舍雲管理選一個資料夾")
        else:
            usage = service.storage.usage_report()
            add("雲端資料夾", True, f"{settings.data_root}（硬碟剩 {rules.format_bytes(int(usage['disk_free']))}）")
            if service.awake is not None:
                supported = bool(service.awake.wake_supported)
                add(
                    "喚醒計時器",
                    supported,
                    "這台電腦支援用計時器從睡眠叫醒" if supported else "這台電腦不支援用計時器從睡眠叫醒",
                    None if supported else "時段開始時電腦要本來就醒著；或在電源選項裡允許喚醒計時器",
                )
        for check in tailscale.run_checks(
            settings.private_port, public_port=settings.public_port, public_enabled=settings.public_enabled
        ):
            add(f"Tailscale：{check.name}", check.ok, check.detail, check.fix)
        missing = [
            label
            for label, value in (
                ("你的 Google 帳號", settings.owner_email),
                ("Google 用戶端 ID", settings.google_client_id),
                ("網頁的網址", settings.web_url),
            )
            if not value
        ]
        if missing:
            add("網頁登入的設定", False, f"還沒填：{'、'.join(missing)}", "到「設定」頁填好")
        else:
            add("網頁登入的設定", True, f"擁有者 {settings.owner_email}，網頁 {settings.web_url}")
        add(
            "Windows 更新後自動登入",
            None,
            "阿舍雲在你登入 Windows 後才上線；更新後重新開機若停在登入畫面，雲端就不在",
            "設定 → 帳戶 → 登入選項 → 打開「使用我的登入資訊，在更新後自動完成裝置設定」",
        )
        result = {"checked_at": to_iso(service.clock()), "items": items}
        service.last_checks = result
        return result

    return app
