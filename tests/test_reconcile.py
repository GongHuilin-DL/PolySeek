from app.modules.admin.reconcile import reconcile


def _a(aid, path, searchable=True):
    return {"asset_id": aid, "file_path": path, "is_searchable": searchable, "media_type": "image"}


def test_three_way_diff():
    db = [_a("A", "/m/a.jpg"), _a("B", "/m/b.jpg"), _a("C", "/m/c.jpg", searchable=False)]
    fs = {"/m/a.jpg", "/m/c.jpg", "/m/orphan.jpg"}
    r = reconcile(db, fs)
    assert [x["asset_id"] for x in r["db_missing_file"]] == ["B"]   # DB 有、盘无
    assert r["fs_orphan"] == ["/m/orphan.jpg"]                      # 盘有、DB 无
    assert [x["asset_id"] for x in r["islands"]] == ["C"]           # 孤岛


def test_empty_inputs():
    r = reconcile([], set())
    # reconcile 现返回 9 个键（含 *_count / *_truncated / *_by_dir / *_by_ext 聚合），
    # 这里做子集断言，避免把陈旧的完整字典断言当成实现缺陷。
    assert r["db_missing_file"] == []
    assert r["fs_orphan"] == []
    assert r["islands"] == []
    assert r["fs_orphan_count"] == 0
    assert r["islands_count"] == 0
    assert r["fs_orphan_truncated"] is False
    assert r["islands_truncated"] is False
    for key in ("db_missing_file", "fs_orphan", "fs_orphan_count", "fs_orphan_truncated",
                "fs_orphan_by_dir", "fs_orphan_by_ext", "islands", "islands_count",
                "islands_truncated"):
        assert key in r
