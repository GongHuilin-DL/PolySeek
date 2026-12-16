# scripts/test_persons_api.py
"""诊断 /api/admin/persons/merge：直连后端，绕过前端。
422 发生在请求体校验阶段，不会修改数据，可安全运行。
若返回 200 则会真实合并前两个身份（可再合并回来）。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

BASE = "http://127.0.0.1:8000"


def main():
    with httpx.Client(timeout=30) as c:
        r = c.get(f"{BASE}/api/admin/persons")
        print(f"GET /persons -> {r.status_code}")
        if r.status_code != 200:
            print(r.text); return
        persons = r.json()
        print(f"共 {len(persons)} 个身份")
        for p in persons[:5]:
            print(f"  {p['person_id']} ({p['face_count']} 张)")
        if len(persons) < 2:
            print("⚠ 不足 2 个身份，无法测合并")
            return

        p1, p2 = persons[0]["person_id"], persons[1]["person_id"]
        payload = {"target": p1, "sources": [p2]}
        print(f"\n将发送 POST /persons/merge\n  body = {payload}")

        r = c.post(f"{BASE}/api/admin/persons/merge", json=payload)
        print(f"\nPOST /persons/merge -> {r.status_code}")
        print(r.text)


if __name__ == "__main__":
    main()