"""給你自己的程式用的 API（/api/v1）。

兩個入口都有這組 API：
- 私人入口：經由 tailscale serve 只對你自己的裝置開放。
- 公開入口：經由 Funnel 對網際網路開放，程式的裝置不必裝 Tailscale。只有在阿舍雲管理裡
  「允許從網際網路連」的程式能用，公開入口的總開關關著時也不能用。
  沒帶有效金鑰的請求全部加起來有每分鐘的上限，也不採用任何轉送來的身分標頭。
  有效的金鑰每一把也有每分鐘的上限。
  帶 Origin 的請求一律拒絕：程式不會帶，帶的是瀏覽器裡的網頁（網頁有自己的 API）。

每個請求先驗金鑰；程式只碰得到自己的根資料夾，設了空間上限的話最多用那麼多（兩個入口都算）。上傳分兩步：先 POST /api/v1/uploads 問「要不要傳、
放不放得下」（請求很小，被拒絕也不浪費），再 PUT 內容。PUT 本身也會在讀內容之前
再檢查一次，被拒絕時回 Connection: close，伺服器不會先把整包收完。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from flask import Flask, g, request
from werkzeug.exceptions import ClientDisconnected

from arthur_drive_host import PROTOCOL_VERSION, __version__
from arthur_drive_host.api_common import error, hold, install_common, read_json, send_file
from arthur_drive_host.authz import relative_to, scope
from arthur_drive_host.awake import schedule_report
from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import join_path, split_path
from arthur_drive_host.folder_quota import FolderLimit
from arthur_drive_host.limits import KeyedRateLimit, KeyedRejectionLog, RateLimit, RejectionLog
from arthur_drive_host.storage import CHUNK, SHA256_PATTERN, BadRequest, Forbidden, Incomplete
from arthur_drive_host.timeutil import to_iso

if TYPE_CHECKING:
    from arthur_drive_host.service import Service

log = logging.getLogger(__name__)

SERVICE_NAME = "arthur-drive"


def create_program_app(
    service: Service,
    *,
    public: bool = False,
    anonymous_per_minute: int = rules.ANONYMOUS_PER_MINUTE,
    key_per_minute: int = rules.KEY_PER_MINUTE,
    rejections_per_minute: int = rules.REJECTION_EVENTS_PER_MINUTE,
) -> Flask:
    """public=True 是公開入口上的那一份（見檔頭的說明）。"""
    app = Flask("arthur_drive_host.program_public" if public else "arthur_drive_host.program")
    install_common(app)
    storage = service.require_storage()
    folder_quotas = service.require_folder_quotas()
    anonymous = RateLimit(anonymous_per_minute)
    keys = KeyedRateLimit(key_per_minute)
    rejections = RejectionLog(service.events, rejections_per_minute)
    refusals = KeyedRejectionLog(service.events, rejections_per_minute)

    # ------------------------------------------------------------ 每個請求先驗金鑰

    @app.before_request
    def authenticate():
        g.body_consumed = False
        if public:
            refused = public_gate()
            if refused is not None:
                return refused
        scheme, _, key = request.headers.get("Authorization", "").partition(" ")
        principal = service.apps.authenticate(key.strip()) if scheme.lower() == "bearer" else None
        if principal is None and public:
            if not anonymous.allow():
                return error(429, "rate_limited", "請求太多，稍後再試", retry_after=anonymous.retry_after())
            rejections.record(
                "anonymous",
                request.path[:300],
                reason="bad_key",
                entrance="public",
                client=request.headers.get("User-Agent", "")[:200] or None,
            )
            return unauthorized()
        if principal is None:
            # 一直送錯的金鑰：跟公開入口一樣每分鐘最多記幾筆，其餘只計數、併進下一筆（tells_check 2026-12-18）。
            rejections.record(
                "anonymous",
                request.path[:300],
                reason="bad_key",
                client=request.headers.get("User-Agent", "")[:200] or None,
                # 只是參考：這台電腦上的程式也打得到這個入口，標頭可以自己填。長度跟其他欄位一樣設上限。
                tailnet_user=request.headers.get("Tailscale-User-Login", "")[:200] or None,
            )
            return unauthorized()
        if public and not keys.allow(principal.id):
            bucket = keys.bucket(principal.id)
            return error(429, "rate_limited", "請求太多，稍後再試", retry_after=bucket.retry_after())
        if public and not principal.public:
            refusals.record(principal.actor, request.path[:300], reason="public_not_allowed", entrance="public")
            return error(
                403,
                "public_not_allowed",
                "這個程式沒有被允許從網際網路連（在阿舍雲管理的「程式」頁打開「允許從網際網路連」）",
            )
        g.app = principal
        service.apps.touch(principal, request.headers.get("User-Agent"))
        if public and request.endpoint != "hello":
            hold(service.public_slots, ("others", rules.OTHERS_CONCURRENT))
        return None

    def heavy(kind: str) -> None:
        """很花時間的請求：公開入口上占一個名額到回應送完（跟網頁共用，見 rules.HEAVY_KINDS）。"""
        if public:
            hold(
                service.public_slots,
                ("heavy", rules.HEAVY_CONCURRENT),
                (("group", g.app.actor), rules.HEAVY_PER_GROUP),
                ((kind, g.app.actor), rules.HEAVY_KINDS[kind]),
            )

    def public_gate():
        if request.headers.get("Origin") is not None:
            rejections.record("anonymous", request.path[:300], reason="origin", entrance="public")
            return error(403, "origin_not_allowed", "程式的 API 不接受瀏覽器裡的網頁呼叫")
        if not service.settings.public_enabled:
            return error(503, "public_disabled", "阿舍雲的公開入口目前關閉中")
        return None

    def unauthorized():
        response = error(401, "unauthorized", "金鑰無效或已停用")
        response.headers["WWW-Authenticate"] = 'Bearer realm="arthur-drive"'
        return response

    def own_limits() -> list[FolderLimit]:
        """這個程式自己的空間上限（算它的整個根資料夾，加上從那裡刪掉、還在垃圾桶的）；沒設就是空的。"""
        return [] if g.app.quota_bytes is None else [FolderLimit(g.app.root, g.app.quota_bytes)]

    # ------------------------------------------------------------ 路由

    @app.get("/api/v1/hello")
    def hello():
        now = service.clock()
        report = schedule_report(service.settings, now=now)
        usage = storage.usage_report()
        return {
            "service": SERVICE_NAME,
            "protocol": PROTOCOL_VERSION,
            "host_version": __version__,
            "app": g.app.name,
            "entrance": "public" if public else "private",
            "root": join_path(g.app.root),
            "now": to_iso(now),
            "windows": report["windows"],
            "awake_until": report["awake_until"],
            "usage": {"used": usage["used"], "quota": usage["quota"], "over_quota": usage["over_quota"]},
        }

    @app.get("/api/v1/entries", defaults={"subpath": ""})
    @app.get("/api/v1/entries/<path:subpath>")
    def entries(subpath: str):
        relative = split_path(subpath)
        target = storage.resolve(scope(g.app, relative))
        if not relative and not target.exists:
            # 程式的根資料夾在第一次上傳時才會建立。
            return {"type": "dir", "path": "", "entries": []}
        if target.is_dir:
            return {"type": "dir", "path": join_path(relative), "entries": storage.list_dir(target)}
        entry = storage.describe(target)
        entry["path"] = join_path(relative)
        if request.args.get("sha256") == "1" and target.is_file:
            heavy("hash")
            entry["sha256"] = storage.file_hash(target)
        return entry

    @app.delete("/api/v1/entries/<path:subpath>")
    def delete(subpath: str):
        relative = split_path(subpath)
        if not relative:
            raise Forbidden("不能刪除程式的根資料夾")
        result = storage.delete(scope(g.app, relative), g.app.actor)
        return {"path": join_path(relative), "kind": result["kind"], "size": result["size"], "trashed": True}

    @app.post("/api/v1/uploads")
    def precheck():
        body = read_json()
        path, size, digest = body.get("path"), body.get("size"), body.get("sha256")
        if not isinstance(path, str) or not path.strip("/"):
            raise BadRequest("要給 path（檔案在程式根資料夾底下的位置）")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise BadRequest("size 要是 0 以上的整數")
        if not isinstance(digest, str) or not SHA256_PATTERN.match(digest):
            raise BadRequest("sha256 要是 64 個小寫十六進位字元")
        segments = scope(g.app, split_path(path))
        action = storage.precheck(segments, size, digest)
        if action == "identical":
            return {"action": "skip", "reason": "identical"}
        folder_quotas.check(segments, storage.cost(segments, size), own_limits())
        return {"action": "upload"}

    @app.put("/api/v1/content/<path:subpath>")
    def upload(subpath: str):
        relative = split_path(subpath)
        if not relative:
            raise BadRequest("要指定檔案的位置")
        if request.content_length is None or "chunked" in request.headers.get("Transfer-Encoding", "").lower():
            return error(411, "length_required", "上傳要帶 Content-Length（不接受 chunked）")
        digest = request.headers.get("X-Arthur-Sha256", "").strip().lower()
        if not SHA256_PATTERN.match(digest):
            raise BadRequest("上傳要帶 X-Arthur-Sha256（內容的 SHA-256，64 個十六進位字元）")
        heavy("upload")
        segments, size = scope(g.app, relative), request.content_length
        # 跟網頁的上傳一樣：讀內容之前先預留；內容跟位置上的一樣時不會多用空間、不擋，但提交時再看一次
        # （收內容的期間，位置上的檔案可能被刪掉或換掉，這次存進去就會多用空間）。
        limits, cost = own_limits(), storage.cost(segments, size)
        limited = bool(limits) and not storage.is_identical(segments, size, digest)
        recheck = None if limited or not limits else (lambda: folder_quotas.check(segments, cost, limits))
        with folder_quotas.reservation(segments, cost, limits) if limited else contextlib.nullcontext():
            result = receive_upload(
                service, segments, size, digest, g.app.actor, before_store=recheck, from_internet=public
            )
        status = 201 if result["state"] == "created" else 200
        return {
            "path": relative_to(g.app, segments),
            "size": result["size"],
            "sha256": result["sha256"],
            "mtime": result["mtime"],
            "state": result["state"],
        }, status

    @app.get("/api/v1/content/<path:subpath>")
    def download(subpath: str):
        relative = split_path(subpath)
        target = storage.resolve(scope(g.app, relative))
        heavy("download")
        handle = storage.open_read(target)
        response = send_file(service, handle, relative[-1])
        # 只記真的送出內容的下載。HEAD、304（內容沒變）、416 沒有送內容，不記；
        # 從中斷處續傳（206）是又送了一次內容，照樣算一次。
        if request.method == "GET" and response.status_code in (200, 206):
            service.events.record_repeat(g.app.actor, "download", target.display, size=target.size)
        return response

    return app


def receive_upload(
    service: Service,
    segments: tuple[str, ...],
    size: int,
    digest: str | None,
    actor: str,
    *,
    make_parents: bool = True,
    overwrite: bool = True,
    before_commit: Callable[[], object] | None = None,
    before_store: Callable[[], object] | None = None,
    from_internet: bool = False,
) -> dict[str, object]:
    """收下請求內容、核對、存進正式位置（三個入口的上傳都走這裡）。

    begin_upload 在讀任何內容之前就檢查位置與空間；被拒絕時請求內容還沒讀，回應會帶 Connection: close。
    before_commit：內容收完、存進去之前呼叫（丟例外就不存）。慢的上傳可能傳了很久，
    這段期間分享被收回、人被停用、登出，都要在存進去之前擋下來。
    before_store：確定內容會變動、存進去之前，在這個位置的鎖裡呼叫（丟例外就不存）。
    from_internet：經由網際網路、不是擁有者放的，見 Storage.begin_upload。
    """
    storage = service.require_storage()
    stream = request.stream
    with service.activity.transfer(), storage.begin_upload(
        segments, size, digest, actor, make_parents=make_parents, overwrite=overwrite, from_internet=from_internet
    ) as job:
        job.before_store = before_store
        remaining = size
        try:
            while remaining > 0:
                chunk = stream.read(min(CHUNK, remaining))
                if not chunk:
                    break
                job.write(chunk)
                remaining -= len(chunk)
        except (OSError, ClientDisconnected) as exc:
            raise Incomplete("上傳中斷：連線斷了，或太久沒有收到資料") from exc
        g.body_consumed = remaining == 0
        if before_commit is not None and remaining == 0:
            before_commit()
        return job.commit()
