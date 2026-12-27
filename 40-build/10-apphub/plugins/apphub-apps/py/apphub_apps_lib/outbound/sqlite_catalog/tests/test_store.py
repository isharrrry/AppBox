"""SQLite 本地目录库：建表、读写、事务回滚。"""

import pytest

from apphub_apps_lib.outbound.sqlite_catalog.store import SqliteStore


def test_schema_created_and_crud_works(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    tables = {row["name"] for row in store.query("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"apps", "installs", "sources", "source_catalog", "transfers", "published", "shares", "bindings"} <= tables

    store.execute(
        "INSERT INTO apps(id, name, created_at, updated_at) VALUES (?, ?, ?, ?)",
        ("a1", "演示应用", 1.0, 1.0),
    )
    assert store.query_one("SELECT name FROM apps WHERE id = ?", ("a1",))["name"] == "演示应用"
    store.close()


def test_transaction_rolls_back_on_error(tmp_path):
    store = SqliteStore(tmp_path / "apphub.sqlite3")
    with pytest.raises(RuntimeError):
        with store.transaction() as conn:
            conn.execute("INSERT INTO apps(id, name, created_at, updated_at) VALUES ('x','x',1,1)")
            raise RuntimeError("boom")
    assert store.query("SELECT * FROM apps WHERE id = 'x'") == []
    store.close()
def test_existing_db_gets_public_url_column(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE resource_server_settings ("
        "id INTEGER PRIMARY KEY CHECK (id = 1), enabled INTEGER NOT NULL DEFAULT 0, "
        "bind_host TEXT NOT NULL DEFAULT '0.0.0.0', bind_port INTEGER NOT NULL DEFAULT 7500, "
        "allow_upload INTEGER NOT NULL DEFAULT 0, updated_at REAL)"
    )
    conn.commit()
    conn.close()
    store = SqliteStore(path)
    cols = {row["name"] for row in store.query("PRAGMA table_info(resource_server_settings)")}
    assert "public_url" in cols
    store.close()


def test_existing_db_gets_app_last_used_at_column(tmp_path):
    import sqlite3

    path = tmp_path / "old-apps.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE apps ("
        "id TEXT PRIMARY KEY, external_id TEXT NOT NULL DEFAULT '', source_id TEXT NOT NULL DEFAULT '', "
        "name TEXT NOT NULL DEFAULT '', category TEXT NOT NULL DEFAULT '', "
        "description TEXT NOT NULL DEFAULT '', icon TEXT NOT NULL DEFAULT '', "
        "created_at REAL NOT NULL, updated_at REAL NOT NULL)"
    )
    conn.execute(
        "INSERT INTO apps(id, name, created_at, updated_at) VALUES ('a1', '旧应用', 1, 1)"
    )
    conn.commit()
    conn.close()
    store = SqliteStore(path)
    cols = {row["name"] for row in store.query("PRAGMA table_info(apps)")}
    assert "last_used_at" in cols
    row = store.query_one("SELECT * FROM apps WHERE id = 'a1'")
    assert row["last_used_at"] == 0
    store.close()


def test_existing_db_gets_dingtalk_source_columns(tmp_path):
    import sqlite3

    path = tmp_path / "old-sources.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE sources ("
        "id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', "
        "protocol TEXT NOT NULL DEFAULT 'appbox', is_public INTEGER NOT NULL DEFAULT 0, "
        "read_token_ref TEXT NOT NULL DEFAULT '', write_token_ref TEXT NOT NULL DEFAULT '', "
        "has_write INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1, "
        "last_ok_at REAL, last_error TEXT NOT NULL DEFAULT '', "
        "created_at REAL NOT NULL, updated_at REAL NOT NULL)"
    )
    conn.execute(
        "INSERT INTO sources(id, name, url, created_at, updated_at) "
        "VALUES ('old', '旧源', 'http://127.0.0.1:5090', 1, 1)"
    )
    conn.commit()
    conn.close()
    store = SqliteStore(path)
    cols = {row["name"] for row in store.query("PRAGMA table_info(sources)")}
    assert {
        "auth_id",
        "space_id",
        "space_type",
        "space_name",
        "root_folder_id",
        "folder_id",
        "folder_path",
        "scan_depth",
    } <= cols
    row = store.query_one("SELECT * FROM sources WHERE id = 'old'")
    assert row["auth_id"] == ""
    assert row["space_id"] == ""
    assert row["space_type"] == ""
    assert row["scan_depth"] == 3
    store.close()
