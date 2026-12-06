"""網頁的登入憑證：只存雜湊、閒置 90 天才過期、每用一次重新起算、發出 180 天一定過期、最後使用時間最多每小時寫一次。"""

from __future__ import annotations

import pytest

from arthur_drive_host.sessions import TOKEN_PREFIX, Sessions

EMAIL = "friend@gmail.com"


@pytest.fixture
def sessions(db, clock):
    return Sessions(db, clock=clock)


def test_only_the_hash_is_stored(sessions, db):
    session, token = sessions.create(EMAIL, "  Mozilla/5.0  ")
    assert token.startswith(TOKEN_PREFIX) and len(token) > 40
    assert session.email == EMAIL and session.client == "Mozilla/5.0"
    rows = [tuple(row) for row in db.connection().execute("SELECT * FROM sessions")]
    assert not any(token in str(value) for row in rows for value in row), "資料庫裡沒有憑證本身"
    assert sessions.authenticate(token).id == session.id


@pytest.mark.parametrize("token", [None, "", "not-ours", TOKEN_PREFIX + "x" * 300, TOKEN_PREFIX + "unknown"])
def test_unknown_or_malformed_tokens(sessions, token):
    assert sessions.authenticate(token) is None


@pytest.mark.parametrize(
    "token", [TOKEN_PREFIX + "x" * 42, TOKEN_PREFIX + "x" * 44, TOKEN_PREFIX + "x" * 42 + "!", "ads-" + "x" * 43]
)
def test_tokens_in_the_wrong_format_never_reach_the_database(sessions, db, monkeypatch, token):
    """格式不對的憑證一定查不到：不查資料庫（亂送的請求不會每一個都打到資料庫）。"""

    def refuse():
        raise AssertionError("不該查資料庫")

    monkeypatch.setattr(db, "connection", refuse)
    assert sessions.authenticate(token) is None


def test_last_used_time_is_written_at_most_hourly(sessions, clock):
    session, token = sessions.create(EMAIL, None)
    clock.advance(minutes=59)
    assert sessions.authenticate(token).last_used_at == session.last_used_at
    clock.advance(minutes=2)
    assert sessions.authenticate(token).last_used_at != session.last_used_at


def test_sliding_expiry(sessions, clock):
    _, token = sessions.create(EMAIL, None)
    for _ in range(2):  # 每 80 天用一次：一直有效
        clock.advance(days=80)
        assert sessions.authenticate(token) is not None
    clock.advance(days=90)
    assert sessions.authenticate(token) is None, "閒置 90 天就過期"
    assert sessions.list(EMAIL) == [], "過期的順便刪掉"


def test_revoke(sessions):
    first, first_token = sessions.create(EMAIL, "phone")
    _, second_token = sessions.create(EMAIL, "laptop")
    _, other_token = sessions.create("other@gmail.com", None)
    assert sessions.revoke(first.id) and not sessions.revoke(first.id)
    assert sessions.authenticate(first_token) is None
    assert sessions.revoke_token(second_token) and sessions.authenticate(second_token) is None
    sessions.create(EMAIL, "tablet")
    assert sessions.revoke_all(EMAIL) == 1
    assert sessions.authenticate(other_token) is not None, "別人的不受影響"


def test_purge_expired(sessions, clock):
    sessions.create(EMAIL, None)
    clock.advance(days=60)
    _, fresh = sessions.create("other@gmail.com", None)
    clock.advance(days=31)
    assert sessions.purge_expired() == 1
    assert sessions.authenticate(fresh) is not None


def test_tokens_expire_after_180_days_however_often_used(sessions, clock):
    """被偷走的登入憑證不能靠偶爾用一次永遠有效。"""
    _, token = sessions.create(EMAIL, None)
    for _ in range(17):
        clock.advance(days=10)
        assert sessions.authenticate(token) is not None
    clock.advance(days=10)
    assert sessions.authenticate(token) is None
    assert sessions.list(EMAIL) == []


def test_purge_removes_tokens_past_their_maximum_age(sessions, clock):
    session, token = sessions.create(EMAIL, None)
    for _ in range(18):
        clock.advance(days=10)
        sessions.purge_expired()
        sessions.authenticate(token)
    assert not sessions.active(session.id)
