"""Celery 配置和 worker 启动入口。"""
from celery import Celery

# 配置 Celery（broker 用 SQLite 存储任务队列）
celery_app = Celery(
    "media_search",
    broker="sqla+sqlite:///data/celery_broker.db",
    backend="db+sqlite:///data/celery_backend.db",
    include=["app.workers.tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Shanghai",
    enable_utc=True,
    # 并发数：1（GPU 推理不支持多进程并发）
    worker_concurrency=1,
    # 任务结果保留 24 小时
    result_expires=86400,
)