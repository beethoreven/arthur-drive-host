"""時間的寫法：資料庫與 API 一律存 UTC；清醒時段用這台電腦的本地時間。"""

from __future__ import annotations

import datetime as dt

UTC = dt.timezone.utc


def utcnow() -> dt.datetime:
    return dt.datetime.now(UTC)


def to_iso(value: dt.datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def from_iso(text: str | None) -> dt.datetime | None:
    if not text:
        return None
    value = dt.datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError(f"時間要帶時區：{text!r}")
    return value.astimezone(UTC)


def from_timestamp_ns(value: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(value / 1e9, UTC)


def to_local_naive(value: dt.datetime) -> dt.datetime:
    """UTC 時間 → 這台電腦的本地時間（不帶時區），給清醒時段的規則用。"""
    return value.astimezone().replace(tzinfo=None)


def local_naive_to_utc(value: dt.datetime) -> dt.datetime:
    """本地時間（不帶時區）→ UTC。Python 會把不帶時區的時間當成這台電腦的本地時間。"""
    return value.astimezone(UTC)
