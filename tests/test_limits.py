"""公開入口的次數上限、被拒絕的請求寫進紀錄的上限、一次性的下載票（limits.py）。用假的時鐘。"""

from __future__ import annotations

import pytest

from arthur_drive_host.limits import RateLimit, RejectionLog, Tickets


class Monotonic:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def tick():
    return Monotonic()


def test_rate_limit_allows_a_burst_then_refills(tick):
    limit = RateLimit(60, clock=tick)
    assert all(limit.allow() for _ in range(60)), "網頁剛打開時的一小波請求可以一次用完"
    assert not limit.allow()
    assert limit.retry_after() == 1
    tick.now += 1.0
    assert limit.allow() and not limit.allow(), "每秒補一個"
    tick.now += 3600
    assert sum(limit.allow() for _ in range(100)) == 60, "最多存一分鐘的量"


def test_retry_after_for_slow_limits(tick):
    limit = RateLimit(2, clock=tick)
    limit.allow()
    limit.allow()
    assert limit.retry_after() == 30


def test_rejection_log_counts_what_it_skips(events, tick):
    log = RejectionLog(events, 2, clock=tick)
    assert log.record("anonymous", "/a", reason="x") and log.record("anonymous", "/b", reason="x")
    assert not log.record("anonymous", "/c", reason="x") and not log.record("anonymous", "/d", reason="x")
    assert len(events.query(action="rejected")) == 2
    tick.now += 30
    assert log.record("anonymous", "/e", reason="x")
    latest = events.query(action="rejected", limit=1)[0]
    assert latest["path"] == "/e" and latest["detail"]["suppressed"] == 2, "沒寫進去的筆數併進下一筆"
    tick.now += 30
    log.record("anonymous", "/f", reason="x")
    assert "suppressed" not in events.query(action="rejected", limit=1)[0]["detail"]


def test_ticket_is_single_use(tick):
    tickets = Tickets(60, clock=tick)
    code = tickets.issue(principal_kind="user", email="a@b.co", link_id=None, space="s1", relative=["x.txt"])
    ticket = tickets.redeem(code)
    assert ticket.relative == ("x.txt",) and ticket.email == "a@b.co"
    assert tickets.redeem(code) is None
    assert tickets.redeem("made-up") is None


def test_ticket_expires(tick):
    tickets = Tickets(60, clock=tick)
    code = tickets.issue(principal_kind="link", email=None, link_id=3, space="link", relative=[])
    tick.now += 60
    assert tickets.redeem(code) is None


def test_outstanding_tickets_are_capped(tick, monkeypatch):
    monkeypatch.setattr(Tickets, "MAX_OUTSTANDING", 3)
    tickets = Tickets(60, clock=tick)
    issue = lambda: tickets.issue(principal_kind="owner", email="me@x.co", link_id=None, space="drive", relative=[])  # noqa: E731
    for _ in range(3):
        issue()
    with pytest.raises(OverflowError):
        issue()
    tick.now += 61
    issue()  # 滿了的時候先清掉過期的


def test_keyed_limits_are_separate_and_forget_idle_keys():
    from arthur_drive_host.limits import KeyedRateLimit

    now = [0.0]
    limits = KeyedRateLimit(2, max_keys=2, clock=lambda: now[0])
    assert limits.allow("a") and limits.allow("a") and not limits.allow("a")
    assert limits.allow("b"), "每個 key 各自計數"
    now[0] += 120  # a、b 都補滿了
    assert limits.allow("c"), "滿了先丟掉已經補滿的，不會因為記太多而擋人"
    assert len(limits._buckets) <= 2
