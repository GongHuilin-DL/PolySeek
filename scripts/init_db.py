# scripts/init_db.py
"""开发/测试环境初始化：建表 + 安装触发器（幂等）。
产物与 alembic upgrade head 一致；正式 schema 演进仍走 Alembic。
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import inspect
from app.infra.db import engine
from app.infra.models import Base
from app.infra.triggers import install_sqlite


def main():
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        # CREATE TRIGGER 无 IF NOT EXISTS：先清掉本项目的触发器再重装，保证幂等
        names = [r[0] for r in conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg_%'")]
        for n in names:
            conn.exec_driver_sql(f'DROP TRIGGER IF EXISTS "{n}"')
        install_sqlite(conn)

    tables = inspect(engine).get_table_names()
    with engine.connect() as conn:
        triggers = [r[0] for r in conn.exec_driver_sql(
            "SELECT name FROM sqlite_master WHERE type='trigger' ORDER BY name")]
    print("tables:", ", ".join(tables))
    print("triggers:", ", ".join(triggers))
    assert {"assets", "tags", "asset_tags", "asset_relations", "faces", "audit_log"} <= set(tables)
    assert len(triggers) == 6
    print("init_db OK")


if __name__ == "__main__":
    main()