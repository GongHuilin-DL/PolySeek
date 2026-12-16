import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.infra.models import Asset, AuditLog, Base
from app.modules.admin.service import delete_asset


class FakeTbl:
    def __init__(self):
        self.deleted = []

    def delete(self, where):
        self.deleted.append(where)


def _sf():
    engine = create_engine("sqlite://", poolclass=StaticPool, future=True)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


def _asset(sf, tmp_path, name="a.jpg"):
    f = tmp_path / name
    f.write_bytes(b"x")
    with sf() as s:
        s.add(Asset(asset_id="A", node_id="n1", media_type="image", file_path=f.as_posix()))
        s.commit()
    return f


def test_soft_delete_hides_keeps_everything(tmp_path):
    sf, tbl, f = _sf(), FakeTbl(), None
    f = _asset(sf, tmp_path)
    with sf() as s:
        s.get(Asset, "A").is_searchable = True
        s.commit()
    delete_asset(sf, tbl, "A", "soft")
    with sf() as s:
        assert s.get(Asset, "A").is_searchable in (0, False)
        assert s.execute(select(AuditLog)).scalars().first().action == "delete_soft"
    assert tbl.deleted == [] and f.is_file()


def test_index_only_removes_vectors_keeps_file_and_row(tmp_path):
    sf, tbl = _sf(), FakeTbl()
    f = _asset(sf, tmp_path)
    delete_asset(sf, tbl, "A", "index_only")
    assert tbl.deleted == ["asset_id = 'A'"]
    with sf() as s:
        assert s.get(Asset, "A") is not None
    assert f.is_file()


def test_index_file_removes_all_and_audits(tmp_path):
    sf, tbl = _sf(), FakeTbl()
    f = _asset(sf, tmp_path)
    delete_asset(sf, tbl, "A", "index_file")
    assert tbl.deleted == ["asset_id = 'A'"]
    assert not f.is_file()
    with sf() as s:
        assert s.get(Asset, "A") is None
        audit = s.execute(select(AuditLog)).scalars().first()
        assert audit.action == "delete_index_file"
        assert json.loads(audit.before_snapshot)["file_path"] == f.as_posix()


def test_unknown_policy_rejected(tmp_path):
    sf = _sf()
    _asset(sf, tmp_path)
    with pytest.raises(ValueError):
        delete_asset(sf, FakeTbl(), "A", "bogus")