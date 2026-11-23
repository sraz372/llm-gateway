# 多阶段构建：装依赖 → 只把运行时文件拷进最终镜像
FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY gateway ./gateway
COPY providers.example.json ./

# 记账库放在卷里，容器删了数据还在
VOLUME ["/app/data"]
ENV GATEWAY_DB=/app/data/usage.db

EXPOSE 8100

# 无外部依赖，直接用 python 起，省掉 shell
CMD ["python", "-m", "uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8100"]
