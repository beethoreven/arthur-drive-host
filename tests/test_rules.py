"""服務規則：清醒時段、空間上限。全部是純計算，時間都是本地時間（naive）。"""

from __future__ import annotations

import datetime as dt

import pytest

from arthur_drive_host.core import rules
from arthur_drive_host.core.rules import GB, Window

DAY = dt.datetime(2026, 12, 4)
DEFAULT = rules.parse_schedule(rules.DEFAULT_SCHEDULE)


def at(hours: int, minutes: int = 0, *, day: int = 0) -> dt.datetime:
    return DAY + dt.timedelta(days=day, hours=hours, minutes=minutes)


# ---------------------------------------------------------------- 時間與時段的寫法


@pytest.mark.parametrize(
    ("text", "allow_24", "expected"),
    [
        ("09:00", False, 540),
        ("9:05", False, 545),
        (" 23:59 ", False, 1439),
        ("00:00", False, 0),
        ("24:00", True, 1440),
    ],
)
def test_parse_hhmm_accepts(text, allow_24, expected):
    assert rules.parse_hhmm(text, allow_24=allow_24) == expected, f"{text!r} 應該是 {expected} 分鐘"


@pytest.mark.parametrize(
    ("text", "allow_24"),
    [("24:00", False), ("24:01", True), ("12:60", False), ("1200", False), ("", False), ("ab:cd", False)],
)
def test_parse_hhmm_rejects(text, allow_24):
    with pytest.raises(ValueError):
        rules.parse_hhmm(text, allow_24=allow_24)


def test_parse_window_forms():
    assert rules.parse_window("09:00-24:00") == Window(540, 1440)
    assert rules.parse_window("22:00–02:00") == Window(1320, 120), "en dash 也要接受，跨午夜的時段 end < start"
    assert rules.parse_window({"start": "00:00", "end": "24:00"}) == Window(0, 1440)
    assert Window(540, 1440).to_dict() == {"start": "09:00", "end": "24:00"}
    assert str(Window(1320, 120)) == "22:00–02:00"


@pytest.mark.parametrize("raw", ["09:00-09:00", {"start": "09:00"}, "24:00-09:00", "09:00", 5])
def test_parse_window_rejects(raw):
    with pytest.raises(ValueError):
        rules.parse_window(raw)


def test_occurrences_merges_adjacent_windows():
    windows = rules.parse_schedule(["09:00-24:00", "00:00-02:00"])
    spans = rules.occurrences(windows, at(12), at(12, day=1))
    assert spans[0] == (at(9), at(2, day=1)), "24:00 結束、00:00 開始的兩段要接成一段"


def test_occurrences_empty_inputs():
    assert rules.occurrences(DEFAULT, at(12), at(12)) == []
    assert rules.occurrences((), at(0), at(0, day=3)) == []


# ---------------------------------------------------------------- 要不要撐住不睡


def test_inside_window_holds_until_window_end():
    decision = rules.decide_awake(now=at(10), windows=DEFAULT)
    assert decision.hold and decision.reasons == ("window",)
    assert decision.current_window == (at(9), at(0, day=1))
    assert decision.next_wake == at(9, day=1)
    assert decision.reevaluate_at == at(0, day=1), "時段結束時要重新判斷"


def test_outside_window_sleeps_and_wakes_at_next_start():
    decision = rules.decide_awake(now=at(3), windows=DEFAULT)
    assert not decision.hold and decision.reasons == ()
    assert decision.current_window is None
    assert decision.next_wake == at(9)
    assert decision.reevaluate_at == at(9)


def test_skip_releases_hold_and_wakes_at_the_following_window():
    decision = rules.decide_awake(now=at(10), windows=DEFAULT, skip_until=at(0, day=1))
    assert not decision.hold, "按了「現在可以睡了」就不再因為時段撐住"
    assert decision.current_window == (at(9), at(0, day=1)), "目前的時段照樣列出"
    assert decision.next_wake == at(9, day=1)
    assert decision.reevaluate_at == at(0, day=1)


def test_expired_skip_is_ignored():
    decision = rules.decide_awake(now=at(10), windows=DEFAULT, skip_until=at(9, minutes=30))
    assert decision.hold and decision.reasons == ("window",)


def test_keep_awake_extends_past_window_end():
    before = rules.decide_awake(now=at(23), windows=DEFAULT, keep_awake_until=at(2, day=1))
    assert before.reasons == ("window", "manual")
    assert before.reevaluate_at == at(0, day=1)

    after = rules.decide_awake(now=at(0, 30, day=1), windows=DEFAULT, keep_awake_until=at(2, day=1))
    assert after.hold and after.reasons == ("manual",), "時段結束後，手動延長的部分還要撐住"
    assert after.reevaluate_at == at(2, day=1)

    expired = rules.decide_awake(now=at(2, 1, day=1), windows=DEFAULT, keep_awake_until=at(2, day=1))
    assert not expired.hold


