"""服務的文字紀錄檔（logs\\host.log）：寫得進去，滿了換成 host.log.old。"""

from __future__ import annotations

import logging

import pytest

from arthur_drive_host import logs


@pytest.fixture
def isolated_root():
    """setup_logging 改的是根 logger：測完把加上去的 handler 拿掉、關掉。"""
    root = logging.getLogger()
    before = list(root.handlers)
    level = root.level
    yield root
    for handler in root.handlers[:]:
        if handler not in before:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)


def test_log_file_is_written_and_rotates_to_old(tmp_path, isolated_root, monkeypatch):
    monkeypatch.setattr(logs, "MAX_LOG_BYTES", 4096)
    logs.setup_logging(str(tmp_path / "logs"), console=False)
    logger = logging.getLogger("arthur_drive_host.test")
    logger.info("第一行：中文也寫得進去")
    current = tmp_path / "logs" / "host.log"
    assert "第一行" in current.read_text(encoding="utf-8")
    for number in range(200):
        logger.info("填滿紀錄檔 %03d %s", number, "x" * 60)
    old = tmp_path / "logs" / "host.log.old"
    assert old.exists(), "滿了要換成 host.log.old"
    assert not (tmp_path / "logs" / "host.log.1").exists(), "舊的叫 .old，不是 .1"
    assert current.stat().st_size <= 4096 and old.stat().st_size <= 4096
    assert sorted(path.name for path in (tmp_path / "logs").iterdir()) == ["host.log", "host.log.old"], "只留一份舊的"


def test_default_limit_is_20_mb():
    assert logs.MAX_LOG_BYTES == 20 * 1024 * 1024
