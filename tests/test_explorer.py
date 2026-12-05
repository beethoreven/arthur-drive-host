"""檔案總管的改動進活動紀錄：整理原始事件的規則（純計算），以及在 Windows 上真的監看一個資料夾。"""

from __future__ import annotations

import time

import pytest

from arthur_drive_host.explorer import (
    ADDED,
    MODIFIED,
    REMOVED,
    RENAMED_NEW,
    RENAMED_OLD,
    ChangeAggregator,
    OwnWrites,
)


def summary(changes):
    return [(c.action, "/".join(c.segments), "/".join(c.to) if c.to else None, c.count) for c in changes]


def make(dirs=()):
    folders = {tuple(path.split("/")) for path in dirs}
    return ChangeAggregator(lambda segments: segments in folders, merge_window=2.0, bulk_threshold=3)


def feed(agg, events, at=0.0):
    for action, path in events:
        agg.feed(action, tuple(path.split("/")), at)


def test_events_wait_until_quiet_then_become_one_line():
    agg = make()
    feed(agg, [(ADDED, "a.txt"), (MODIFIED, "a.txt"), (MODIFIED, "a.txt")])
    assert agg.flush(1.0) == [], "還在變動的不急著記"
    assert summary(agg.flush(2.5)) == [("add", "a.txt", None, 1)]
    assert not agg.has_pending


def test_save_via_temp_file_is_one_modify_and_the_temp_file_is_not_recorded():
    agg = make()
    feed(agg, [(ADDED, "~tmp1.docx"), (MODIFIED, "~tmp1.docx"), (REMOVED, "報告.docx"),
               (RENAMED_OLD, "~tmp1.docx"), (RENAMED_NEW, "報告.docx")])
    assert summary(agg.flush(5)) == [("modify", "報告.docx", None, 1)]


def test_word_style_save_rename_away_then_back_is_one_modify():
    agg = make()
    feed(agg, [(RENAMED_OLD, "a.docx"), (RENAMED_NEW, "~WRL0001.tmp"), (ADDED, "~WRD0000.tmp"),
               (RENAMED_OLD, "~WRD0000.tmp"), (RENAMED_NEW, "a.docx"), (REMOVED, "~WRL0001.tmp")])
    assert summary(agg.flush(5)) == [("modify", "a.docx", None, 1)]


def test_rename_and_cross_folder_move():
    agg = make(dirs=("相片",))
    feed(agg, [(RENAMED_OLD, "a.txt"), (RENAMED_NEW, "b.txt")])
    feed(agg, [(REMOVED, "c.txt"), (ADDED, "相片/c.txt")])
    assert sorted(summary(agg.flush(5))) == [("move", "c.txt", "相片/c.txt", 1), ("rename", "a.txt", "b.txt", 1)]


def test_folder_modified_events_are_not_recorded():
    agg = make(dirs=("相片",))
    feed(agg, [(MODIFIED, "相片")])
    assert agg.flush(5) == []


def test_dragging_in_a_folder_is_one_line_with_a_count():
    agg = make(dirs=("相簿", "相簿/2026"))
    feed(agg, [(ADDED, "相簿"), (ADDED, "相簿/2026"), (ADDED, "相簿/2026/1.jpg"), (ADDED, "相簿/2026/2.jpg")])
    assert summary(agg.flush(5)) == [("add", "相簿", None, 4)]


def test_many_items_in_one_folder_become_add_many():
    agg = make()
    feed(agg, [(ADDED, f"收件匣/{n}.jpg") for n in range(10)])
    assert summary(agg.flush(5)) == [("add_many", "收件匣", None, 10)]
    feed(agg, [(REMOVED, f"收件匣/{n}.jpg") for n in range(10)])
    assert summary(agg.flush(10)) == [("delete_many", "收件匣", None, 10)]


def test_deletes_list_each_top_level_item_for_keeping_a_copy():
    agg = make(dirs=())
    feed(agg, [(REMOVED, "a.txt"), (REMOVED, "資料夾"), (REMOVED, "資料夾/裡面.txt")])
    changes = agg.flush(5)
    assert sorted(summary(changes)) == [("delete", "a.txt", None, 1), ("delete", "資料夾", None, 2)]
    assert sorted(item for change in changes for item in change.items) == [("a.txt",), ("資料夾",)], (
        "資料夾底下的不另外列：留複本時整個資料夾一起"
    )
    feed(agg, [(REMOVED, f"收件匣/{n}.jpg") for n in range(5)])
    [many] = agg.flush(10)
    assert many.action == "delete_many" and sorted(many.items) == [("收件匣", f"{n}.jpg") for n in range(5)]


