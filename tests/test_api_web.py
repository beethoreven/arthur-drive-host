"""公開入口（/web/v1）：用 Flask 的測試用戶端直接呼叫，不開埠。Google 的驗證換成假的（見 conftest.FakeVerifier）。

假設網址人人知道：沒登入、沒被授權、拿著停用的連結都碰不到檔案；收回權限下一個請求就生效。
"""

from __future__ import annotations

import io

import os

import pytest

from arthur_drive_host.api_web import create_web_app
from arthur_drive_host.auth_google import LoginUnavailable
from arthur_drive_host.core import rules
from test_api_admin import make_caller as make_admin_caller

ORIGIN = "https://someone.github.io"
OWNER = "me@example.com"
FRIEND = "friend@gmail.com"


@pytest.fixture
def configured(service):
    settings = service.settings
    settings.owner_email = OWNER
    settings.google_client_id = "123-abc.apps.googleusercontent.com"
    settings.web_url = ORIGIN + "/"
    settings.public_enabled = True
    return service


@pytest.fixture
def web(configured):
    return create_web_app(configured).test_client()


@pytest.fixture
def photos(data_dir):
    (data_dir / "相片").mkdir()
    (data_dir / "相片" / "a.jpg").write_bytes(b"jpeg-bytes")
    return data_dir / "相片"


def login(web, email):
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{email}"})
    assert reply.status_code == 200, reply.json
    return {"Authorization": f"Bearer {reply.json['token']}"}


def share(service, path, email=FRIEND, role="viewer"):
    created = service.shares.create(tuple(path.split("/")), email, role, actor="test")
    return f"s{created.id}"


def download(web, space, path, headers):
    ticket = web.post(f"/web/v1/spaces/{space}/tickets", json={"path": path}, headers=headers)
    assert ticket.status_code == 200, ticket.json
    return ticket.json["url"]


def events(service, action, actor=None):
    return service.events.query(action=action, actor=actor)


# ---------------------------------------------------------------- 不用登入的部分與總開關


def test_ping_tells_the_page_how_to_log_in(web):
    reply = web.get("/web/v1/ping").json
    assert reply["service"] == "arthur-drive" and reply["login_ready"] is True
    assert reply["google_client_id"] == "123-abc.apps.googleusercontent.com"
    assert web.get("/web/v1/ping").headers["Content-Type"] == "application/json; charset=utf-8", "手機直接打開時中文不會變亂碼"


def test_public_switch_off_answers_every_request_the_same(web, configured):
    configured.settings.public_enabled = False
    reply = web.get("/web/v1/ping")
    assert reply.status_code == 503 and reply.json["error"] == "public_disabled"
    preflight = web.options("/web/v1/ping", headers={"Origin": ORIGIN})
    assert preflight.status_code == 204, "預檢照常回應，網頁才讀得到「已關閉」"