def test_keep_awake_overrides_skip():
    decision = rules.decide_awake(
        now=at(10), windows=DEFAULT, skip_until=at(0, day=1), keep_awake_until=at(12)
    )
    assert decision.hold and decision.reasons == ("manual",)
    assert decision.reevaluate_at == at(12)


def test_transfer_holds_outside_window():
    decision = rules.decide_awake(now=at(3), windows=DEFAULT, transfer_hold_until=at(5))
    assert decision.hold and decision.reasons == ("transfer",)
    assert decision.reevaluate_at == at(5)


def test_window_across_midnight():
    windows = rules.parse_schedule(["22:00-02:00"])
    decision = rules.decide_awake(now=at(1), windows=windows)
    assert decision.hold
    assert decision.current_window == (at(22, day=-1), at(2))
    assert decision.next_wake == at(22)
    assert decision.reevaluate_at == at(2)


def test_adjacent_windows_do_not_release_at_midnight():
    windows = rules.parse_schedule(["09:00-24:00", "00:00-02:00"])
    decision = rules.decide_awake(now=at(23, 59), windows=windows)
    assert decision.current_window == (at(9), at(2, day=1))
    assert decision.reevaluate_at == at(2, day=1), "午夜不應該短暫放手"


def test_empty_schedule_never_holds_or_wakes():
    decision = rules.decide_awake(now=at(10), windows=())
    assert not decision.hold
    assert decision.next_wake is None and decision.reevaluate_at is None


# ---------------------------------------------------------------- 預計在線的時段（給用戶端）


def test_online_spans_follow_the_schedule():
    spans = rules.online_spans(now=at(10), windows=DEFAULT, days=2)
    assert spans[0] == (at(9), at(0, day=1)), "目前所在的時段也要列出，開始時間可以早於現在"
    assert spans[1] == (at(9, day=1), at(0, day=2))


def test_online_spans_drop_skipped_windows():
    spans = rules.online_spans(now=at(10), windows=DEFAULT, days=2, skip_until=at(0, day=1))
    assert spans[0] == (at(9, day=1), at(0, day=2)), "按了「現在可以睡了」，今天剩下的時段不算"


def test_online_spans_include_keep_awake():
    spans = rules.online_spans(now=at(23), windows=DEFAULT, days=1, keep_awake_until=at(2, day=1))
    assert spans[0] == (at(9), at(2, day=1)), "手動延長要接在時段後面"
    spans = rules.online_spans(now=at(3), windows=DEFAULT, days=1, keep_awake_until=at(5))
    assert spans[0] == (at(3), at(5)), "時段外的手動延長自成一段"


# ---------------------------------------------------------------- 空間上限


@pytest.mark.parametrize(("value", "expected"), [(100, 100), (1000, 1000), ("500", 500), (500.0, 500), (" 250 ", 250)])
def test_quota_accepts(value, expected):
    assert rules.validate_setting_int("quota_gb", value) == expected


@pytest.mark.parametrize("value", [99, 1001, 0, -5, 500.5, True, "abc", None, "5e2"])
def test_quota_rejects(value):
    with pytest.raises(ValueError, match="空間上限"):
        rules.validate_setting_int("quota_gb", value)


def test_setting_defaults_are_inside_their_ranges():
    for name, (low, high, default) in rules.SETTING_LIMITS.items():
        assert low <= default <= high, f"{name} 的預設值不在範圍內"
        assert name in rules.SETTING_NAMES, f"{name} 要有給人看的名稱"
    assert rules.SETTING_LIMITS["quota_gb"] == (100, 1000, 500), "空間上限：100–1000 GB，預設 500 GB"


def test_default_ports_are_outside_the_range_windows_hands_out():
    """49152–65535 是 Windows 的動態埠範圍：管理入口用 0 請系統挑埠號時，可能正好挑到預設的埠號。"""
    ports = [rules.SETTING_LIMITS[name][2] for name in ("private_port", "public_port")]
    assert all(port < 49152 for port in ports) and len(set(ports)) == 2


QUOTA = 100 * GB
PLENTY = 2000 * GB


def test_space_exactly_at_quota_is_allowed():
    verdict = rules.check_space(used=QUOTA - 10, reserved=0, incoming=10, quota=QUOTA, disk_free=PLENTY)
    assert verdict.ok


def test_space_one_byte_over_quota_is_rejected():
    verdict = rules.check_space(used=QUOTA - 10, reserved=0, incoming=11, quota=QUOTA, disk_free=PLENTY)
    assert not verdict.ok and verdict.code == "quota_exceeded"
    assert "空間已滿" in (verdict.message or "")


def test_space_counts_reserved_uploads():
    verdict = rules.check_space(used=QUOTA - 10, reserved=5, incoming=6, quota=QUOTA, disk_free=PLENTY)
    assert verdict.code == "quota_exceeded", "其他正在上傳、已預留的量也要算進去"


