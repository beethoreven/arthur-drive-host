"""程式與金鑰。"""

from __future__ import annotations

import pytest

from arthur_drive_host.authz import AppError, Apps, hash_key, relative_to, scope


@pytest.fixture
def apps(db, clock):
    return Apps(db, clock=clock)


def test_create_returns_key_once_and_stores_only_hash(apps, db):
    app, key = apps.create("diary")
    assert key.startswith("ad_") and len(key) > 40
    assert app.root == ("apps", "diary") and app.key_hint == key[:7]
    row = db.connection().execute("SELECT * FROM apps WHERE name = 'diary'").fetchone()
    assert row["key_hash"] == hash_key(key)
    assert key not in [str(value) for value in tuple(row)], "資料庫裡不能有金鑰本身"


@pytest.mark.parametrize("name", ["", "-x", "has space", "中文", "a" * 41, "a/b", "a.b"])
def test_invalid_names(apps, name):
    with pytest.raises(AppError):
        apps.create(name)


@pytest.mark.parametrize("root", ["../x", ".arthur-drive/x", ".ARTHUR-DRIVE", "a\\b", "a//b", "CON"])
def test_invalid_roots(apps, root):
    with pytest.raises(AppError):
        apps.create("x", root)


def test_root_can_be_whole_drive_or_custom(apps):
    assert apps.create("all", "/")[0].root == ()
    assert apps.create("photos", "Photos/Phone")[0].root == ("Photos", "Phone")


def test_names_are_unique_ignoring_case(apps):
    apps.create("Diary")
    with pytest.raises(AppError):
        apps.create("diary")


def test_authenticate(apps):
    app, key = apps.create("diary")
    assert apps.authenticate(key).name == "diary"
    for wrong in (None, "", key + "x", key[3:], "Bearer " + key, "ad_" + "x" * 300):
        assert apps.authenticate(wrong) is None, f"{wrong!r} 不該通過"


def test_disable_and_enable(apps):
    _, key = apps.create("diary")
    apps.set_enabled("diary", False)
    assert apps.authenticate(key) is None, "停用後下一個請求就被拒絕"
    apps.set_enabled("diary", True)
    assert apps.authenticate(key) is not None


def test_rotate_key(apps):
    _, old = apps.create("diary")
    app, new = apps.rotate_key("diary")
    assert apps.authenticate(old) is None and apps.authenticate(new) is not None
    assert app.key_hint == new[:7]


def test_remove(apps):
    _, key = apps.create("diary")
    apps.remove("diary")
    assert apps.authenticate(key) is None
    with pytest.raises(AppError):
        apps.get("diary")


def test_touch_is_throttled(apps, clock):
    app, _ = apps.create("diary")
    apps.touch(app, "arthur-drive-client/0.1.0")
    first = apps.get("diary").last_seen_at
    clock.advance(seconds=30)
    apps.touch(app, "arthur-drive-client/0.1.0")
    assert apps.get("diary").last_seen_at == first, "一分鐘內不重複寫資料庫"
    apps.touch(app, "arthur-drive-client/0.2.0")
    assert apps.get("diary").last_client == "arthur-drive-client/0.2.0", "用戶端版本變了就馬上記下"
    clock.advance(seconds=61)
    apps.touch(app, "arthur-drive-client/0.2.0")
    assert apps.get("diary").last_seen_at != first


def test_scope_keeps_program_inside_its_root(apps):
    app, _ = apps.create("diary")
    assert scope(app, ("2026", "a.txt")) == ("apps", "diary", "2026", "a.txt")
    assert relative_to(app, ("apps", "diary", "2026", "a.txt")) == "2026/a.txt"
