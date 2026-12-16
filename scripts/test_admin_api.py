# scripts/test_admin_api.py
"""管理端 API 端到端测试。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

BASE_URL = "http://127.0.0.1:8000"


def test_assets_list():
    """测试资产列表 API。"""
    r = httpx.get(f"{BASE_URL}/api/admin/assets", params={"page": 1, "page_size": 5})
    r.raise_for_status()
    data = r.json()
    print(f"✓ 资产列表: total={data['total']}, page={data['page']}, items={len(data['items'])}")
    if data["items"]:
        print(f"  第一个资产: {data['items'][0]['asset_id'][:8]}... tags={data['items'][0]['tags']}")
    return data


def test_suggestions_list():
    """测试标注建议列表 API。"""
    r = httpx.get(f"{BASE_URL}/api/admin/suggestions", params={"status": "proposed", "limit": 5})
    r.raise_for_status()
    data = r.json()
    print(f"✓ 标注建议列表: {len(data)} 条 proposed 建议")
    if data:
        print(f"  第一条: {data[0]['suggestion_id'][:8]}... kind={data[0]['kind']} value={data[0]['value'][:30]}")
    return data


def test_reconcile():
    """测试对账报告 API。"""
    r = httpx.get(f"{BASE_URL}/api/admin/reconcile")
    r.raise_for_status()
    data = r.json()
    print(f"✓ 对账报告:")
    print(f"  DB 资产: {data['summary']['total_db_assets']}")
    print(f"  FS 文件: {data['summary']['total_fs_files']}")
    print(f"  DB-FS 缺失: {data['summary']['db_missing_file_count']}")
    print(f"  FS-DB 孤儿: {data['summary']['fs_orphan_count']}")
    print(f"  孤岛资产: {data['summary']['islands_count']}")
    return data


def main():
    print("管理端 API 端到端测试")
    print("=" * 60)

    try:
        test_assets_list()
        print()
        test_suggestions_list()
        print()
        test_reconcile()
        print()
        print("=" * 60)
        print("✓ 所有测试通过")
    except httpx.HTTPStatusError as e:
        print(f"✗ HTTP 错误: {e.response.status_code} {e.response.text}")
        sys.exit(1)
    except Exception as e:
        print(f"✗ 错误: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()