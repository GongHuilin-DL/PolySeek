import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.vlm import MockVlmClient
from app.infra.models import AnnotationSuggestion, Asset, AssetTag, Base, Tag
from app.infra.triggers import install_sqlite
from app.modules.annotation.service import AnnotationService


def _sf():
    engine = create_engine("sqlite://", poolclass=StaticPool, future=True)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        install_sqlite(conn)
    sf = sessionmaker(bind=engine, expire_on_commit=False, future=True)
    with sf() as s:
        s.add(Asset(asset_id="A", node_id="n1", media_type="image", file_path="/a.jpg"))
        s.commit()
    return sf


def test_approve_tag_flips_searchable_and_propagates():
    sf = _sf()
    prop_calls = []
    ann = AnnotationService(sf, propagator=lambda aid: prop_calls.append(aid))
    sid = ann.suggest("A", "tag", "海边")
    with sf() as s:
        assert s.get(AnnotationSuggestion, sid).status == "proposed"
        assert s.get(Asset, "A").is_searchable in (0, False)   # 还是孤岛
    ann.approve(sid)
    with sf() as s:
        assert s.get(AnnotationSuggestion, sid).status == "approved"
        assert s.get(Asset, "A").is_searchable in (1, True)    # 触发器翻转
        tags = s.execute(select(Tag.name).join(AssetTag, AssetTag.tag_id == Tag.tag_id)
                         .where(AssetTag.asset_id == "A")).scalars().all()
    assert "海边" in tags and prop_calls == ["A"]


def test_reject_and_review_guards():
    sf = _sf()
    ann = AnnotationService(sf)
    sid = ann.suggest("A", "tag", "x")
    ann.reject(sid)
    with sf() as s:
        assert s.get(AnnotationSuggestion, sid).status == "rejected"
    with pytest.raises(ValueError):
        ann.approve(sid)                    # rejected 不能批准
    sid2 = ann.suggest("A", "tag", "y")
    ann.approve(sid2)
    with pytest.raises(ValueError):
        ann.approve(sid2)                   # 重复审核拒绝


def test_suggest_from_vlm():
    sf = _sf()
    ann = AnnotationService(sf)
    ids = ann.suggest_from_vlm("A", MockVlmClient().caption(b""))
    assert len(ids) == 3                    # 1 description + 2 tags
    with sf() as s:
        kinds = s.execute(select(AnnotationSuggestion.kind)
                          .where(AnnotationSuggestion.asset_id == "A")).scalars().all()
    assert kinds.count("tag") == 2 and "description" in kinds