# app/infra/triggers.py  —— 已在沙箱全量实测
_PRED = """(
     (title IS NOT NULL AND trim(title) <> '')
  OR (description IS NOT NULL AND trim(description) <> '')
  OR EXISTS (SELECT 1 FROM asset_tags WHERE asset_id = {aid})
  OR EXISTS (SELECT 1 FROM asset_relations WHERE from_id = {aid} OR to_id = {aid})
)"""

SEARCHABLE_TRIGGERS_SQL = f"""
CREATE TRIGGER trg_assets_searchable_ai AFTER INSERT ON assets BEGIN
  UPDATE assets SET is_searchable = (
       (NEW.title IS NOT NULL AND trim(NEW.title) <> '')
    OR (NEW.description IS NOT NULL AND trim(NEW.description) <> '')
  ) WHERE asset_id = NEW.asset_id;
END;
CREATE TRIGGER trg_assets_searchable_au AFTER UPDATE OF title, description ON assets BEGIN
  UPDATE assets SET is_searchable = {_PRED.format(aid='NEW.asset_id')}
  WHERE asset_id = NEW.asset_id;
END;
CREATE TRIGGER trg_asset_tags_ai AFTER INSERT ON asset_tags BEGIN
  UPDATE assets SET is_searchable = 1 WHERE asset_id = NEW.asset_id;
END;
CREATE TRIGGER trg_asset_tags_ad AFTER DELETE ON asset_tags BEGIN
  UPDATE assets SET is_searchable = {_PRED.format(aid='OLD.asset_id')}
  WHERE asset_id = OLD.asset_id;
END;
CREATE TRIGGER trg_relations_ai AFTER INSERT ON asset_relations BEGIN
  UPDATE assets SET is_searchable = 1 WHERE asset_id IN (NEW.from_id, NEW.to_id);
END;
CREATE TRIGGER trg_relations_ad AFTER DELETE ON asset_relations BEGIN
  UPDATE assets SET is_searchable = {_PRED.format(aid='OLD.from_id')} WHERE asset_id = OLD.from_id;
  UPDATE assets SET is_searchable = {_PRED.format(aid='OLD.to_id')}   WHERE asset_id = OLD.to_id;
END;
"""

def install_sqlite(conn) -> None:
    """conn: sqlalchemy Connection。SQLite 专用；PG 版第 6 步另写。"""
    conn.connection.driver_connection.executescript(SEARCHABLE_TRIGGERS_SQL)