def test_a_rename_waits_for_both_sides():
    agg = make()
    agg.feed(RENAMED_OLD, ("a.txt",), 0.0)
    agg.feed(RENAMED_NEW, ("b.txt",), 1.9)
    assert agg.flush(2.1) == [], "另一邊還沒安靜，兩邊一起等"
    assert summary(agg.flush(4.0)) == [("rename", "a.txt", "b.txt", 1)]


def test_own_writes_are_claimed_with_and_without_subtree():
    now = [0.0]
    own = OwnWrites(monotonic=lambda: now[0], ttl=10)
    own.claim(("A", "b.txt"))
    own.claim(("資料夾",), subtree=True)
    assert own.claimed(("a", "B.TXT")), "不分大小寫"
    assert own.claimed(("資料夾", "裡面", "c.txt"))
    assert not own.claimed(("A",)), "只登記檔案本身時，上層不算"
    now[0] = 11
    assert not own.claimed(("a", "b.txt")), "過期之後就不算了"


# ---------------------------------------------------------------- 真的監看（Windows）


def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


@pytest.fixture
def watcher(service, monkeypatch):
    from arthur_drive_host import explorer

    monkeypatch.setattr(explorer, "MERGE_WINDOW", 0.5)
    handed: list[tuple[str, ...]] = []
    watch = explorer.ExplorerWatcher(
        service.root, service.events, service.require_storage().own_writes, service.settings,
        on_change=service.require_folder_quotas().invalidate, on_deleted=handed.append,
    )
    watch.deleted_items = handed
    watch._aggregator._window = 0.5
    watch.start()
    yield watch
    watch.stop()


def explorer_events(service):
    return [(e["action"], e["path"], e["detail"].get("to"), e["detail"].get("count"))
            for e in reversed(service.events.query(actor="explorer"))]


@pytest.mark.windows
def test_watching_records_changes_made_directly(service, watcher, data_dir):
    (data_dir / "a.txt").write_bytes(b"1")
    assert wait_for(lambda: ("add", "a.txt", None, None) in explorer_events(service))
    (data_dir / "a.txt").rename(data_dir / "b.txt")
    assert wait_for(lambda: ("rename", "a.txt", "b.txt", None) in explorer_events(service))
    (data_dir / "b.txt").unlink()
    assert wait_for(lambda: ("delete", "b.txt", None, None) in explorer_events(service))
    assert wait_for(lambda: ("b.txt",) in watcher.deleted_items), "刪除交給留複本的那一邊"
    (data_dir / "大量").mkdir()
    time.sleep(1.0)
    for n in range(40):
        (data_dir / "大量" / f"{n}.txt").write_bytes(b"x")
    assert wait_for(lambda: ("add_many", "大量", None, 40) in explorer_events(service)), explorer_events(service)


@pytest.mark.windows
def test_the_services_own_writes_are_not_recorded_twice(service, watcher, data_dir):
    storage = service.require_storage()
    upload = storage.begin_upload(("經過阿舍雲.txt",), 3, None, "admin")
    upload.write(b"abc")
    upload.commit()
    storage.rename(("經過阿舍雲.txt",), "改名.txt", "admin")
    storage.mkdir(("新資料夾", "第二層"), "admin")
    storage.delete(("改名.txt",), "admin")
    (data_dir / "直接放的.txt").write_bytes(b"1")  # 對照組：確定監看有在跑
    assert wait_for(lambda: any(e[1] == "直接放的.txt" for e in explorer_events(service)))
    time.sleep(1.0)
    assert [e for e in explorer_events(service) if e[1] != "直接放的.txt"] == [], explorer_events(service)


@pytest.mark.windows
def test_restart_records_the_unwatched_span(service, data_dir):
    from arthur_drive_host.explorer import ExplorerWatcher

    def make_watcher():
        return ExplorerWatcher(service.root, service.events, service.require_storage().own_writes, service.settings)

    first = make_watcher()
    first.start()
    assert service.events.query(action="explorer_missed") == [], "第一次監看不記"
    first.stop()
    second = make_watcher()
    second.start()
    second.stop()
    [missed] = service.events.query(action="explorer_missed")
    assert missed["detail"]["reason"] == "not_running" and missed["detail"]["since"]
