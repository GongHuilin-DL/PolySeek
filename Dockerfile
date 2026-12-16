FROM python:3.10-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# 预下载模型（可选，避免每次启动容器都下载）
# RUN python -c "from app.core.embeddings import SigLIP2Embedder; SigLIP2Embedder()"