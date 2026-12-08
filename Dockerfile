FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app \
    ARCHIVE_DATA_ROOT=/data

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

RUN chmod +x scripts/*.sh 2>/dev/null || true

EXPOSE 8000

# 启动时幂等初始化样例（已初始化则跳过），随后提供网页与 API。
# 数据全部落在 /data（Compose 命名卷），快照与旧快照在同一文件系统，
# 因此可以用 hardlink 复用旧快照 inode。
CMD ["sh", "-c", "python scripts/init_samples.py && exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
