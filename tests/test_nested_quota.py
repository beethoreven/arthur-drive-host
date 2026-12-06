"""巢狀的分享上限，以及經由連結進來、分享給的權限比連結高的人也要守連結的上限。"""

from __future__ import annotations

import hashlib

from arthur_drive_host.core import rules
from test_api_web import FRIEND, configured, login, share, web  # noqa: F401  (fixtures)

LIMIT = rules.LINK_QUOTA_MIN_BYTES


def test_inner_share_still_has_to_respect_the_outer_shares_quota(web, configured, data_dir):
    (data_dir / "家" / "照片").mkdir(parents=True)
    (data_dir / "家" / "big.bin").write_bytes(b"x" * (LIMIT - 100))
    outer = share(configured, "家", role="editor")
    inner = share(configured, "家/照片", role="editor")
    configured.shares.set_quota(int(outer[1:]), LIMIT, actor="test")
    headers = login(web, FRIEND)
    # 從裡面那一組進去：以前只看那一組（沒設上限），現在外面那一組的上限也要守。
    assert web.put(f"/web/v1/spaces/{inner}/content/a.bin", data=b"a" * 200, headers=headers).status_code == 507
    check = web.post(f"/web/v1/spaces/{inner}/uploads", json={"path": "a.bin", "size": 200}, headers=headers)
    assert check.status_code == 507
    data = b"r" * 200
    resumable = web.post(f"/web/v1/spaces/{inner}/resumable", headers=headers,
                         json={"path": "r.bin", "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    assert resumable.status_code == 507
    assert web.put(f"/web/v1/spaces/{inner}/content/ok.bin", data=b"a" * 50, headers=headers).status_code == 201
    # 裡面那一組的清單也顯示最緊的那個上限。
    quota = web.get(f"/web/v1/spaces/{inner}/entries", headers=headers).json["quota"]
    assert quota["limit"] == LIMIT and quota["used"] == LIMIT - 50


def test_tightest_quota_is_shown(web, configured, data_dir):
    (data_dir / "家" / "照片").mkdir(parents=True)
    outer = share(configured, "家", role="editor")
    inner = share(configured, "家/照片", role="editor")
    configured.shares.set_quota(int(outer[1:]), LIMIT * 5, actor="test")
    configured.shares.set_quota(int(inner[1:]), LIMIT, actor="test")
    headers = login(web, FRIEND)
    assert web.get(f"/web/v1/spaces/{inner}/entries", headers=headers).json["quota"]["limit"] == LIMIT
    assert web.get(f"/web/v1/spaces/{outer}/entries", headers=headers).json["quota"]["limit"] == LIMIT * 5


def test_link_quota_applies_even_when_a_share_gives_a_higher_role(web, configured, data_dir):
    (data_dir / "專案").mkdir()
    (data_dir / "專案" / "big.bin").write_bytes(b"x" * (LIMIT - 100))
    share(configured, "專案", role="editor")  # 分享沒設上限
    link = configured.links.create(("專案",), expires_at=None, actor="test", role=rules.VIEWER,
                                   access=rules.LINK_SIGNED_IN)
    editable = configured.links.create(("專案",), expires_at=None, actor="test", role=rules.EDITOR,
                                       quota_bytes=LIMIT, access=rules.LINK_SIGNED_IN)
    reply = web.post("/web/v1/auth/login", json={"credential": f"good:{FRIEND}"}, headers={"X-Arthur-Link": link.code})
    headers = {"Authorization": f"Bearer {reply.json['token']}", "X-Arthur-Link": link.code}
    # 經由只能檢視的連結進來，分享給的是編輯：權限取分享的，但涵蓋這裡的可以編輯的連結上限照樣要守。
    assert web.put("/web/v1/spaces/link/content/a.bin", data=b"a" * 200, headers=headers).status_code == 507
    assert web.put("/web/v1/spaces/link/content/b.bin", data=b"a" * 50, headers=headers).status_code == 201
    assert editable.quota_bytes == LIMIT
