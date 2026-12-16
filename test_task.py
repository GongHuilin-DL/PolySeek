# test_task.py
from app.workers.celery_app import celery_app
from app.workers.tasks import vlm_annotate

print("celery_app:", celery_app)
print("vlm_annotate type:", type(vlm_annotate))
print("has delay:", hasattr(vlm_annotate, 'delay'))
print("has apply_async:", hasattr(vlm_annotate, 'apply_async'))

# 尝试直接调用（不通过 .delay）
try:
    result = vlm_annotate.apply_async(args=["test_asset_id"])
    print("apply_async 成功:", result.id)
except Exception as e:
    print("apply_async 失败:", e)