def test_space_already_over_quota_rejects_everything():
    verdict = rules.check_space(used=QUOTA + 1, reserved=0, incoming=0, quota=QUOTA, disk_free=PLENTY)
    assert verdict.code == "quota_exceeded", "用量已經超過上限（例如用檔案總管放進來的），連空檔案都不收"


def test_space_keeps_minimum_free_disk():
    free = rules.MIN_FREE_DISK_BYTES + 10
    assert rules.check_space(used=0, reserved=0, incoming=10, quota=QUOTA, disk_free=free).ok
    verdict = rules.check_space(used=0, reserved=0, incoming=11, quota=QUOTA, disk_free=free)
    assert verdict.code == "disk_full"


@pytest.mark.parametrize(
    ("count", "text"),
    [(0, "0 bytes"), (1023, "1023 bytes"), (1024, "1.0 KB"), (1536, "1.5 KB"), (150 * 1024, "150 KB"), (500 * GB, "500 GB")],
)
def test_format_bytes(count, text):
    assert rules.format_bytes(count) == text


# ---------------------------------------------------------------- 權限與網頁的設定


def test_roles():
    assert rules.higher_role("viewer", "editor") == "editor" and rules.higher_role(None, "viewer") == "viewer"
    assert rules.role_allows("editor", "viewer") and not rules.role_allows("viewer", "editor")
    assert not rules.role_allows(None, "viewer")
    with pytest.raises(ValueError):
        rules.validate_role("owner")  # 擁有者不能用分享給


@pytest.mark.parametrize(
    ("value", "expected"),
    [(" Friend@Gmail.com ", "friend@gmail.com"), ("a.b+tag@example.co.uk", "a.b+tag@example.co.uk")],
)
def test_email_accepts(value, expected):
    assert rules.validate_email(value) == expected


@pytest.mark.parametrize("value", ["", "friend", "friend@gmail", "a b@gmail.com", None, 42, "x" * 250 + "@a.co"])
def test_email_rejects(value):
    with pytest.raises(ValueError):
        rules.validate_email(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://someone.github.io", "https://someone.github.io/"),
        ("https://someone.github.io/arthur-drive-web", "https://someone.github.io/arthur-drive-web/"),
        ("https://someone.github.io/web/index.html", "https://someone.github.io/web/index.html"),
        ("HTTPS://Someone.GitHub.io/", "https://someone.github.io/"),
        ("http://localhost:8000/", "http://localhost:8000/"),
    ],
)
def test_web_url_accepts(value, expected):
    assert rules.validate_web_url(value) == expected


@pytest.mark.parametrize(
    "value",
    ["http://example.com/", "ftp://example.com/", "https://", "https://a.io/?x=1", "https://a.io/#x", "https://u:p@a.io/"],
)
def test_web_url_rejects(value):
    with pytest.raises(ValueError):
        rules.validate_web_url(value)


def test_origins():
    assert rules.validate_origin("https://someone.github.io/") == "https://someone.github.io"
    assert rules.validate_origin("http://127.0.0.1:5500") == "http://127.0.0.1:5500"
    for bad in ("https://someone.github.io/web", "http://example.com", "https://a.io:notaport"):
        with pytest.raises(ValueError):
            rules.validate_origin(bad)


def test_preview_types_come_from_the_table():
    assert rules.preview_type("相片.JPG") == ("image", "image/jpeg")
    assert rules.preview_type("a.txt")[1] == "text/plain; charset=utf-8"
    for name in ("page.html", "logo.svg", "run.exe", "noext"):
        assert rules.preview_type(name) is None, "可以帶腳本或不認得的類型不預覽"


# ---------------------------------------------------------------- 別人不能放的檔案類型


@pytest.mark.parametrize(
    "name",
    ["setup.exe", "Invoice.PDF.lnk", "share.url", "x.library-ms", "run.Bat", "desktop.ini", "tool.PY", "a.pyw", "b.pyz",
     "remote.rdp", "app.jnlp", "報表.xlsm", "合約.docm", "簡報.pptm", "app.apk", "disk.iso"],
)
def test_files_that_run_when_opened_are_only_for_the_owner(name):
    assert rules.blocked_for_others(name) and rules.risky_to_open(name)


@pytest.mark.parametrize("name", ["saved page.html", "logo.SVG", "archive.mhtml"])
def test_documents_with_scripts_may_be_uploaded_but_are_not_opened_directly(name):
    assert not rules.blocked_for_others(name) and rules.risky_to_open(name)


@pytest.mark.parametrize("name", ["photo.jpg", "報告.docx", "表格.xlsx", "report.pdf", "notes", "exe", "html", "a.exe.zip"])
def test_ordinary_files_are_neither(name):
    assert not rules.blocked_for_others(name) and not rules.risky_to_open(name)
