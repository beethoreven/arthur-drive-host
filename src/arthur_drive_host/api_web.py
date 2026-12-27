"""公開入口：給網頁用的 API（/web/v1），經由 Tailscale Funnel 對網際網路開放。

這個入口裡只有網頁需要的路由，程式的金鑰與管理入口的路由根本不在這裡。假設網址
人人知道：
- 不用登入就碰得到的只有 ping、登入、登入狀態，以及拿著公開連結、不公開連結（再要登入）或一次性下載票的請求。
  不公開的連結要同時帶連結的隨機碼與登入憑證；沒有被分享任何東西的帳號，只有拿著不公開連結時才登入得了。
  可以編輯的（不公開）連結能上傳與刪除，受資料夾的上限限制（上傳前與上傳時各查一次，正在傳的先算進去）。
- 沒帶有效登入憑證或連結的請求，全部加起來有每分鐘的上限；被拒絕的寫進活動紀錄也有上限（有身分的每個身分各算）。
  預檢（OPTIONS）與拿著有效下載票的請求不算在內：它們不碰資料庫，算進去的話，一次上傳幾百個檔案
  （每個網址各一次預檢）、或有人一直亂送請求用光額度，已經登入的人每個動作都會卡住。
- 擁有者以外的請求同時處理中的也有上限，很花時間的（縮圖、搜尋、下載、上傳等）每個人、每條連結另外有上限；
  滿了立刻回 503 busy（見 rules.OTHERS_CONCURRENT 一帶）。名額占到回應整個送完為止。
- 上傳在讀任何內容之前就驗身分、驗權限、查空間，被拒絕時關掉連線，不先把整包收下來。
- 只接受設定好的網頁來源（CORS）；不用 cookie；不信任任何轉送來的身分標頭。
- 檔案回應一律 nosniff 與 Content-Security-Policy: sandbox。下載強制存檔；預覽只給
  rules.PREVIEW_TYPES 裡的類型，類型由服務自己的對照表決定。
- 下載用一次性的票（60 秒、只能用一次、綁定一個檔案），登入憑證不會出現在網址裡。
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
from typing import TYPE_CHECKING
from urllib.parse import unquote

from flask import Flask, Response, g, request

from arthur_drive_host import __version__
from arthur_drive_host.access import (
    DELETE,
    LINK_SPACE,
    MANAGE,
    OWNER_SPACE,
    OWNER_SPACE_NAME,
    READ,
    SHARE_SPACE_PREFIX,
    WRITE,
    ITEM_NOT_FOUND_MESSAGE,
    Grant,
    ItemNotFound,
    NoAccess,
    Principal,
)
from arthur_drive_host.api_common import error, etag_for, hold, install_common, read_json, record_if_sent, send_file
from arthur_drive_host.api_program import receive_upload
from arthur_drive_host.auth_google import LoginRejected, LoginUnavailable
from arthur_drive_host.awake import schedule_report
from arthur_drive_host.core import rules
from arthur_drive_host.core.paths import join_path, split_path
from arthur_drive_host.db import BATCH, EVENT_CONTEXT, Batch
from arthur_drive_host.limits import KeyedRateLimit, KeyedRejectionLog, RateLimit, RejectionLog, Tickets, address_key
from arthur_drive_host.resumable import Pending
from arthur_drive_host.thumbs import NoThumbnail
from arthur_drive_host.storage import (
    SHA256_PATTERN,
    BadRequest,
    BlockedType,
    Busy,
    Conflict,
    Forbidden,
    NotFound,
    StorageError,
    TooLarge,
)

if TYPE_CHECKING:
    from arthur_drive_host.folder_quota import FolderLimit
    from arthur_drive_host.service import Service

log = logging.getLogger(__name__)

ALLOWED_HEADERS = (
    "Authorization, Content-Type, X-Arthur-Link, X-Arthur-Sha256, X-Arthur-Overwrite, Upload-Offset, "
    "X-Arthur-Batch, X-Arthur-Batch-Root"
)
EXPOSED_HEADERS = "Retry-After, X-Arthur-Mtime, Upload-Offset, Upload-Length"
RESUMABLE_CONTENT_TYPE = "application/offset+octet-stream"
BATCH_ID = re.compile(r"^[0-9A-Za-z-]{8,64}$")
BATCH_ROOT_MAX = 2000
LOCAL_ADDRESSES = ("127.0.0.1", "::1")
ARCHIVE_ROOT_NAME = "阿舍雲"
QUICK_ENDPOINTS = ("ping", "me", "link_info", "logout", "archive_status")
"""不算在「同時最多幾個」裡：很快就回，而且網頁打開時、打包等進度時都靠它們，剛好滿的時候不該整個不能用。"""


class Unauthorized(StorageError):
    status, code = 401, "unauthorized"


class LoginRequired(StorageError):
    """不公開的連結：要先用 Google 帳號登入。"""

    status, code = 401, "login_required"


class LinkInvalid(StorageError):
    status, code = 404, "link_invalid"


class TicketInvalid(StorageError):
    status, code = 404, "ticket_invalid"


class RateLimited(StorageError):
    status, code = 429, "rate_limited"


class LoginNotReady(StorageError):
    status, code = 503, "login_not_configured"


class LoginFailed(StorageError):
    status, code = 503, "login_unavailable"


class PreviewUnsupported(StorageError):
    status, code = 415, "preview_unsupported"


class ThumbnailUnavailable(StorageError):
    status, code = 415, "no_thumbnail"


def create_web_app(
    service: Service,
    *,
    anonymous_per_minute: int = rules.ANONYMOUS_PER_MINUTE,
    anonymous_per_ip: int = rules.ANONYMOUS_PER_IP_PER_MINUTE,
    link_per_minute: int = rules.LINK_PER_MINUTE,
    login_per_minute: int = rules.LOGIN_PER_MINUTE,
    login_per_ip: int = rules.LOGIN_PER_IP_PER_MINUTE,
    login_per_account: int = rules.LOGIN_PER_ACCOUNT_PER_MINUTE,
    account_per_minute: int = rules.ACCOUNT_PER_MINUTE,
    rejections_per_minute: int = rules.REJECTION_EVENTS_PER_MINUTE,
) -> Flask:
    app = Flask("arthur_drive_host.web")
    install_common(app)
    storage = service.require_storage()
    access = service.require_access()
    settings = service.settings
    anonymous = RateLimit(anonymous_per_minute)
    anonymous_ips = KeyedRateLimit(anonymous_per_ip)
    link_limits: dict[int, RateLimit] = {}
    link_limits_lock = threading.Lock()
    logins = RateLimit(login_per_minute)
    login_ips = KeyedRateLimit(login_per_ip)
    login_accounts = KeyedRateLimit(login_per_account)
    accounts = KeyedRateLimit(account_per_minute)
    forwarding_reported = threading.Event()
    rejections = RejectionLog(service.events, rejections_per_minute)
    refusals = KeyedRejectionLog(service.events, rejections_per_minute)
    tickets = Tickets(rules.TICKET_TTL.total_seconds())
    folder_quotas = service.require_folder_quotas()
    resumable = service.require_resumable()
    thumbnails = service.require_thumbnails()
    archives = service.require_archives()
    slots = service.public_slots

    # ------------------------------------------------------------ 每個請求的前後

    def visitor_address() -> str:
        """訪客的位址，IPv6 是網段（照位址計數用，不拿來決定權限）。見 limits.py 開頭的說明。"""
        remote = request.remote_addr or ""
        if remote in LOCAL_ADDRESSES:
            forwarded = [part.strip() for part in request.headers.get("X-Forwarded-For", "").split(",") if part.strip()]
            if forwarded and (key := address_key(forwarded[-1])) is not None:
                return key
        return address_key(remote) or remote

    @app.before_request
    def report_forwarding() -> None:
        """服務每次啟動後的第一個公開請求：記下轉送進來時帶了哪些標頭（只記名稱與位址的數目，不記位址）。
        沒登入的上限照 X-Forwarded-For 最右邊的位址各算（見 limits.py）；這一行用來確認 Funnel 真的有帶。"""
        if forwarding_reported.is_set():
            return
        forwarding_reported.set()
        found = {}
        for name in ("X-Forwarded-For", "Forwarded", "X-Real-IP", "X-Forwarded-Proto", "X-Forwarded-Host"):
            value = request.headers.get(name)
            if value is not None:
                found[name] = len([part for part in value.split(",") if part.strip()])
        tailscale = sorted(name for name in request.headers.keys() if name.lower().startswith("tailscale-"))
        log.info("公開入口的轉送標頭：%s；Tailscale 標頭：%s；連進來的位址是%s",
                 found or "沒有", tailscale or "沒有", "本機" if request.remote_addr in LOCAL_ADDRESSES else "其他")

    @app.before_request
    def gate():
        platform = rules.app_platform(request.headers.get("User-Agent"))
        g.event_context = EVENT_CONTEXT.set({"via": "app", "app_os": platform} if platform else None)
        g.body_consumed = False
        g.principal = None
        g.problem = None
        g.origins = settings.allowed_origins
        origin = request.headers.get("Origin")
        if origin is not None and origin not in g.origins:
            rejections.record("anonymous", request.path[:300], reason="origin", origin=origin[:200])
            return error(403, "origin_not_allowed", "這個網頁不能使用阿舍雲（網頁的來源沒有在阿舍雲管理裡登記）")
        if request.method == "OPTIONS":
            # 預檢不帶登入憑證，也不碰資料庫與磁碟：不算在沒登入的次數上限裡（見檔頭的說明）。
            response = Response(status=204)
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE"
            response.headers["Access-Control-Allow-Headers"] = ALLOWED_HEADERS
            response.headers["Access-Control-Max-Age"] = "600"
            return response
        if not settings.public_enabled:
            return error(503, "public_disabled", "阿舍雲的公開入口目前關閉中")
        if request.endpoint != "ping":
            minimum = settings.min_app_version
            if minimum and rules.app_too_old(request.headers.get("User-Agent"), minimum):
                return error(426, "app_too_old", f"這個版本的阿舍雲端硬碟太舊了，請更新到 {minimum} 以上", extra={"min": minimum})
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        token = token.strip() if scheme.lower() == "bearer" else ""
        code = request.headers.get("X-Arthur-Link", "").strip()
        if code and request.endpoint != "login":
            # 帶了連結就是經由連結（登入憑證只有不公開的連結才用到）。
            link = service.links.by_code(code)
            if link is None:
                g.problem = "link_invalid"
            else:
                with link_limits_lock:
                    limit = link_limits.setdefault(link.id, RateLimit(link_per_minute))
                if not limit.allow():
                    return error(429, "rate_limited", "這條連結的請求太多，稍後再試", retry_after=limit.retry_after())
                if not link.signed_in:
                    g.principal = access.link_principal(link)
                    return None
                session = service.sessions.authenticate(token) if token else None
                if session is None:
                    g.problem = "session_invalid" if token else "login_required"
                elif service.people.disabled(session.email):
                    g.problem = "account_disabled"
                else:
                    g.principal = access.link_principal(link, email=session.email, session_id=session.id)
                return None
        elif token:
            session = service.sessions.authenticate(token)
            if session is None:
                g.problem = "session_invalid"
            elif service.people.disabled(session.email):
                g.problem = "account_disabled"
            else:
                g.principal = access.user_principal(session.email, session_id=session.id)
                # 每個帳號各自的上限（先驗過憑證才算：亂送的憑證不會吃掉別人的額度）。擁有者不受限。
                if not g.principal.is_owner and not accounts.allow(session.email):
                    bucket = accounts.bucket(session.email)
                    return error(429, "rate_limited", "請求太多，稍後再試", retry_after=bucket.retry_after())
                return None
        elif request.endpoint == "download" and tickets.valid(str((request.view_args or {}).get("code", ""))):
            # 拿著有效下載票：票只發給登入的人與連結，數量也有上限，不算在沒登入的次數裡。
            return None
        if request.endpoint in ("login", "ping"):
            # 登入有自己的上限（每個帳號各算），ping 不碰磁碟與資料庫：都不算在沒登入的共用上限裡，
            # 不然任何人一直送沒有憑證的請求，就讓所有人都登入不了、網頁也以為服務不在線上。
            return None
        ip_bucket = anonymous_ips.bucket(visitor_address())
        if not ip_bucket.allow():
            return error(429, "rate_limited", "請求太多，稍後再試", retry_after=ip_bucket.retry_after())
        if not anonymous.allow():
            return error(429, "rate_limited", "請求太多，稍後再試", retry_after=anonymous.retry_after())
        return None

    @app.before_request
    def take_turn() -> None:
        """擁有者以外的請求占一個名額，直到回應送完。下載在知道是誰之後才算（見 download）：只憑一次性的票，
        這裡看不出是不是擁有者。"""
        if request.endpoint == "download" or request.endpoint in QUICK_ENDPOINTS:
            return
        if g.principal is None:
            hold(slots, ("others", rules.OTHERS_CONCURRENT), ("anonymous", rules.ANONYMOUS_CONCURRENT))
        elif not g.principal.is_owner:
            hold(slots, ("others", rules.OTHERS_CONCURRENT))

    def heavy_slots(principal: Principal, kind: str) -> list[tuple[object, int]]:
        """很花時間的請求要占的名額：全部加起來、同一條連結或帳號、同一個人的這一種。
        公開連結沒有登入，照訪客位址分：好幾個人一起打開同一本相簿時，各有各的份。"""
        group = f"link:{principal.link.id}" if principal.link is not None else principal.actor
        person = principal.actor if principal.email else (principal.actor, visitor_address())
        return [
            ("heavy", rules.HEAVY_CONCURRENT),
            (("group", group), rules.HEAVY_PER_GROUP),
            ((kind, person), rules.HEAVY_KINDS[kind]),
        ]

    def heavy(principal: Principal, kind: str) -> None:
        if not principal.is_owner:
            hold(slots, *heavy_slots(principal, kind))

    def check_download_room(principal: Principal) -> None:
        """換下載票時先看還有沒有名額：這時回忙碌，網頁顯示得出原因；等到真的下載才拒絕，票已經用掉了。"""
        if not principal.is_owner and not slots.room(*heavy_slots(principal, "download")):
            raise Busy("同時下載的太多了，請等前面的下載完再試", retry_after=rules.BUSY_RETRY_SECONDS)

    @app.teardown_request
    def forget_event_context(_exc: BaseException | None) -> None:
        token = g.pop("event_context", None)
        if token is not None:
            with contextlib.suppress(ValueError):
                EVENT_CONTEXT.reset(token)

    @app.after_request
    def cors(response: Response) -> Response:
        origin = request.headers.get("Origin")
        if origin is not None and origin in g.get("origins", ()):
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Expose-Headers"] = EXPOSED_HEADERS
        response.headers["Vary"] = "Origin"
        return response

    def require_principal(*, sessions_only: bool = False) -> Principal:
        principal: Principal | None = g.principal
        if principal is not None and not (sessions_only and principal.kind == "link"):
            return principal
        problem = g.problem or "no_credentials"
        rejections.record("anonymous", request.path[:300], reason=problem)
        if problem == "link_invalid":
            raise LinkInvalid("連結無效、已停用或已過期")
        if problem == "login_required":
            raise LoginRequired("這個連結要登入才能看")
        if problem == "account_disabled":
            raise NoAccess("你的帳號已被停用")
        if problem == "session_invalid":
            raise Unauthorized("登入已失效，請重新登入")
        raise Unauthorized("請先登入")

    def authorize(principal: Principal, space: str, relative: tuple[str, ...], action: str) -> Grant:
        try:
            grant = access.authorize(principal, space, relative, action)
        except (Forbidden, BadRequest) as exc:
            refusals.record(principal.actor, f"{space}:{join_path(relative)}"[:300], reason=exc.code, attempted=action)
            raise
        g.base = grant.base
        return grant

    def schedule() -> dict[str, object]:
        return schedule_report(settings, now=service.clock())

    def space_name(principal: Principal, space: str) -> str:
        if space == OWNER_SPACE:
            return OWNER_SPACE_NAME
        if principal.link is not None:
            return principal.link.name
        for item in access.spaces(principal):
            if item["id"] == space:
                return str(item["name"])
        return ""

    def describe(grant: Grant, principal: Principal, space: str) -> dict[str, object]:
        target = storage.resolve(grant.segments)
        name = grant.relative[-1] if grant.relative else space_name(principal, space)
        if target.is_dir:
            entries = storage.list_dir(target)
            for entry in entries:
                entry["preview"] = _preview_kind(str(entry["name"])) if entry["type"] == "file" else None
            return {"type": "dir", "name": name, "path": join_path(grant.relative), "role": grant.role, "entries": entries}
        entry = storage.describe(target)
        entry.update(
            name=name,
            path=join_path(grant.relative),
            role=grant.role,
            preview=_preview_kind(target.segments[-1]) if target.segments else None,
        )
        return entry

    def limit_scope(principal: Principal, space: str) -> tuple[bool, str | None]:
        """要守哪些資料夾上限：(涵蓋的可以編輯的連結, 這個人涵蓋的分享)。擁有者不受限。

        經由連結（space 是 link）一律守涵蓋的連結上限：被分享的人經由連結進來、分享給的權限比連結高時，
        權限取分享的，但連結的上限照樣算，分享的上限也算。"""
        if principal.is_owner:
            return False, None
        return space == LINK_SPACE, principal.email or None

    def upload_limits(principal: Principal, space: str, grant: Grant) -> list[FolderLimit]:
        if principal.is_owner or grant.role == rules.OWNER:
            return []
        via_link, email = limit_scope(principal, space)
        return folder_quotas.limits_for(grant.segments, via_link=via_link, share_email=email)

    def folder_quota(principal: Principal, space: str, relative: tuple[str, ...] = ()) -> dict[str, int] | None:
        """目前所在的資料夾（space＋relative）剩下最少的那一個資料夾上限（能上傳的人才給）。
        照目前的資料夾算：從上層的分享進來、到了底下另一筆設了上限的分享裡，也看得到那個上限。"""
        if principal.is_owner:
            return None
        try:
            grant = access.authorize(principal, space, relative, READ)
        except (Forbidden, BadRequest):
            return None
        if grant.role != rules.EDITOR:
            return None
        return folder_quotas.tightest(upload_limits(principal, space, grant))

    resumable_batches: dict[str, Batch] = {}
    resumable_batches_lock = threading.Lock()

    def request_batch(grant: Grant) -> Batch | None:
        """這個請求屬於哪一批（X-Arthur-Batch 與 X-Arthur-Batch-Root）。沒帶、格式不對、或那一批的資料夾
        不在這個檔案的上層，都當成沒帶（照舊每個檔案一筆，不拒絕請求）。"""
        batch_id = request.headers.get("X-Arthur-Batch", "").strip()
        raw_root = request.headers.get("X-Arthur-Batch-Root")
        if not batch_id or raw_root is None or not BATCH_ID.match(batch_id) or len(raw_root) > BATCH_ROOT_MAX:
            return None
        try:
            root = split_path(unquote(raw_root.strip(), errors="strict"))
        except (StorageError, UnicodeDecodeError, ValueError):
            return None
        relative = grant.relative
        if len(root) >= len(relative) or relative[: len(root)] != root:
            return None
        return Batch(batch_id, join_path((*grant.base, *root)))

    @contextlib.contextmanager
    def in_batch(batch: Batch | None):
        token = BATCH.set(batch)
        try:
            yield
        finally:
            BATCH.reset(token)

    # ------------------------------------------------------------ 不用登入

    @app.get("/web/v1/ping")
    def ping():
        client_id = settings.google_client_id
        return {
            "service": "arthur-drive",
            "version": __version__,
            "google_client_id": client_id,
            "login_ready": bool(client_id and settings.owner_email),
            # App 打開時看這個：自己的版本比較低就請使用者更新（ping 本身永遠不擋）。
            "min_app_version": settings.min_app_version,
        }

    @app.post("/web/v1/auth/login")
    def login():
        # 先算位址自己的：被它擋下的不用掉全域的額度。
        visitor = visitor_address()
        if not login_ips.allow(visitor):
            raise RateLimited("登入的次數太多，稍後再試", retry_after=login_ips.bucket(visitor).retry_after())
        if not logins.allow():
            raise RateLimited("登入的次數太多，稍後再試", retry_after=logins.retry_after())
        body = read_json(rules.LOGIN_BODY_LIMIT)
        credential = body.get("credential")
        client_id = settings.google_client_id
        if not client_id or not settings.owner_email:
            raise LoginNotReady("阿舍雲還沒設定 Google 登入")
        audiences = settings.login_audiences()
        if not isinstance(credential, str) or not credential:
            raise BadRequest("要給 credential（Google 的登入憑證）")
        try:
            identity = service.google_verifier(credential, audiences[0] if len(audiences) == 1 else audiences)
        except LoginRejected as exc:
            rejections.record("anonymous", request.path, reason="bad_credential")
            raise Unauthorized(str(exc)) from None
        except LoginUnavailable as exc:
            log.warning("登入時驗證不了 Google 的憑證：%s", exc)
            raise LoginFailed("暫時連不到 Google 驗證登入，稍後再試", retry_after=30) from None
        email = identity.email
        actor = f"web:{email}"
        if not login_accounts.allow(email):
            raise RateLimited("這個帳號登入的次數太多，稍後再試", retry_after=login_accounts.bucket(email).retry_after())
        # 從不公開的連結登入：帳號沒有被分享任何東西也可以登入，登入後只看得到那條連結（以及分享給他的）。
        code = request.headers.get("X-Arthur-Link", "").strip() or str(body.get("link") or "").strip()
        via_link = service.links.by_code(code) if code else None
        if via_link is not None and not via_link.signed_in:
            via_link = None
        if service.people.disabled(email):
            service.events.record(actor, "rejected", None, reason="account_disabled", attempted="login")
            raise NoAccess("你的帳號已被停用")
        if via_link is None and not access.has_any_access(email):
            service.events.record(actor, "rejected", None, reason="no_access", attempted="login")
            raise NoAccess("這個 Google 帳號沒有被分享任何項目")
        if not service.people.bind_identity(email, identity.subject):
            service.events.record(actor, "rejected", None, reason="identity_changed", attempted="login")
            raise NoAccess(
                "這個 Google 帳號跟第一次登入阿舍雲時的不是同一個（同一個地址可能換了人）。"
                "如果確定是你本人，請擁有者在阿舍雲管理的「人員」頁重設這個帳號。"
            )
        first_time = email not in service.people.rows()
        service.people.logged_in(email, identity.name)
        client = request.headers.get("User-Agent")
        session, token = service.sessions.create(email, client)
        # 建好之後再查一次：停用是「先記停用、再收回所有登入」，剛好夾在上面的檢查與建憑證之間時，
        # 這張憑證會在收回之後才出現；這裡看得到停用，就自己收回。
        if service.people.disabled(email):
            service.sessions.revoke(session.id)
            raise NoAccess("你的帳號已被停用")
        principal = access.user_principal(email, session_id=session.id)
        link_id = via_link.id if via_link is not None else None
        if first_time:
            service.events.record(actor, "first_login", via_link.path if via_link else None, link=link_id)
        service.events.record(
            actor, "login", via_link.path if via_link else None, client=(client or "")[:200] or None, link=link_id
        )
        return {"token": token, "email": email, "name": identity.name, "role": principal.kind}

    @app.post("/web/v1/auth/logout")
    def logout():
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() == "bearer" and token.strip():
            service.sessions.revoke_token(token.strip())
        return {"ok": True}

    @app.post("/web/v1/auth/logout-all")
    def logout_all():
        """登出這個帳號的所有裝置（手機掉了、在別人的電腦登入過）。這個請求用的憑證也一起作廢。"""
        principal = require_principal()
        if not principal.email:
            raise BadRequest("公開連結沒有登入，不用登出")
        revoked = service.sessions.revoke_all(principal.email)
        service.events.record(principal.actor, "logout_all", None, sessions=revoked)
        return {"ok": True, "revoked": revoked}

    # ------------------------------------------------------------ 身分與起點

    @app.get("/web/v1/me")
    def me():
        principal = require_principal(sessions_only=True)
        spaces = access.spaces(principal)
        if not spaces:
            raise NoAccess("你目前沒有可以看的項目（分享可能已被收回）")
        return {"email": principal.email, "role": principal.kind, "spaces": spaces, "schedule": schedule()}

    @app.get("/web/v1/link")
    def link_info():
        principal = require_principal()
        link = principal.link
        if link is None:
            raise BadRequest("要帶連結的隨機碼")
        service.links.opened(link)
        # 不公開的連結每次被打開都記下是誰（actor 帶信箱）：阿舍雲管理的「誰打開過」讀這裡。
        # 同一個人一直打開：10 分鐘內併成一筆，記次數（見 Events.record_repeat）。
        if principal.email:
            service.events.record_repeat(principal.actor, "link_open", link.path, email=principal.email)
        else:
            service.events.record_repeat(principal.actor, "link_open", link.path)
        effective = access.authorize(principal, LINK_SPACE, (), READ).role
        return {
            "space": LINK_SPACE,
            "name": link.name,
            "kind": link.kind,
            "access": link.access,
            "email": principal.email,
            "role": rules.EDITOR if effective == rules.OWNER else effective,
            "expires_at": link.expires_at,
            "quota": folder_quota(principal, LINK_SPACE),
            "schedule": schedule(),
        }

    @app.get("/web/v1/shares/<int:share_id>/location")
    def share_location(share_id: int):  # share_id：分享那一組的編號（#space=s<編號>）
        """不是那一組成員的人打開舊的分享網址（#space=s<編號>）時，網頁問這裡要從哪裡打開：擁有者拿到雲端硬碟裡的
        位置；其他人照那筆分享現在的位置、用自己的權限找（跟 #item= 一樣，只給自己看得到的空間與路徑）。"""
        principal = require_principal(sessions_only=True)
        members = service.shares.group(share_id)  # 網址裡的編號是那一組的編號
        if principal.kind != "owner":
            # 不是這一組成員的人打開舊的分享網址（#space=s<編號>）：照那筆分享現在的位置，用他自己的權限找
            # 要從哪個空間進去（跟 #item= 一樣）。看不到就是同一句「找不到」，不透露那筆分享存不存在。
            active = [member for member in members if member.active]
            if not active:
                raise ItemNotFound(ITEM_NOT_FOUND_MESSAGE)
            share = active[0]
            return {**access.place(principal, share.segments), "kind": share.kind, "active": True}
        if not members:
            raise NotFound("沒有這一筆分享（可能已經收回）")
        share = members[0]
        return {"space": OWNER_SPACE, "path": share.path, "kind": share.kind, "active": any(m.active for m in members)}

    # ------------------------------------------------------------ 檔案

    @app.get("/web/v1/spaces/<space>/entries", defaults={"subpath": ""})
    @app.get("/web/v1/spaces/<space>/entries/<path:subpath>")
    def entries(space: str, subpath: str):
        principal = require_principal()
        grant = authorize(principal, space, split_path(subpath), READ)
        listing = describe(grant, principal, space)
        quota = folder_quota(principal, space, grant.relative if listing.get("type") == "dir" else grant.relative[:-1])
        if quota is not None:
            listing["quota"] = quota
        if space != LINK_SPACE and principal.kind != "link":
            # 目前位置的網址代號（網址列一律顯示 #item=<代號>，隨時可以直接複製給別人）。經由連結的不給：
            # 網址列留著連結的網址。
            with contextlib.suppress(StorageError):
                listing["item"] = service.items.code_for(grant.segments)
        return listing

    @app.post("/web/v1/spaces/<space>/item", defaults={"subpath": ""})
    @app.post("/web/v1/spaces/<space>/item/<path:subpath>")
    def item_code(space: str, subpath: str):
        """這個位置（例如預覽中的檔案）的網址代號，還沒有就建一個。經由連結的不給。"""
        principal = require_principal(sessions_only=True)
        grant = authorize(principal, space, split_path(subpath), READ)
        return {"item": service.items.code_for(grant.segments)}

    @app.get("/web/v1/items/<code>")
    def open_item(code: str):
        """網址 #item=<代號> 對這個人要怎麼打開：{space, path, kind, role}。不存在、不見了、在垃圾桶、沒有權限，
        一律同一個 404 與同一句話。要登入（經由連結的請求不算）；帳號停用只說停用。"""
        principal = require_principal(sessions_only=True)
        try:
            place = access.open_item(principal, code)
        except ItemNotFound:
            refusals.record(principal.actor, None, reason="item_not_found", attempted=READ)
            raise
        return place

    # 同時只讓幾個在掃磁碟。擁有者與其他人分開算：其他人用完時，擁有者照樣能用。
    stats_slots = {is_owner: threading.BoundedSemaphore(2) for is_owner in (True, False)}
    search_slots = {is_owner: threading.BoundedSemaphore(4) for is_owner in (True, False)}

    @app.get("/web/v1/spaces/<space>/stats", defaults={"subpath": ""})
    @app.get("/web/v1/spaces/<space>/stats/<path:subpath>")
    def stats(space: str, subpath: str):
        """資料夾資訊：總大小、所有層的資料夾數與檔案數。大的資料夾要掃一陣子，所以不放在清單裡。"""
        principal = require_principal()
        grant = authorize(principal, space, split_path(subpath), READ)
        heavy(principal, "stats")
        # 大資料夾要掃到一分鐘，同時只讓兩個在跑，免得一直按把磁碟拖慢；排不到就請對方稍後再試。
        turn = stats_slots[principal.is_owner]
        if not turn.acquire(timeout=10):
            raise Busy("正在計算別的資料夾，請稍後再試")
        try:
            result = storage.stats(storage.resolve(grant.segments))
        finally:
            turn.release()
        return {"path": join_path(grant.relative), **result}

    @app.get("/web/v1/spaces/<space>/search", defaults={"subpath": ""})
    @app.get("/web/v1/spaces/<space>/search/<path:subpath>")
    def search(space: str, subpath: str):
        """在這個資料夾與所有子資料夾裡找名稱。q 是要找的文字；結果的 path 相對於空間（跟清單一樣）。"""
        principal = require_principal()
        query = request.args.get("q", "")
        if len(query) > 200:
            raise BadRequest("搜尋的文字太長了")
        grant = authorize(principal, space, split_path(subpath), READ)
        heavy(principal, "search")
        # 一次最多找 10 秒：同時只讓幾個在找，免得一直按把磁碟拖慢。
        turn = search_slots[principal.is_owner]
        if not turn.acquire(timeout=10):
            raise Busy("正在找別的東西，請稍後再試")
        try:
            found = storage.search(storage.resolve(grant.segments), query)
        finally:
            turn.release()
        for item in found["results"]:
            item["path"] = join_path([*grant.relative, str(item["path"])])
            item["preview"] = _preview_kind(str(item["name"])) if item["type"] == "file" else None
        return found

    @app.get("/web/v1/spaces/<space>/content", defaults={"subpath": ""})
    @app.get("/web/v1/spaces/<space>/content/<path:subpath>")
    def preview(space: str, subpath: str):
        principal = require_principal()
        grant = authorize(principal, space, split_path(subpath), READ)
        target = storage.resolve(grant.segments)
        name = target.segments[-1] if target.segments else ""
        kind = rules.preview_type(name)
        if kind is None:
            raise PreviewUnsupported("這種檔案不能在網頁上預覽，請下載")
        if not target.is_file:
            raise Conflict("這是資料夾，不是檔案")
        if target.size > rules.PREVIEW_LIMITS[kind[0]]:
            raise TooLarge("檔案太大，不能在網頁上預覽，請下載")
        heavy(principal, "preview")
        return record_if_sent(
            send_file(service, storage.open_read(target), name, mimetype=kind[1], attachment=False),
            lambda: service.events.record_repeat(principal.actor, "preview", target.display, size=target.size),
        )

    @app.get("/web/v1/spaces/<space>/thumbnail/<path:subpath>")
    def thumbnail(space: str, subpath: str):
        """大圖示模式的縮圖（長邊 320px 的 WebP）。權限跟預覽一樣；做不出來回 415 no_thumbnail。不記活動紀錄。"""
        principal = require_principal()
        grant = authorize(principal, space, split_path(subpath), READ)
        target = storage.resolve(grant.segments)
        if not target.is_file:
            raise ThumbnailUnavailable("這不是檔案")
        try:
            st = os.stat(target.path)
        except OSError:
            raise NotFound("找不到這個檔案") from None
        etag = etag_for(st)
        headers = {"ETag": f'"{etag}"', "Cache-Control": "private, max-age=86400"}
        if etag in [tag.strip().strip('"').removeprefix("W/").strip('"') for tag in request.headers.get("If-None-Match", "").split(",")]:
            return Response(status=304, headers=headers)
        try:
            data = thumbnails.cached(grant.segments, st.st_size, st.st_mtime_ns)
            if data is None:  # 做過的直接給，不占名額
                heavy(principal, "thumbnail")
                data = thumbnails.get(grant.segments, target.path, st.st_size, st.st_mtime_ns)
        except NoThumbnail:
            raise ThumbnailUnavailable("這個檔案沒有縮圖") from None
        response = Response(data, mimetype="image/webp", headers=headers)
        response.headers["Content-Security-Policy"] = "sandbox"
        return response

    # ------------------------------------------------------------ 打包下載（網頁一次下載很多個）

    def zip_name(principal: Principal, space: str, grant: Grant) -> str:
        """好幾個一起打包時用所在資料夾的名稱（只打包一個資料夾時用它自己的，見 Archives.start）。"""
        if grant.relative:
            name = grant.relative[-1]
        elif space == OWNER_SPACE:
            name = ARCHIVE_ROOT_NAME
        else:
            name = space_name(principal, space) or ARCHIVE_ROOT_NAME
        return f"{name}.zip"

    @app.post("/web/v1/spaces/<space>/archives")
    def archive_start(space: str):
        principal = require_principal()
        body = read_json()
        base = body.get("base", "")
        if not isinstance(base, str):
            raise BadRequest("base 要是字串")
        grant = authorize(principal, space, split_path(base), READ)
        if not storage.resolve(grant.segments).is_dir:
            raise Conflict("base 要是資料夾")
        heavy(principal, "archive")
        archive = archives.start(
            owner=upload_owner(principal),
            actor=principal.actor,
            base=grant.segments,
            names=body.get("names"),
            zip_name=zip_name(principal, space, grant),
            place=(space, grant.relative),
            by_owner=principal.is_owner,
        )
        return {"id": archive.id}, 202

    @app.get("/web/v1/archives/<archive_id>")
    def archive_status(archive_id: str):
        principal = require_principal()
        return archives.get(archive_id, upload_owner(principal)).to_dict()

    @app.post("/web/v1/archives/<archive_id>/ticket")
    def archive_ticket(archive_id: str):
        principal = require_principal()
        archive = archives.require_ready(archive_id, upload_owner(principal))
        check_download_room(principal)
        space, relative = archive.place
        try:
            code = tickets.issue(
                principal_kind=principal.kind,
                email=principal.email,
                session_id=principal.session_id,
                link_id=principal.link.id if principal.link is not None else None,
                space=space,
                relative=relative,
                archive=archive.id,
            )
        except OverflowError:
            raise RateLimited("下載的請求太多，稍後再試", retry_after=60) from None
        return {
            "url": f"/web/v1/download/{code}",
            "expires_in": int(rules.TICKET_TTL.total_seconds()),
            "name": archive.zip_name,  # 畫面上說的檔名照這個，不用自己猜
        }

    @app.post("/web/v1/spaces/<space>/tickets")
    def ticket(space: str):
        principal = require_principal()
        body = read_json()
        path = body.get("path", "")
        if not isinstance(path, str):
            raise BadRequest("path 要是字串")
        grant = authorize(principal, space, split_path(path), READ)
        if not storage.resolve(grant.segments).is_file:
            raise Conflict("只能下載檔案")
        check_download_room(principal)
        try:
            code = tickets.issue(
                principal_kind=principal.kind,
                email=principal.email,
                session_id=principal.session_id,
                link_id=principal.link.id if principal.link is not None else None,
                space=space,
                relative=grant.relative,
                batch=request_batch(grant),
            )
        except OverflowError:
            raise RateLimited("下載的請求太多，稍後再試", retry_after=60) from None
        return {"url": f"/web/v1/download/{code}", "expires_in": int(rules.TICKET_TTL.total_seconds())}

    @app.get("/web/v1/download/<code>")
    def download(code: str):
        ticket_info = tickets.redeem(code)
        if ticket_info is None:
            rejections.record("anonymous", "/web/v1/download", reason="ticket_invalid")
            raise TicketInvalid("下載連結已失效（只能用一次、60 秒內有效），請回到網頁再按一次下載")
        # 發票之後到現在，權限可能剛被收回：再走一次同一個關卡。
        if ticket_info.principal_kind == "link":
            try:
                link = service.links.get(ticket_info.link_id or 0)
            except NotFound:
                link = None
            if link is None or not link.usable(service.clock()):
                raise LinkInvalid("連結已停用或已過期")
            if link.signed_in:
                if ticket_info.session_id is None or not service.sessions.active(ticket_info.session_id):
                    raise TicketInvalid("登入已失效，請重新登入後再下載")
                if service.people.disabled(ticket_info.email or ""):
                    raise NoAccess("你的帳號已被停用")
                principal = access.link_principal(link, email=ticket_info.email, session_id=ticket_info.session_id)
            else:
                principal = access.link_principal(link)
        else:
            email = ticket_info.email or ""
            # 發票之後登出、被「登出所有裝置」或過期：票跟著失效，不留 60 秒的空窗。
            if ticket_info.session_id is None or not service.sessions.active(ticket_info.session_id):
                raise TicketInvalid("登入已失效，請重新登入後再下載")
            if service.people.disabled(email):
                raise NoAccess("你的帳號已被停用")
            principal = access.user_principal(email)
        grant = authorize(principal, ticket_info.space, ticket_info.relative, READ)
        if not principal.is_owner:
            hold(slots, ("others", rules.OTHERS_CONCURRENT), *heavy_slots(principal, "download"))
        if ticket_info.archive is not None:
            # 打包下載：打包之後權限可能被收回，上面照樣驗過那個資料夾；只有發起的人拿得到。
            archive, handle = archives.open(ticket_info.archive)
            if archive.owner != upload_owner(principal):
                handle.close()
                archives.taken(archive)
                raise TicketInvalid("這個下載不是你的")
            return record_if_sent(
                send_file(service, handle, archive.zip_name, mimetype="application/zip",
                          on_close=lambda: archives.taken(archive)),
                lambda: service.events.record(
                    principal.actor, "download_archive", join_path(grant.segments), count=archive.count, size=archive.total
                ),
            )
        target = storage.resolve(grant.segments)
        with in_batch(ticket_info.batch):
            return record_if_sent(
                send_file(service, storage.open_read(target), target.segments[-1]),
                lambda: service.events.record_repeat(principal.actor, "download", target.display, size=target.size),
            )

    def check_size_limit(principal: Principal, size: int) -> None:
        if not principal.is_owner and size > settings.others_file_limit_bytes:
            raise TooLarge(f"檔案太大：上限是 {rules.format_bytes(settings.others_file_limit_bytes)}")

    def check_type(principal: Principal, segments: tuple[str, ...]) -> None:
        if not principal.is_owner and segments and rules.blocked_for_others(segments[-1]):
            raise BlockedType(
                f"不能上傳這種檔案：{segments[-1]}（捷徑、程式、指令檔、含巨集的 Office 檔這類，打開就可能執行的"
                "檔案只有擁有者能放）"
            )

    @app.post("/web/v1/spaces/<space>/uploads")
    def upload_check(space: str):
        """上傳前先問：權限、大小、空間、位置都在送出任何內容之前回答，同名的檔案回 exists 讓網頁先問要不要覆蓋。

        瀏覽器的上傳送到一半被拒絕時（服務不讀完內容就關掉連線），常常只看得到「連線中斷」，讀不到拒絕的原因；
        先問過這裡，被拒絕的上傳就不會開始送。跟程式入口的 POST /api/v1/uploads 是同一個想法。
        """
        principal = require_principal()
        body = read_json()
        size = body.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise BadRequest("size 要是 0 以上的整數")
        grant = authorize(principal, space, split_path(_text(body, "path", allow_empty=True)), WRITE)
        check_size_limit(principal, size)
        check_type(principal, grant.segments)
        folder_quotas.check(grant.segments, storage.cost(grant.segments, size), upload_limits(principal, space, grant))
        storage.precheck(grant.segments, size, None, make_parents=True)
        return {"path": join_path(grant.relative), "exists": storage.resolve(grant.segments).is_file}

    def recheck_write(principal: Principal, space: str, grant: Grant) -> None:
        """上傳的內容收完、存進去之前再驗一次身分與權限（開始時驗過，但慢的上傳可能傳了很久）。"""
        if principal.session_id is not None and not service.sessions.active(principal.session_id):
            raise Unauthorized("登入已失效，請重新登入")
        if principal.email and service.people.disabled(principal.email):
            raise NoAccess("你的帳號已被停用")
        current = principal
        if principal.kind == "link":
            link = service.links.by_code(request.headers.get("X-Arthur-Link", "").strip())
            if link is None:
                raise LinkInvalid("連結已停用或已過期")
            current = access.link_principal(link, email=principal.email, session_id=principal.session_id)
        again = authorize(current, space, grant.relative, WRITE)
        if again.segments != grant.segments:
            raise Conflict("上傳期間，這個位置的權限變了，請重新上傳")

    @app.put("/web/v1/spaces/<space>/content", defaults={"subpath": ""})
    @app.put("/web/v1/spaces/<space>/content/<path:subpath>")
    def upload(space: str, subpath: str):
        principal = require_principal()
        grant = authorize(principal, space, split_path(subpath), WRITE)
        if request.content_length is None or "chunked" in request.headers.get("Transfer-Encoding", "").lower():
            return error(411, "length_required", "上傳要帶 Content-Length")
        size = request.content_length
        check_size_limit(principal, size)
        check_type(principal, grant.segments)
        digest = request.headers.get("X-Arthur-Sha256", "").strip().lower() or None
        if digest is not None and not SHA256_PATTERN.match(digest):
            raise BadRequest("X-Arthur-Sha256 要是 64 個十六進位字元")
        heavy(principal, "upload")
        # 經由連結或有設上限的分享才受資料夾的上限限制。內容跟位置上的檔案完全一樣（帶了檢查碼）時存了也不會變動，不擋。
        limits = upload_limits(principal, space, grant)
        # 上傳期間原檔被刪掉或換掉，存進去時就不再是「不會變動」：before_store 在提交的鎖裡照上限再檢查一次，
        # 不然先送一個內容相同的慢上傳、中途刪掉原檔，就能整份放進去而不經過上限。
        limited = bool(limits) and not (digest and storage.is_identical(grant.segments, size, digest))
        cost = storage.cost(grant.segments, size)
        reservation = folder_quotas.reservation(grant.segments, cost, limits) if limited else contextlib.nullcontext()
        recheck_limit = None if limited or not limits else (lambda: folder_quotas.check(grant.segments, cost, limits))
        with reservation, in_batch(request_batch(grant)):
            result = receive_upload(
                service,
                grant.segments,
                size,
                digest,
                principal.actor,
                make_parents=True,
                overwrite=request.headers.get("X-Arthur-Overwrite") == "1",
                before_commit=lambda: recheck_write(principal, space, grant),
                before_store=recheck_limit,
                from_internet=not principal.is_owner,
            )
        status = 201 if result["state"] == "created" else 200
        return {
            "path": join_path(grant.relative),
            "size": result["size"],
            "mtime": result["mtime"],
            "state": result["state"],
        }, status

    @app.delete("/web/v1/spaces/<space>/entries/<path:subpath>")
    def delete(space: str, subpath: str):
        principal = require_principal()
        grant = authorize(principal, space, split_path(subpath), DELETE)
        result = storage.delete(grant.segments, principal.actor)
        return {"path": join_path(grant.relative), "kind": result["kind"], "size": result["size"], "trashed": True}

    # ------------------------------------------------------------ 可以續傳的上傳（App 用，見 resumable.py）

    def upload_owner(principal: Principal) -> str:
        if principal.kind == "link" and principal.link is not None:
            return f"link:{principal.link.id}:{principal.email or ''}"
        return f"user:{principal.email}"

    def resumable_headers(response: Response, pending: Pending) -> Response:
        response.headers["Upload-Offset"] = str(pending.offset)
        response.headers["Upload-Length"] = str(pending.size)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/web/v1/spaces/<space>/resumable")
    def resumable_create(space: str):
        """開一個可以續傳的上傳：宣告位置、大小、SHA-256（一定要給），檢查跟一般上傳一樣，大小先預留。"""
        principal = require_principal()
        body = read_json()
        size = body.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise BadRequest("size 要是 0 以上的整數")
        sha256 = str(body.get("sha256") or "").strip().lower()
        overwrite = body.get("overwrite") is True
        grant = authorize(principal, space, split_path(_text(body, "path")), WRITE)
        check_size_limit(principal, size)
        check_type(principal, grant.segments)
        pending = resumable.create(
            owner=upload_owner(principal),
            actor=principal.actor,
            space=space,
            path=join_path(grant.relative),
            segments=grant.segments,
            size=size,
            sha256=sha256,
            overwrite=overwrite,
            make_parents=True,
            # 開的時候就預留資料夾上限，一直留到傳完（重新啟動時照這兩個值重新算要守哪些上限）。
            folder_limited=limit_scope(principal, space)[0] and grant.role != rules.OWNER,
            share_email=limit_scope(principal, space)[1] if grant.role != rules.OWNER else None,
            # 擁有者以外的人：還沒傳完的加起來有上限（開上傳就預留整個大小，只開不送會把空間占住）。
            pending_limit=None
            if principal.is_owner
            else rules.RESUMABLE_PENDING_FACTOR * settings.others_file_limit_bytes,
        )
        batch = request_batch(grant)
        if batch is not None:
            # PATCH 不帶批次的標頭：記在這個續傳上（只在記憶體，服務重新啟動後這個檔案會自己一筆）。
            with resumable_batches_lock:
                if len(resumable_batches) >= rules.RESUMABLE_PER_OWNER * 200:
                    resumable_batches.clear()
                resumable_batches[pending.id] = batch
        return resumable_headers(Response(json.dumps(pending.to_dict(), ensure_ascii=False), 201, mimetype="application/json"), pending)

    @app.route("/web/v1/resumable/<upload_id>", methods=["GET", "HEAD"])
    def resumable_status(upload_id: str):
        principal = require_principal()
        pending = resumable.get(upload_id, upload_owner(principal))
        return resumable_headers(Response(json.dumps(pending.to_dict(), ensure_ascii=False), mimetype="application/json"), pending)

    @app.patch("/web/v1/resumable/<upload_id>")
    def resumable_append(upload_id: str):
        """從 Upload-Offset 接著送。送到最後一個 byte 時就核對、存進正式位置，回應帶 done 與存好的結果。"""
        principal = require_principal()
        pending = resumable.get(upload_id, upload_owner(principal))
        # 每次送都重新檢查權限：傳到一半時分享可能被收回、連結可能被停用。
        grant = authorize(principal, pending.space, split_path(pending.path), WRITE)
        if request.mimetype != RESUMABLE_CONTENT_TYPE:
            return error(415, "unsupported_media_type", f"Content-Type 要是 {RESUMABLE_CONTENT_TYPE}")
        if request.content_length is None or "chunked" in request.headers.get("Transfer-Encoding", "").lower():
            return error(411, "length_required", "要帶 Content-Length")
        try:
            offset = int(request.headers.get("Upload-Offset", ""))
        except ValueError:
            raise BadRequest("要帶 Upload-Offset（從哪個位置接著送）") from None
        heavy(principal, "upload")
        new_offset = resumable.append(pending, offset, request.content_length, request.stream)
        g.body_consumed = True
        result = None
        if new_offset == pending.size:
            # 跟一般上傳一樣，存進去之前再驗一次身分與權限：最後一段可能傳了很久，這段期間可能被登出、
            # 帳號被停用或權限被收回。被擋下時收到的內容留著，重新登入後送一次空的 PATCH 就會存進去。
            recheck_write(principal, pending.space, grant)
            # 資料夾上限在開上傳時就預留了（再查一次會把自己的預留算兩次）。
            with resumable_batches_lock:
                batch = resumable_batches.get(pending.id)
            try:
                with in_batch(batch):
                    result = resumable.finish(pending, grant.segments, from_internet=not principal.is_owner)
            finally:
                # 存進去或失敗（失敗時這個上傳就結束了，用戶端會重新開一個）都不再需要。
                with resumable_batches_lock:
                    resumable_batches.pop(pending.id, None)
        payload = {**pending.to_dict(), "done": result is not None}
        if result is not None:
            payload["result"] = {
                "path": join_path(grant.relative),
                "size": result["size"],
                "mtime": result["mtime"],
                "state": result["state"],
            }
        return resumable_headers(Response(json.dumps(payload, ensure_ascii=False), mimetype="application/json"), pending)

    @app.delete("/web/v1/resumable/<upload_id>")
    def resumable_cancel(upload_id: str):
        principal = require_principal()
        resumable.cancel(upload_id, upload_owner(principal))
        with resumable_batches_lock:
            resumable_batches.pop(upload_id, None)
        return {"ok": True}

    # ------------------------------------------------------------ 整理（只有擁有者）

    @app.post("/web/v1/spaces/<space>/folders")
    def mkdir(space: str):
        principal = require_principal()
        body = read_json()
        grant = authorize(principal, space, split_path(_text(body, "path")), MANAGE)
        check_type(principal, grant.segments)
        if not storage.resolve(grant.segments).exists:  # 已經有的不用建：上限滿了也照樣回「已經有了」
            folder_quotas.check(
                grant.segments, storage.cost(grant.segments, None), upload_limits(principal, space, grant)
            )
        result = storage.mkdir(grant.segments, principal.actor, check_space=not principal.is_owner)
        return {"path": join_path(grant.relative), "created": result["created"]}, 201 if result["created"] else 200

    def relative_to_space(grant: Grant, path: object) -> str:
        """storage 回的是雲端硬碟裡的完整位置；回給呼叫的人時要換成那個空間裡的位置（不透露分享的上層路徑）。"""
        segments = split_path(str(path))
        return join_path(segments[len(grant.base) :])

    @app.post("/web/v1/spaces/<space>/rename")
    def rename(space: str):
        principal = require_principal()
        body = read_json()
        grant = authorize(principal, space, split_path(_text(body, "path")), MANAGE)
        access.guard_share_root(principal, grant.segments, "不能改名分享或連結的起點本身")
        name = _text(body, "name")
        check_type(principal, (name,))  # 不能靠改名把檔案改成只有擁有者能放的種類
        result = storage.rename(grant.segments, name, principal.actor)
        return {"path": relative_to_space(grant, result["path"])}

    @app.post("/web/v1/spaces/<space>/move")
    def move(space: str):
        principal = require_principal()
        body = read_json()
        grant = authorize(principal, space, split_path(_text(body, "path")), MANAGE)
        access.guard_share_root(principal, grant.segments, "不能搬走分享或連結的起點本身")
        destination = authorize(principal, space, split_path(_text(body, "to", allow_empty=True)), MANAGE)
        result = storage.move(grant.segments, destination.segments, principal.actor)
        return {"path": relative_to_space(grant, result["path"])}

    return app


def _text(body: dict, name: str, *, allow_empty: bool = False) -> str:
    value = body.get(name, "")
    if not isinstance(value, str) or (not allow_empty and not value.strip("/")):
        raise BadRequest(f"要給 {name}")
    return value


def _preview_kind(name: str) -> str | None:
    kind = rules.preview_type(name)
    return kind[0] if kind else None
