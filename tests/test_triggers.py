# tests/test_triggers.py
"""孤岛约束触发器验收（第 0 步门禁的固化版）。
运行：项目根目录 python -m pytest tests/test_triggers.py -q
"""
import sqlite3

import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.infra.models import Base
from app.infra.triggers import install_sqlite


def _make_db():
    engine = create_engine("sqlite://", poolclass=StaticPool, future=True)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        install_sqlite(conn)
    raw = engine.raw_connection()
    raw.execute("PRAGMA foreign_keys=ON")
    raw.commit()
    return engine, raw


@pytest.fixture()
def db():
    engine, raw = _make_db()
    yield raw
    raw.close()
    engine.dispose()


def _asset(db, aid="A", **over):
    # ORM 的 default 是 Python 侧默认值，裸 SQL 插入需显式补齐 NOT NULL 列
    row = dict(asset_id=aid, node_id="n1", media_type="image", file_path=f"/{aid}.jpg",
               has_mosaic=0, is_searchable=0,
               created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
    row.update(over)
    db.execute(f"INSERT INTO assets ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
               tuple(row.values()))
    db.commit()


def _tag(db, aid, name):
    db.execute("INSERT OR IGNORE INTO tags (tag_id, name) VALUES (?, ?)", (f"t:{name}", name))
    db.execute("INSERT INTO asset_tags (asset_id, tag_id, source) VALUES (?, ?, 'manual')",
               (aid, f"t:{name}"))
    db.commit()


def _flag(db, aid):
    return db.execute("SELECT is_searchable FROM assets WHERE asset_id=?", (aid,)).fetchone()[0]


def test_triggers_installed(db):
    n = db.execute("SELECT count(*) FROM sqlite_master "
                   "WHERE type='trigger' AND name LIKE 'trg_%'").fetchone()[0]
    assert n == 6


def test_bare_asset_is_island(db):
    _asset(db)
    assert _flag(db, "A") == 0


def test_insert_with_description_searchable(db):
    _asset(db, description="夕阳下的海边")
    assert _flag(db, "A") == 1


def test_tag_add_then_remove(db):
    _asset(db)
    _tag(db, "A", "海边")
    assert _flag(db, "A") == 1
    db.execute("DELETE FROM asset_tags WHERE asset_id='A'")
    db.commit()
    assert _flag(db, "A") == 0


def test_two_tags_remove_one_still_searchable(db):
    _asset(db)
    _tag(db, "A", "海边")
    _tag(db, "A", "人物")
    db.execute("DELETE FROM asset_tags WHERE tag_id='t:海边'")
    db.commit()
    assert _flag(db, "A") == 1


def test_relation_sets_both_ends(db):
    _asset(db, "A")
    _asset(db, "B")
    db.execute("INSERT INTO asset_relations (from_id, to_id, relation_type) "
               "VALUES ('A','B','frame_of')")
    db.commit()
    assert _flag(db, "A") == 1 and _flag(db, "B") == 1


def test_relation_remove_falls_back_both(db):
    _asset(db, "A")
    _asset(db, "B")
    db.execute("INSERT INTO asset_relations (from_id, to_id, relation_type) "
               "VALUES ('A','B','frame_of')")
    db.commit()
    db.execute("DELETE FROM asset_relations")
    db.commit()
    assert _flag(db, "A") == 0 and _flag(db, "B") == 0


def test_relation_removed_but_tag_remains(db):
    _asset(db, "A")
    _asset(db, "B")
    _tag(db, "A", "海边")
    db.execute("INSERT INTO asset_relations (from_id, to_id, relation_type) "
               "VALUES ('A','B','frame_of')")
    db.commit()
    db.execute("DELETE FROM asset_relations")
    db.commit()
    assert _flag(db, "A") == 1 and _flag(db, "B") == 0


def test_description_set_and_clear(db):
    _asset(db)
    db.execute("UPDATE assets SET description='d' WHERE asset_id='A'")
    db.commit()
    assert _flag(db, "A") == 1
    db.execute("UPDATE assets SET description='' WHERE asset_id='A'")
    db.commit()
    assert _flag(db, "A") == 0


def test_title_update_with_tag_keeps_searchable(db):
    _asset(db)
    _tag(db, "A", "海边")
    db.execute("UPDATE assets SET title='x' WHERE asset_id='A'")
    db.execute("UPDATE assets SET title=NULL WHERE asset_id='A'")
    db.commit()
    assert _flag(db, "A") == 1


def test_check_rejects_bad_media_type(db):
    with pytest.raises(sqlite3.IntegrityError):
        _asset(db, "C", media_type="audio")
    db.rollback()


def test_check_rejects_bad_tag_source(db):
    _asset(db)
    db.execute("INSERT INTO tags (tag_id, name) VALUES ('t1','海边')")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO asset_tags (asset_id, tag_id, source) VALUES ('A','t1','bot')")
    db.rollback()


def test_recursive_triggers_on_no_loop(db):
    db.execute("PRAGMA recursive_triggers=ON")
    _asset(db)
    db.execute("UPDATE assets SET description='d' WHERE asset_id='A'")
    db.commit()
    assert _flag(db, "A") == 1


def test_audit_log_roundtrip_and_check(db):
    db.execute("INSERT INTO audit_log (operator, action, target_ids, source, created_at) "
               "VALUES ('cli','ingest','[\"A\"]','cli','2026-01-01T00:00:00Z')")
    db.commit()
    assert db.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO audit_log (action, source, created_at) "
                   "VALUES ('x','bot','2026-01-01T00:00:00Z')")
    db.rollback()