# tests/test_compiler_filters.py
from app.modules.search.compiler import compile_filters, compile_query
from app.modules.search.dsl import Filters, SearchRequest


def test_tags_all_any_sql():
    f = Filters(tags_all=["人物A"], tags_any=["海边", "夕阳"])
    assert compile_filters(f) == ("array_has_all(tags, ['人物A']) "
                                  "AND array_has_any(tags, ['海边', '夕阳'])")


def test_range_bool_media_sql():
    f = Filters(duration_gte=300, has_mosaic=False, media_type="video")
    assert compile_filters(f) == "duration >= 300.0 AND has_mosaic = false AND media_type = 'video'"


def test_quote_escaping_blocks_injection():
    assert compile_filters(Filters(tags_any=["O'Brien"])) == "array_has_any(tags, ['O''Brien'])"


def test_empty_filters():
    assert compile_filters(Filters()) == "" and compile_filters(None) == ""


def test_both_mode():
    plan = compile_query(SearchRequest(filters=Filters(tags_any=["海边"]), semantic_text="夕阳"))
    assert plan.base_where == "is_searchable = true AND array_has_any(tags, ['海边'])"
    assert {t.channel for t in plan.tasks} == {"semantic", "filter"}
    assert plan.browse is False


def test_channel_mode_does_not_constrain_vectors():
    plan = compile_query(SearchRequest(filters=Filters(tags_any=["海边"], mode="channel"),
                                       semantic_text="夕阳"))
    assert plan.base_where == "is_searchable = true"
    assert {t.channel for t in plan.tasks} == {"semantic", "filter"}


def test_prefilter_mode_has_no_filter_task():
    plan = compile_query(SearchRequest(filters=Filters(tags_any=["海边"], mode="prefilter"),
                                       semantic_text="夕阳"))
    assert {t.channel for t in plan.tasks} == {"semantic"}


def test_browse_mode():
    plan = compile_query(SearchRequest(filters=Filters(tags_any=["海边"])))
    assert plan.browse is True and {t.channel for t in plan.tasks} == {"filter"}