def test_only_registered_web_pages_can_read_responses(web, configured):
    reply = web.get("/web/v1/ping", headers={"Origin": ORIGIN})
    assert reply.headers["Access-Control-Allow-Origin"] == ORIGIN and "Origin" in reply.headers["Vary"]
    assert "Retry-After" in reply.headers["Access-Control-Expose-Headers"]
    evil = web.get("/web/v1/ping", headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403 and "Access-Control-Allow-Origin" not in evil.headers
    configured.settings.web_origins = ["http://localhost:8000"]
    local = web.get("/web/v1/ping", headers={"Origin": "http://localhost:8000"})
    assert local.headers["Access-Control-Allow-Origin"] == "http://localhost:8000", "本機測試的來源另外登記"


def test_preflight(web):
    reply = web.options(
        "/web/v1/spaces/drive/content/a.txt",
        headers={"Origin": ORIGIN, "Access-Control-Request-Method": "PUT"},
    )
    assert reply.status_code == 204 and reply.headers["Access-Control-Allow-Origin"] == ORIGIN
    allowed = reply.headers["Access-Control-Allow-Headers"]
    assert "Authorization" in allowed and "X-Arthur-Link" in allowed and "X-Arthur-Overwrite" in allowed


# ---------------------------------------------------------------- 登入


def test_login_status_logout(web, configured, verifier):
    headers = login(web, OWNER)
    assert verifier.calls == [(f"good:{OWNER}", "123-abc.apps.googleusercontent.com")], "拿設定裡的用戶端 ID 驗證"
    me = web.get("/web/v1/me", headers=headers).json
    assert [space["id"] for space in me["spaces"]] == ["drive"] and "schedule" in me
    assert len(verifier.calls) == 1, "Google 的憑證只在登入時驗一次，之後用自己發的登入憑證"
    [event] = events(configured, "login")
    assert event["actor"] == f"web:{OWNER}"

    assert web.post("/web/v1/auth/logout", headers=headers).json == {"ok": True}
    reply = web.get("/web/v1/me", headers=headers)
    assert reply.status_code == 401 and "重新登入" in reply.json["message"]


def test_login_rejections(web, configured):
    reply = web.post("/web/v1/auth/login", json={"credential": "forged"})
    assert reply.status_code == 401
    reply = web.post("/web/v1/auth/login", json={"credential": "good:nobody@gmail.com"})
    assert reply.status_code == 403 and reply.json["error"] == "no_access", "沒有被分享任何項目的帳號不發登入憑證"
    assert configured.sessions.list("nobody@gmail.com") == []
    assert events(configured, "rejected", actor="web:nobody@gmail.com")[0]["detail"]["reason"] == "no_access"
    assert web.post("/web/v1/auth/login", json={}).status_code == 400
    assert web.post("/web/v1/auth/login", data="not json").status_code == 400


def test_login_when_google_is_not_reachable(web, configured):
    def unavailable(credential, client_id):
        raise LoginUnavailable("連不到")

    configured.google_verifier = unavailable
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{OWNER}"})
    assert reply.status_code == 503 and reply.json["error"] == "login_unavailable" and reply.headers["Retry-After"]


def test_login_before_it_is_set_up(web, configured):
    configured.settings.google_client_id = None
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{OWNER}"})
    assert reply.status_code == 503 and reply.json["error"] == "login_not_configured"
    assert web.get("/web/v1/ping").json["login_ready"] is False


def test_disabled_account_cannot_log_in_or_keep_using_its_session(web, configured, photos):
    share(configured, "相片")
    headers = login(web, FRIEND)
    configured.people.set_disabled(FRIEND, True)
    reply = web.get("/web/v1/me", headers=headers)
    assert reply.status_code == 403 and "停用" in reply.json["message"], "已經登入的裝置下一個請求就被拒絕"
    assert web.post("/web/v1/auth/login", json={"credential": f"good:{FRIEND}"}).status_code == 403


def test_garbage_session_token(web):
    reply = web.get("/web/v1/me", headers={"Authorization": "Bearer ads_not-a-real-token"})
    assert reply.status_code == 401 and reply.json["error"] == "unauthorized"


# ---------------------------------------------------------------- 次數上限


def test_anonymous_requests_share_one_rate_limit(configured):
    web = create_web_app(configured, anonymous_per_minute=2).test_client()
    headers = login(web, OWNER)  # 登入有自己的上限，不算在沒登入的共用上限裡
    assert web.get("/web/v1/me").status_code == 401
    assert web.get("/web/v1/me").status_code == 401
    reply = web.get("/web/v1/me")
    assert reply.status_code == 429 and int(reply.headers["Retry-After"]) >= 1
    assert web.get("/web/v1/ping").status_code == 200, "ping 不碰磁碟：不受共用上限影響，網頁照樣知道服務在線上"
    assert web.post("/web/v1/auth/login", json={"credential": f"good:{OWNER}"}).status_code == 200, "共用額度用完照樣能登入"
    assert web.get("/web/v1/me", headers=headers).status_code == 200, "帶有效登入憑證的請求不算在內"


def test_preflights_do_not_use_up_the_anonymous_limit(configured):
    web = create_web_app(configured, anonymous_per_minute=2).test_client()
    for index in range(20):
        reply = web.options(f"/web/v1/spaces/drive/content/{index}.txt", headers={"Origin": ORIGIN})
        assert reply.status_code == 204, "一次上傳很多檔案時，每個網址各一次預檢，不能被擋"
    assert web.get("/web/v1/ping").status_code == 200, "預檢沒有用掉額度"


def test_downloads_with_a_valid_ticket_do_not_use_up_the_anonymous_limit(configured, photos):
    web = create_web_app(configured, anonymous_per_minute=1).test_client()
    headers = login(web, OWNER)
    urls = [download(web, "drive", "相片/a.jpg", headers) for _ in range(3)]
    assert web.get("/web/v1/me").status_code == 401  # 用掉唯一的額度
    assert web.get("/web/v1/me").status_code == 429, "額度已經用完"
    for url in urls:
        assert web.get(url).status_code == 200, "拿著有效下載票的請求照常下載"
    assert web.get(urls[0]).status_code == 429, "用過的票不再放行，回到沒登入的請求"


def test_each_account_has_its_own_login_and_request_limit(configured, photos):
    """拿不到訪客的位址：登入與請求的上限照帳號各算（帳號來自驗過的憑證，偽造不了），一個人用完不影響別人。"""
    share(configured, "相片")
    share(configured, "相片", email="other@gmail.com")
    web = create_web_app(configured, login_per_account=2, account_per_minute=3).test_client()
    friend = login(web, FRIEND)
    login(web, FRIEND)
    third = web.post("/web/v1/auth/login", json={"credential": f"good:{FRIEND}"})
    assert third.status_code == 429 and "這個帳號" in third.json["message"]
    other = login(web, "other@gmail.com")
    for _ in range(3):
        assert web.get("/web/v1/me", headers=friend).status_code == 200
    assert web.get("/web/v1/me", headers=friend).status_code == 429
    assert web.get("/web/v1/me", headers=other).status_code == 200, "別人的額度不受影響"
    owner = login(web, OWNER)
    for _ in range(5):
        assert web.get("/web/v1/me", headers=owner).status_code == 200, "擁有者不受限"


def test_logins_have_their_own_rate_limit(configured):
    web = create_web_app(configured, login_per_minute=2).test_client()
    login(web, OWNER)
    login(web, OWNER)
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{OWNER}"})
    assert reply.status_code == 429 and reply.json["error"] == "rate_limited"


def test_garbage_logins_from_one_address_do_not_lock_everyone_out(configured):
    """一個位址一直送亂填的登入：用完的是它自己的額度，全域的額度還在，別的位址照樣登入（tells_check 2026-12-18）。"""
    web = create_web_app(configured, login_per_minute=5, login_per_ip=3).test_client()
    attacker = {"X-Forwarded-For": "203.0.113.9"}
    codes = [
        web.post("/web/v1/auth/login", json={"credential": "garbage"}, headers=attacker).status_code for _ in range(20)
    ]
    assert codes == [401] * 3 + [429] * 17
    owner = web.post("/web/v1/auth/login", json={"credential": f"good:{OWNER}"}, headers={"X-Forwarded-For": "198.51.100.7"})
    assert owner.status_code == 200, "別的位址還登入得了"


def test_rejections_written_to_the_log_are_capped(configured):
    web = create_web_app(configured, rejections_per_minute=3).test_client()
    for _ in range(8):
        assert web.get("/web/v1/me").status_code == 401
    assert len(events(configured, "rejected", actor="anonymous")) == 3, "不能靠亂送請求讓這台一直寫磁碟"


# ---------------------------------------------------------------- 擁有者


def test_owner_browses_uploads_downloads_and_deletes(web, configured, photos, data_dir):
    headers = login(web, OWNER)
    root = web.get("/web/v1/spaces/drive/entries", headers=headers).json
    assert root["name"] == "阿舍雲端硬碟" and root["role"] == "owner"
    assert [entry["name"] for entry in root["entries"]] == ["相片"]
    inside = web.get("/web/v1/spaces/drive/entries/相片", headers=headers).json
    assert inside["entries"][0]["name"] == "a.jpg" and inside["entries"][0]["preview"] == "image"

    reply = web.put("/web/v1/spaces/drive/content/新/b.txt", data=b"hello", headers=headers)
    assert reply.status_code == 201 and (data_dir / "新" / "b.txt").read_bytes() == b"hello", "擁有者可以順便建資料夾"
    again = web.put("/web/v1/spaces/drive/content/新/b.txt", data=b"again", headers=headers)
    assert again.status_code == 409 and again.json["error"] == "exists", "沒說要覆蓋就先問"
    over = {**headers, "X-Arthur-Overwrite": "1"}
    assert web.put("/web/v1/spaces/drive/content/新/b.txt", data=b"again", headers=over).status_code == 200

    url = download(web, "drive", "新/b.txt", headers)
    file = web.get(url, buffered=True)
    assert file.status_code == 200 and file.data == b"again"
    assert file.headers["Content-Disposition"].startswith("attachment")
    assert web.get(url, buffered=True).json["error"] == "ticket_invalid", "下載票只能用一次"
    assert configured.events.query(action="download")[0]["actor"] == f"web:{OWNER}"

    deleted = web.delete("/web/v1/spaces/drive/entries/新/b.txt", headers=headers)
    assert deleted.status_code == 200 and deleted.json["trashed"] is True
    assert not (data_dir / "新" / "b.txt").exists()
    assert web.get("/web/v1/spaces/drive/entries/新/b.txt", headers=headers).status_code == 404


def test_owner_organizes(web, photos, data_dir):
    headers = login(web, OWNER)
    def post(action, **body):
        return web.post(f"/web/v1/spaces/drive/{action}", json=body, headers=headers).status_code

    assert post("folders", path="整理") == 201
    assert post("rename", path="整理", name="整理好") == 200
    assert post("move", path="相片", to="整理好") == 200
    assert (data_dir / "整理好" / "相片" / "a.jpg").is_file()
    assert post("move", path="整理好/相片", to="") == 200
    assert (data_dir / "相片" / "a.jpg").is_file(), "to 是空的代表搬到最上層"
    assert web.post("/web/v1/spaces/drive/rename", json={"path": "", "name": "x"}, headers=headers).status_code == 400


def test_previews(web, photos, data_dir, monkeypatch):
    headers = login(web, OWNER)
    (data_dir / "note.txt").write_text("你好", encoding="utf-8")
    (data_dir / "page.html").write_text("<script>alert(1)</script>", encoding="utf-8")
    (data_dir / "folder.png").mkdir()
    image = web.get("/web/v1/spaces/drive/content/相片/a.jpg", headers=headers, buffered=True)
    assert image.status_code == 200 and image.mimetype == "image/jpeg" and image.data == b"jpeg-bytes"
    assert image.headers["Content-Disposition"].startswith("inline")
    assert image.headers["Content-Security-Policy"] == "sandbox" and image.headers["X-Content-Type-Options"] == "nosniff"
    text = web.get("/web/v1/spaces/drive/content/note.txt", headers=headers, buffered=True)
    assert text.headers["Content-Type"] == "text/plain; charset=utf-8" and text.data.decode("utf-8") == "你好"
    html = web.get("/web/v1/spaces/drive/content/page.html", headers=headers)
    assert html.status_code == 415, "HTML 可以帶腳本，不在網頁上預覽"
    assert web.get("/web/v1/spaces/drive/content/folder.png", headers=headers).status_code == 409
    monkeypatch.setitem(rules.PREVIEW_LIMITS, "image", 3)
    assert web.get("/web/v1/spaces/drive/content/相片/a.jpg", headers=headers).status_code == 413


def test_uploaded_html_is_only_ever_downloaded(web, data_dir):
    headers = login(web, OWNER)
    web.put("/web/v1/spaces/drive/content/evil.html", data=b"<script>alert(1)</script>", headers=headers)
    file = web.get(download(web, "drive", "evil.html", headers), buffered=True)
    assert file.mimetype == "application/octet-stream", "類型不採用副檔名或上傳者說的"
    assert file.headers["Content-Disposition"].startswith("attachment")
    assert file.headers["Content-Security-Policy"] == "sandbox" and file.headers["X-Content-Type-Options"] == "nosniff"


def test_tickets_are_only_for_files(web, photos):
    headers = login(web, OWNER)
    reply = web.post("/web/v1/spaces/drive/tickets", json={"path": "相片"}, headers=headers)
    assert reply.status_code == 409


def test_upload_without_login_is_refused_before_the_body_is_read(web, data_dir):
    reply = web.put("/web/v1/spaces/drive/content/x.bin", data=b"x" * 100_000)
    assert reply.status_code == 401 and reply.headers["Connection"] == "close", "沒讀內容就回應：關掉連線"
    assert not (data_dir / "x.bin").exists()


# ---------------------------------------------------------------- 被分享的人


def test_viewer_sees_only_the_share(web, configured, photos, data_dir):
    (data_dir / "私人").mkdir()
    space = share(configured, "相片")
    headers = login(web, FRIEND)
    me = web.get("/web/v1/me", headers=headers).json
    assert me["role"] == "user"
    assert me["spaces"] == [{"id": space, "name": "相片", "kind": "dir", "role": "viewer"}], "只給名稱，不給上層路徑"
    listing = web.get(f"/web/v1/spaces/{space}/entries", headers=headers).json
    assert listing["name"] == "相片" and [entry["name"] for entry in listing["entries"]] == ["a.jpg"]
    assert web.get(f"/web/v1/spaces/{space}/content/a.jpg", headers=headers, buffered=True).status_code == 200
    file = web.get(download(web, space, "a.jpg", headers), buffered=True)
    assert file.data == b"jpeg-bytes"

    assert web.get("/web/v1/spaces/drive/entries", headers=headers).status_code == 403, "整個雲端硬碟"
    assert web.get(f"/web/v1/spaces/{space}/entries/../私人", headers=headers).status_code == 400, "寫不出範圍外的路徑"
    put = web.put(f"/web/v1/spaces/{space}/content/new.txt", data=b"hi", headers=headers)
    assert put.status_code == 403 and "檢視" in put.json["message"]
    assert web.delete(f"/web/v1/spaces/{space}/entries/a.jpg", headers=headers).status_code == 403
    assert (data_dir / "相片" / "a.jpg").exists()
    attempts = {event["detail"]["attempted"] for event in events(configured, "rejected", actor=f"web:{FRIEND}")}
    assert attempts == {"read", "write", "delete"}, "有身分的請求被拒絕，每次都記"


def test_cannot_use_someone_elses_share(web, configured, photos):
    share(configured, "相片")
    others = share(configured, "相片", email="other@gmail.com")
    headers = login(web, FRIEND)
    assert web.get(f"/web/v1/spaces/{others}/entries", headers=headers).status_code == 403
    assert web.get("/web/v1/spaces/s999/entries", headers=headers).status_code == 403
    assert web.get("/web/v1/spaces/sabc/entries", headers=headers).status_code == 403


def test_editor_uploads_overwrites_and_deletes(web, configured, photos, data_dir):
    space = share(configured, "相片", role="editor")
    headers = login(web, FRIEND)
    assert web.put(f"/web/v1/spaces/{space}/content/new.txt", data=b"hi", headers=headers).status_code == 201
    nested = web.put(f"/web/v1/spaces/{space}/content/sub/deeper/new.txt", data=b"hi", headers=headers)
    assert nested.status_code == 201 and (data_dir / "相片" / "sub" / "deeper" / "new.txt").exists(), "上傳資料夾會順便建子資料夾"
    assert web.put(f"/web/v1/spaces/{space}/content/a.jpg", data=b"new", headers=headers).status_code == 409
    over = {**headers, "X-Arthur-Overwrite": "1"}
    assert web.put(f"/web/v1/spaces/{space}/content/a.jpg", data=b"new", headers=over).status_code == 200
    assert configured.storage.trash_list()[0]["original_path"] == "相片/a.jpg", "被蓋掉的舊檔進垃圾桶"
    assert web.delete(f"/web/v1/spaces/{space}/entries/new.txt", headers=headers).status_code == 200
    configured.settings.set_int("others_file_limit_mb", 1)
    big = web.put(f"/web/v1/spaces/{space}/content/big.bin", data=b"x" * (rules.MB + 1), headers=headers)
    assert big.status_code == 413 and not (data_dir / "相片" / "big.bin").exists()


def test_editor_organizes_inside_the_share(web, configured, photos, data_dir):
    space = share(configured, "相片", role="editor")
    headers = login(web, FRIEND)

    def post(action, body):
        return web.post(f"/web/v1/spaces/{space}/{action}", json=body, headers=headers)

    assert post("folders", {"path": "x"}).status_code == 201 and (data_dir / "相片" / "x").is_dir()
    assert post("rename", {"path": "a.jpg", "name": "b.jpg"}).json == {"path": "b.jpg"}
    assert post("move", {"path": "b.jpg", "to": "x"}).json == {"path": "x/b.jpg"}
    assert (data_dir / "相片" / "x" / "b.jpg").exists()
    assert post("move", {"path": "x/b.jpg", "to": ""}).status_code == 200, "可以搬回分享的起點"


def test_editor_cannot_touch_the_start_of_the_share_or_sneak_in_blocked_types(web, configured, photos, data_dir):
    space = share(configured, "相片", role="editor")
    headers = login(web, FRIEND)

    def post(action, body):
        return web.post(f"/web/v1/spaces/{space}/{action}", json=body, headers=headers)

    for reply in (
        post("rename", {"path": "", "name": "別的"}),
        post("move", {"path": "", "to": ""}),
        web.delete(f"/web/v1/spaces/{space}/entries/", headers=headers),
    ):
        assert reply.status_code in (400, 403, 404, 405)
    renamed = web.post(f"/web/v1/spaces/{space}/rename", json={"path": "/", "name": "別的"}, headers=headers)
    assert renamed.status_code in (400, 403)
    assert (data_dir / "相片").is_dir()
    blocked = post("rename", {"path": "a.jpg", "name": "a.exe"})
    assert blocked.status_code == 415 and (data_dir / "相片" / "a.jpg").exists(), "不能靠改名變成只有擁有者能放的檔案"
    assert post("folders", {"path": "desktop.ini"}).status_code in (201, 415)


def test_editor_on_a_single_file_share_cannot_rename_or_move_it(web, configured, photos, data_dir):
    space = share(configured, "相片/a.jpg", role="editor")
    headers = login(web, FRIEND)
    renamed = web.post(f"/web/v1/spaces/{space}/rename", json={"path": "/", "name": "b.jpg"}, headers=headers)
    assert renamed.status_code in (400, 403)
    assert (data_dir / "相片" / "a.jpg").exists()


def test_viewer_cannot_organize(web, configured, photos, data_dir):
    space = share(configured, "相片")
    headers = login(web, FRIEND)
    assert web.post(f"/web/v1/spaces/{space}/folders", json={"path": "x"}, headers=headers).status_code == 403
    assert web.post(f"/web/v1/spaces/{space}/rename", json={"path": "a.jpg", "name": "b.jpg"}, headers=headers).status_code == 403
    assert web.post(f"/web/v1/spaces/{space}/move", json={"path": "a.jpg", "to": ""}, headers=headers).status_code == 403
    assert not (data_dir / "相片" / "x").exists() and (data_dir / "相片" / "a.jpg").exists()


def test_upload_check_answers_every_refusal_before_any_bytes_are_sent(web, configured, photos, data_dir):
    space = share(configured, "相片", role="editor")
    headers = login(web, FRIEND)

    def check(path, size=2, as_=headers, where=space):
        return web.post(f"/web/v1/spaces/{where}/uploads", json={"path": path, "size": size}, headers=as_)

    fresh = check("new.txt")
    assert fresh.status_code == 200 and fresh.json == {"path": "new.txt", "exists": False}
    assert check("a.jpg").json["exists"] is True, "同名的檔案不算拒絕：網頁先問要不要覆蓋"
    assert check("sub/new.txt").status_code == 200, "可以編輯的人上傳資料夾會順便建子資料夾"
    configured.settings.set_int("others_file_limit_mb", 1)
    assert check("big.bin", size=rules.MB + 1).status_code == 413
    configured.settings.quota_gb = 100
    configured.settings.add_usage(100 * rules.GB)
    full = check("new.txt")
    assert full.status_code == 507 and full.json["error"] == "quota_exceeded"
    owner = login(web, OWNER)
    assert check("x/y/new.txt", as_=owner, where="drive").status_code == 507, "擁有者的上傳會順便建資料夾，所以只差空間"
    configured.settings.add_usage(-100 * rules.GB)
    assert check("x/y/new.txt", as_=owner, where="drive").status_code == 200
    viewer = share(configured, "相片", email="viewer@gmail.com")
    assert check("new.txt", as_=login(web, "viewer@gmail.com"), where=viewer).status_code == 403
    link = configured.links.create(("相片",), expires_at=None, actor="test")
    assert check("new.txt", as_={"X-Arthur-Link": link.code}, where="link").status_code == 403
    assert not list((data_dir / ".arthur-drive" / "tmp").iterdir()), "只是問問，不會開暫存檔"
    assert not (data_dir / "x").exists() and not (data_dir / "相片" / "new.txt").exists()


def test_highest_role_wins_when_shares_overlap(web, configured, photos):
    space = share(configured, "相片", role="viewer")
    share(configured, "相片/a.jpg", role="editor")
    headers = login(web, FRIEND)
    over = {**headers, "X-Arthur-Overwrite": "1"}
    assert web.put(f"/web/v1/spaces/{space}/content/a.jpg", data=b"new", headers=over).status_code == 200
    assert web.put(f"/web/v1/spaces/{space}/content/other.txt", data=b"x", headers=headers).status_code == 403


def test_overlapping_share_root_cannot_be_deleted_renamed_or_moved(web, configured, photos):
    """同時被分享「相片」（可編輯）與底下的「相片/2026」：從「相片」進去也不能動「2026」，那是另一筆分享的起點。"""
    (photos / "2026").mkdir()
    (photos / "2026" / "b.jpg").write_bytes(b"b")
    space = share(configured, "相片", role="editor")
    share(configured, "相片/2026", role="viewer")
    headers = login(web, FRIEND)
    deleted = web.delete(f"/web/v1/spaces/{space}/entries/2026", headers=headers)
    assert deleted.status_code == 403 and deleted.json["error"] == "share_root"
    renamed = web.post(f"/web/v1/spaces/{space}/rename", json={"path": "2026", "name": "別的"}, headers=headers)
    assert renamed.status_code == 403 and renamed.json["error"] == "share_root"
    (photos / "放這裡").mkdir()
    moved = web.post(f"/web/v1/spaces/{space}/move", json={"path": "2026", "to": "放這裡"}, headers=headers)
    assert moved.status_code == 403 and moved.json["error"] == "share_root"
    assert (photos / "2026" / "b.jpg").exists()
    assert web.delete(f"/web/v1/spaces/{space}/entries/2026/b.jpg", headers=headers).status_code == 200, "起點底下的照常能刪"
    owner = login(web, OWNER)
    assert web.post("/web/v1/spaces/drive/rename", json={"path": "相片/2026", "name": "2027"}, headers=owner).status_code == 200


def test_share_root_is_protected_whatever_the_letter_case(web, configured, photos):
    """NTFS 不分大小寫：用不同的大小寫寫另一筆分享的起點，也不能刪（tells_check 2026-12-18 找到的繞過）。"""
    (photos / "Albums").mkdir()
    (photos / "Albums" / "a.jpg").write_bytes(b"a")
    if not (photos / "albums").exists():
        pytest.skip("這個檔案系統分大小寫（NTFS 與 macOS 預設的 APFS 都不分）")
    space = share(configured, "相片", role="editor")
    share(configured, "相片/Albums", role="viewer")
    headers = login(web, FRIEND)
    for spelling in ("Albums", "albums", "ALBUMS"):
        deleted = web.delete(f"/web/v1/spaces/{space}/entries/{spelling}", headers=headers)
        assert deleted.status_code == 403 and deleted.json["error"] == "share_root", spelling
    assert (photos / "Albums" / "a.jpg").exists()


def test_folder_stats_stop_after_the_time_budget(configured, photos):
    (photos / "a" / "b").mkdir(parents=True)
    storage = configured.storage
    done = storage.stats(storage.resolve(("相片",)))
    assert done["truncated"] is False and done["folders"] == 2
    cut = storage.stats(storage.resolve(("相片",)), budget_s=-1)
    assert cut["truncated"] is True and cut["files"] <= done["files"]


class _RevokeWhileSending(io.BytesIO):
    """上傳內容讀到一半時做一件事（收回分享、停用、登出），模擬慢的上傳途中權限被收回。"""

    def __init__(self, data, during):
        super().__init__(data)
        self.during = during

    def _once(self):
        if self.during is not None:
            during, self.during = self.during, None
            during()

    def read(self, size=-1):
        self._once()
        return super().read(size)

    def readinto(self, buffer):  # werkzeug 的 LimitedStream 用 readinto 讀
        self._once()
        return super().readinto(buffer)


@pytest.mark.parametrize("what", ["share", "person", "session"])
def test_upload_is_not_saved_if_access_ends_while_sending(web, configured, photos, what):
    space = share(configured, "相片", role="editor")
    headers = login(web, FRIEND)

    def revoke():
        if what == "share":
            [created] = configured.shares.list()
            configured.shares.remove(created.id, actor="test")
        elif what == "person":
            configured.people.set_disabled(FRIEND, True)
        else:
            configured.sessions.revoke_all(FRIEND)

    data = b"x" * 3000
    reply = web.put(
        f"/web/v1/spaces/{space}/content/late.txt",
        input_stream=_RevokeWhileSending(data, revoke),
        headers={**headers, "Content-Length": str(len(data))},
    )
    assert reply.status_code in (401, 403), reply.json
    assert not (photos / "late.txt").exists(), "權限在傳的途中被收回：收完也不存"
    assert not list((photos.parent / ".arthur-drive" / "tmp").iterdir()), "暫存檔清掉"


def test_disable_landing_during_login_leaves_no_session(web, configured, photos, monkeypatch):
    """停用剛好夾在登入的檢查與建憑證之間：建好的憑證要自己收回，重新啟用後也不會復活。"""
    share(configured, "相片")
    real_create = configured.sessions.create

    def disable_then_create(email, client):
        # 擁有者在這一刻停用（先記停用、再收回所有登入），收回時這張憑證還不存在，收不到。
        configured.people.set_disabled(email, True)
        configured.sessions.revoke_all(email)
        return real_create(email, client)

    monkeypatch.setattr(configured.sessions, "create", disable_then_create)
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{FRIEND}"})
    assert reply.status_code == 403
    configured.people.set_disabled(FRIEND, False)
    assert configured.sessions.list(FRIEND) == []


def test_logout_all_ends_every_session_of_that_account_only(web, configured, photos):
    share(configured, "相片")
    share(configured, "相片", email="other@gmail.com")
    phone, laptop = login(web, FRIEND), login(web, FRIEND)
    other = login(web, "other@gmail.com")
    reply = web.post("/web/v1/auth/logout-all", headers=laptop)
    assert reply.status_code == 200 and reply.json["revoked"] == 2
    assert web.get("/web/v1/me", headers=phone).status_code == 401
    assert web.get("/web/v1/me", headers=laptop).status_code == 401
    assert web.get("/web/v1/me", headers=other).status_code == 200, "別人的登入不受影響"
    assert web.post("/web/v1/auth/logout-all").status_code == 401


def test_share_quota_limits_editors_and_can_be_removed(web, configured, photos):
    """可以編輯的分享可以設空間上限（照組記），也可以不設；只限經由那筆分享的上傳，擁有者不受限。"""
    import hashlib

    space = share(configured, "相片", role="editor")
    group = int(space[1:])
    headers = login(web, FRIEND)
    limit = rules.LINK_QUOTA_MIN_BYTES
    assert web.get(f"/web/v1/spaces/{space}/entries", headers=headers).json.get("quota") is None, "預設不設上限"
    configured.shares.set_quota(group, limit, actor="test")
    listing = web.get(f"/web/v1/spaces/{space}/entries", headers=headers).json
    assert listing["quota"] == {"limit": limit, "used": rules.item_cost()}, "網頁顯示上限與用量（原本有一張很小的圖）"

    check = web.post(f"/web/v1/spaces/{space}/uploads", json={"path": "big.bin", "size": limit}, headers=headers)
    assert check.status_code == 507 and check.json["error"] == "folder_full"
    assert web.put(f"/web/v1/spaces/{space}/content/big.bin", data=b"b" * (limit - 9), headers=headers).status_code == 507
    data = b"r" * (limit - rules.item_cost())
    first = web.post(
        f"/web/v1/spaces/{space}/resumable",
        json={"path": "r1.bin", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}, headers=headers,
    )
    assert first.status_code == 201
    second = web.post(
        f"/web/v1/spaces/{space}/resumable",
        json={"path": "r2.bin", "size": 1, "sha256": hashlib.sha256(b"x").hexdigest()}, headers=headers,
    )
    assert second.status_code == 507, "續傳開的時候就預留了分享的上限"
    owner = login(web, OWNER)
    assert web.put("/web/v1/spaces/drive/content/相片/owner.bin", data=b"o" * 100, headers=owner).status_code == 201, "擁有者不受限"

    configured.shares.set_quota(group, None, actor="test")
    assert web.get(f"/web/v1/spaces/{space}/entries", headers=headers).json.get("quota") is None
    assert web.put(f"/web/v1/spaces/{space}/content/big.bin", data=b"b" * (limit - 9), headers=headers).status_code == 201, "改回不設上限"


def test_share_quota_only_for_editable_shares(configured, photos):
    space = share(configured, "相片", role="viewer")
    with pytest.raises(Exception, match="不用設空間上限"):
        configured.shares.set_quota(int(space[1:]), rules.LINK_QUOTA_MIN_BYTES, actor="test")
    configured.shares.set_quota(int(space[1:]), None, actor="test")  # 不設上限一定可以


def test_single_file_share(web, configured, photos):
    space = share(configured, "相片/a.jpg")
    headers = login(web, FRIEND)
    entry = web.get(f"/web/v1/spaces/{space}/entries", headers=headers).json
    assert entry["type"] == "file" and entry["name"] == "a.jpg" and entry["preview"] == "image"
    assert web.get(f"/web/v1/spaces/{space}/entries/x", headers=headers).status_code == 403
    file = web.get(download(web, space, "", headers), buffered=True)
    assert file.data == b"jpeg-bytes"
    assert web.delete(f"/web/v1/spaces/{space}/entries/x", headers=headers).status_code == 403


def test_revoking_a_share_takes_effect_on_the_next_request(web, configured, photos):
    space = share(configured, "相片")
    headers = login(web, FRIEND)
    url = download(web, space, "a.jpg", headers)
    [created] = configured.shares.list()
    configured.shares.remove(created.id, actor="test")
    assert web.get(f"/web/v1/spaces/{space}/entries", headers=headers).status_code == 403
    assert web.get(url, buffered=True).status_code == 403, "發票之後才收回的，換票時再查一次"
    reply = web.get("/web/v1/me", headers=headers)
    assert reply.status_code == 403 and "沒有可以看的項目" in reply.json["message"]


# ---------------------------------------------------------------- 公開連結


def test_public_link_reads_but_never_writes(web, configured, photos):
    link = configured.links.create(("相片",), expires_at=None, actor="test")
    headers = {"X-Arthur-Link": link.code}
    info = web.get("/web/v1/link", headers=headers).json
    assert info == {**info, "space": "link", "name": "相片", "kind": "dir", "expires_at": None}
    assert configured.links.get(link.id).last_opened_at is not None
    assert events(configured, "link_open")[0]["actor"] == f"link:{link.id}"
    listing = web.get("/web/v1/spaces/link/entries", headers=headers).json
    assert [entry["name"] for entry in listing["entries"]] == ["a.jpg"]
    assert web.get(download(web, "link", "a.jpg", headers), buffered=True).data == b"jpeg-bytes"

    assert web.put("/web/v1/spaces/link/content/x.txt", data=b"x", headers=headers).status_code == 403
    assert web.delete("/web/v1/spaces/link/entries/a.jpg", headers=headers).status_code == 403
    assert web.post("/web/v1/spaces/link/folders", json={"path": "x"}, headers=headers).status_code == 403, "只能檢視的連結不能建資料夾"
    assert web.get("/web/v1/me", headers=headers).status_code == 401
    assert web.get("/web/v1/spaces/drive/entries", headers=headers).status_code == 403


def test_disabled_expired_and_guessed_links(web, configured, clock, photos):
    link = configured.links.create(("相片",), expires_at=clock() + rules.TICKET_TTL * 60, actor="test")
    headers = {"X-Arthur-Link": link.code}
    url = download(web, "link", "a.jpg", headers)
    configured.links.set_enabled(link.id, False, actor="test")
    assert web.get("/web/v1/link", headers=headers).json["error"] == "link_invalid"
    assert web.get(url, buffered=True).json["error"] == "link_invalid", "發票之後才停用的，換票時再查一次"
    configured.links.set_enabled(link.id, True, actor="test")
    assert web.get("/web/v1/link", headers=headers).status_code == 200
    clock.advance(hours=2)
    assert web.get("/web/v1/link", headers=headers).json["error"] == "link_invalid", "到期了"
    assert web.get("/web/v1/link", headers={"X-Arthur-Link": "guess"}).json["error"] == "link_invalid"



def test_a_ticket_stops_working_once_its_session_is_revoked(web, configured, photos):
    """「登出所有裝置」之後，已經發出、還沒用的下載票也一起失效（不留 60 秒的空窗）。"""
    headers = login(web, OWNER)
    url = download(web, "drive", "相片/a.jpg", headers)
    configured.sessions.revoke_all(OWNER)
    reply = web.get(url, buffered=True)
    assert reply.status_code == 404 and reply.json["error"] == "ticket_invalid", reply.json


def test_an_address_taken_over_by_another_google_account_cannot_sign_in(web, configured, photos):
    """同一個電子郵件換了人（Google 帳號刪除後重建、網域換手）：Google 的身分編號對不上，不能繼承分享。"""
    share(configured, "相片")
    login(web, FRIEND)
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{FRIEND}#someone-else"})
    assert reply.status_code == 403 and reply.json["error"] == "no_access"
    assert events(configured, "rejected", actor=f"web:{FRIEND}")[0]["detail"]["reason"] == "identity_changed"

    caller = make_admin_caller(configured)
    assert caller("DELETE", f"/admin/v1/people/{FRIEND}/identity").status_code == 200
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{FRIEND}#someone-else"})
    assert reply.status_code == 200, "擁有者重設之後，下一次登入的帳號重新記下"
    assert web.post("/web/v1/auth/login", json={"credential": f"good:{FRIEND}"}).status_code == 403


def test_changing_the_owner_signs_out_both_addresses(web, configured, photos):
    """換擁有者：新地址原本的登入會突然變成擁有者、舊地址的會降成一般人，兩邊都收回。"""
    share(configured, "相片")
    owner_headers = login(web, OWNER)
    friend_headers = login(web, FRIEND)
    caller = make_admin_caller(configured)
    assert caller("PATCH", "/admin/v1/settings", json={"owner_email": FRIEND}).status_code == 200
    assert web.get("/web/v1/me", headers=friend_headers).status_code == 401
    assert web.get("/web/v1/me", headers=owner_headers).status_code == 401


# ---------------------------------------------------------------- 分享的網址（#space=s<編號>）


def test_owner_opening_a_share_url_is_told_where_it_is(web, configured, photos):
    space = share(configured, "相片")
    owner = login(web, OWNER)
    reply = web.get(f"/web/v1/shares/{space[1:]}/location", headers=owner)
    assert reply.status_code == 200 and reply.json == {"space": "drive", "path": "相片", "kind": "dir", "active": True}
    assert web.get("/web/v1/shares/999/location", headers=owner).status_code == 404
    friend = login(web, FRIEND)
    reply = web.get(f"/web/v1/shares/{space[1:]}/location", headers=friend)
    assert reply.json == {"space": space, "path": "", "role": "viewer", "kind": "dir", "active": True}, "不給上層的路徑"
    assert web.get(f"/web/v1/spaces/{space}/entries", headers=friend).status_code == 200, "被分享的人照舊用 s<編號> 打開"


def write_unreachable(path, data: bytes) -> None:
    """建一個結尾是句點的檔案（網頁與程式定址不到的名稱）。Windows 一般的寫法會把結尾的句點去掉，
    變成另一個名稱（或撞到同名的資料夾），要用長路徑的寫法才建得出來。"""
    # 不能用 extended()：它先 abspath，結尾的句點就被去掉了。
    raw = "\\\\?\\" + os.path.abspath(str(path.parent)) + "\\" + path.name if os.name == "nt" else str(path)
    with open(raw, "wb") as handle:
        handle.write(data)


def test_folder_stats_count_every_level_like_the_listing(web, configured, photos, data_dir):
    (photos / "2026" / "春").mkdir(parents=True)
    (photos / "2026" / "春" / "b.jpg").write_bytes(b"12345")
    (photos / "2026" / "空的").mkdir()
    write_unreachable(photos / "看不到的.", b"x" * 100)
    if hasattr(os, "symlink") and os.name != "nt":
        os.symlink(data_dir, photos / "捷徑")
    headers = login(web, OWNER)
    reply = web.get("/web/v1/spaces/drive/stats/相片", headers=headers)
    assert reply.status_code == 200
    assert reply.json == {"path": "相片", "size": 15, "folders": 3, "files": 2, "truncated": False}, "所有層，不含資料夾自己"
    whole = web.get("/web/v1/spaces/drive/stats", headers=headers).json
    assert whole["path"] == "" and whole["files"] == 2, "根目錄的內部資料夾不算"
    file = web.get("/web/v1/spaces/drive/stats/相片/a.jpg", headers=headers).json
    assert file == {"path": "相片/a.jpg", "size": 10, "folders": 0, "files": 1, "truncated": False}
    assert web.get("/web/v1/spaces/drive/stats/沒有", headers=headers).status_code == 404


def test_viewer_can_see_folder_stats_of_the_share_only(web, configured, photos, data_dir):
    (data_dir / "私人").mkdir()
    space = share(configured, "相片")
    headers = login(web, FRIEND)
    reply = web.get(f"/web/v1/spaces/{space}/stats", headers=headers)
    assert reply.json == {"path": "", "size": 10, "folders": 0, "files": 1, "truncated": False}, "只給相對路徑"
    assert web.get("/web/v1/spaces/drive/stats/私人", headers=headers).status_code == 403
    assert web.get("/web/v1/spaces/drive/stats", headers={}).status_code == 401


def test_search_finds_names_on_every_level(web, configured, photos, data_dir):
    (photos / "2026" / "春").mkdir(parents=True)
    (photos / "2026" / "春" / "A-旅行.JPG").write_bytes(b"12345")
    (photos / "旅行").mkdir()
    write_unreachable(photos / "旅行.", b"x")  # 定址不到的名稱不列
    headers = login(web, OWNER)
    reply = web.get("/web/v1/spaces/drive/search?q=旅行", headers=headers)
    assert reply.status_code == 200
    found = reply.json
    assert found["truncated"] is False
    assert [item["path"] for item in found["results"]] == ["相片/旅行", "相片/2026/春/A-旅行.JPG"], "淺的先列"
    file = found["results"][1]
    assert file["type"] == "file" and file["size"] == 5 and file["preview"] == "image"
    assert web.get("/web/v1/spaces/drive/search/相片/2026?q=a-旅", headers=headers).json["results"][0]["path"] == "相片/2026/春/A-旅行.JPG", "不分大小寫，從子資料夾開始找"
    assert web.get("/web/v1/spaces/drive/search?q=%20", headers=headers).status_code == 400
    assert web.get("/web/v1/spaces/drive/search/相片/a.jpg?q=a", headers=headers).status_code == 409


def test_search_stays_inside_the_share_and_answers_relative_paths(web, configured, photos, data_dir):
    (data_dir / "私人").mkdir()
    (data_dir / "私人" / "a-secret.jpg").write_bytes(b"x")
    (photos / "子").mkdir()
    (photos / "子" / "a2.jpg").write_bytes(b"x")
    space = share(configured, "相片")
    headers = login(web, FRIEND)
    found = web.get(f"/web/v1/spaces/{space}/search?q=a", headers=headers).json
    assert sorted(item["path"] for item in found["results"]) == ["a.jpg", "子/a2.jpg"], "不給上層路徑，也找不到分享以外的"
    assert web.get("/web/v1/spaces/drive/search?q=a", headers=headers).status_code == 403


def test_search_stops_at_the_limit(service, data_dir):
    for index in range(5):
        (data_dir / f"x{index}.txt").write_bytes(b"")
    target = service.storage.resolve(())
    found = service.storage.search(target, "x", limit=3)
    assert len(found["results"]) == 3 and found["truncated"] is True


def test_slow_request_is_logged_with_route_pattern_only(web, photos, monkeypatch, caplog):
    """處理超過門檻的請求記一行（只記路由樣式，不記檔名）；快的不記。用來分辨慢在服務還是慢在網路上。"""
    import logging

    from arthur_drive_host import api_common

    headers = login(web, OWNER)
    caplog.set_level(logging.WARNING, logger="arthur_drive_host.api_common")
    assert web.get("/web/v1/spaces/drive/entries/相片", headers=headers).status_code == 200
    assert not [r for r in caplog.records if "慢請求" in r.getMessage()], "快的請求不記"

    monkeypatch.setattr(api_common, "SLOW_REQUEST_SECONDS", 0.0)
    assert web.get("/web/v1/spaces/drive/entries/相片", headers=headers).status_code == 200
    slow = [r.getMessage() for r in caplog.records if "慢請求" in r.getMessage()]
    assert len(slow) == 1, slow
    assert "GET /web/v1/spaces/<space>/entries/<path:subpath>" in slow[0]
    assert "狀態 200" in slow[0]
    assert "相片" not in slow[0], "網址裡的檔名不寫進紀錄"

    caplog.clear()
    ticket = web.post("/web/v1/spaces/drive/tickets", json={"path": "相片/a.jpg"}, headers=headers).json["url"]
    web.get(ticket)
    assert not any(ticket.rsplit("/", 1)[-1] in r.getMessage() for r in caplog.records), "下載票不寫進紀錄"


def test_downloading_the_same_file_again_is_one_event_with_a_count(web, configured, photos):
    headers = login(web, OWNER)
    for _ in range(3):
        assert web.get(download(web, "drive", "相片/a.jpg", headers)).status_code == 200
    [event] = events(configured, "download")
    assert event["detail"]["count"] == 3 and event["detail"]["size"] == 10


def test_only_previews_and_downloads_that_send_content_are_recorded(web, configured, photos):
    headers = login(web, OWNER)
    url = "/web/v1/spaces/drive/content/相片/a.jpg"
    etag = web.get(url, headers=headers, buffered=True).headers["ETag"]
    assert web.head(url, headers=headers, buffered=True).status_code == 200
    assert web.get(url, headers={**headers, "If-None-Match": etag}, buffered=True).status_code == 304
    assert web.get(url, headers={**headers, "Range": "bytes=999-"}, buffered=True).status_code == 416
    [event] = events(configured, "preview")
    assert event["detail"].get("count", 1) == 1, "HEAD、304、416 沒有送內容，不算"
    ticket = download(web, "drive", "相片/a.jpg", headers)
    assert web.get(ticket, headers={"Range": "bytes=999-"}, buffered=True).status_code == 416
    assert events(configured, "download") == []


def test_refusals_never_name_the_folders_above_the_start(web, configured, data_dir):
    """說明裡的位置從對方的起點寫起：分享與連結的上層資料夾叫什麼不能透露。擁有者照樣看得到完整的位置。"""
    (data_dir / "家" / "文件" / "專案").mkdir(parents=True)
    for name in ("a.txt", "b.txt"):
        (data_dir / "家" / "文件" / name).write_text(name)
    space = share(configured, "家/文件", role="editor")
    friend = login(web, FRIEND)
    link = {"X-Arthur-Link": configured.links.create(("家", "文件"), expires_at=None, actor="test").code}

    def message(method, path, headers, **options):
        return web.open(f"/web/v1/spaces/{path}", method=method, headers=headers, **options).json["message"]

    assert message("GET", f"{space}/entries/專案/沒有.txt", friend) == "找不到：專案/沒有.txt"
    assert message("DELETE", f"{space}/entries/沒有.txt", friend) == "找不到：沒有.txt"
    assert message("POST", f"{space}/rename", friend, json={"path": "a.txt", "name": "b.txt"}) == "b.txt 已經有同名的項目"
    assert message("GET", "link/entries/沒有.txt", link) == "找不到：沒有.txt"
    assert message("GET", "drive/entries/家/文件/沒有.txt", login(web, OWNER)) == "找不到：家/文件/沒有.txt"


def test_refused_requests_with_an_identity_do_not_flood_the_log(configured, photos):
    link = configured.links.create(("相片",), expires_at=None, actor="test")
    web = create_web_app(configured, rejections_per_minute=5).test_client()
    for index in range(20):
        reply = web.delete(f"/web/v1/spaces/link/entries/{index}.jpg", headers={"X-Arthur-Link": link.code})
        assert reply.status_code == 403
    assert len(events(configured, "rejected", actor=f"link:{link.id}")) == 5


def test_only_files_other_people_send_over_the_internet_are_marked(web, configured, photos, data_dir, monkeypatch):
    """被分享的人、拿連結的人、從公開入口來的程式放的檔案都帶「從網路來的」標記；擁有者與私人入口的程式放的沒有。"""
    import hashlib

    from arthur_drive_host.api_program import create_program_app

    marked: list[bytes] = []

    def record(path):
        with open(path, "rb") as handle:  # 還沒換到正式位置時就標好，內容已經收齊
            marked.append(handle.read())

    monkeypatch.setattr("arthur_drive_host.storage._mark_from_internet", record)

    def send(headers, space, name, data):
        assert web.put(f"/web/v1/spaces/{space}/content/{name}", data=data, headers=headers).status_code == 201

    def send_resumable(headers, space, name, data):
        opened = web.post(f"/web/v1/spaces/{space}/resumable", headers=headers,
                          json={"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        done = web.patch(f"/web/v1/resumable/{opened.json['id']}", data=data,
                         headers={**headers, "Upload-Offset": "0", "Content-Type": "application/offset+octet-stream"})
        assert done.status_code == 200 and done.json["done"] is True

    space = share(configured, "相片", role="editor")
    friend, owner = login(web, FRIEND), login(web, OWNER)
    link = configured.links.create(("相片",), expires_at=None, actor="test", role="editor", access="signed_in",
                                   quota_bytes=rules.LINK_QUOTA_MIN_BYTES)
    visitor = {**login(web, FRIEND), "X-Arthur-Link": link.code}
    _, key = configured.apps.create("diary")
    configured.apps.set_public("diary", True, quota_bytes=rules.LINK_QUOTA_MIN_BYTES)

    def send_program(public, name, data):
        client = create_program_app(configured, public=public).test_client()
        headers = {"Authorization": f"Bearer {key}", "X-Arthur-Sha256": hashlib.sha256(data).hexdigest()}
        assert client.put(f"/api/v1/content/{name}", data=data, headers=headers).status_code == 201

    send(friend, space, "1.txt", b"friend")
    send_resumable(friend, space, "2.txt", b"friend resumable")
    send(visitor, "link", "3.txt", b"visitor")
    send_program(True, "4.txt", b"program on the internet")
    assert marked == [b"friend", b"friend resumable", b"visitor", b"program on the internet"]
    marked.clear()
    send(owner, "drive", "5.txt", b"owner")
    send_resumable(owner, "drive", "6.txt", b"owner resumable")
    send_program(False, "7.txt", b"program at home")
    assert marked == []
