# app/infra/db.py
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from app.core.config import settings

settings.data_dir.mkdir(parents=True, exist_ok=True)
engine = create_engine(f"sqlite:///{settings.sqlite_path}", future=True)

@event.listens_for(engine, "connect")
def _pragmas(dbapi_con, _):
    cur = dbapi_con.cursor()
    for p in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON", "busy_timeout=5000"):
        cur.execute(f"PRAGMA {p}")
    cur.close()

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False, future=True)