# scripts/diagnose_suggestions.py
"""诊断 AnnotationSuggestion 表中的 status 真实分布。"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select, func
from app.infra.db import SessionLocal
from app.infra.models import AnnotationSuggestion

def main():
    with SessionLocal() as s:
        # 统计每种 status 的数量
        counts = s.execute(
            select(AnnotationSuggestion.status, func.count())
            .group_by(AnnotationSuggestion.status)
        ).all()
        
        print("=== 数据库 AnnotationSuggestion status 真实分布 ===")
        if not counts:
            print("  (空表，无任何建议)")
            return
            
        for status, count in counts:
            # 使用 repr() 打印，能暴露隐藏的空格或换行符
            print(f"  [{repr(status)}] : {count} 条")

        # 抽样看一条 approved 的长什么样
        sample = s.execute(
            select(AnnotationSuggestion).where(AnnotationSuggestion.status.like("%approved%")).limit(1)
        ).scalars().first()
        
        if sample:
            print(f"\n=== 抽样一条包含 'approved' 的记录 ===")
            print(f"  ID: {sample.suggestion_id}")
            print(f"  status 字段原始值: {repr(sample.status)}")
            print(f"  status 字段长度: {len(sample.status)}")
        else:
            print("\n⚠️ 数据库中没有任何包含 'approved' 字样的记录！")

if __name__ == "__main__":
    main()