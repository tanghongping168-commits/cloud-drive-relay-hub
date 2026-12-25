ARG PYTHON_BASE_IMAGE=python:3.11-slim
FROM ${PYTHON_BASE_IMAGE} AS sqlite-native
WORKDIR /native-build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY scripts/prepare_sqlite_runtime.py ./scripts/
COPY deploy/sqlite-runtime.lock.json ./deploy/
RUN python scripts/prepare_sqlite_runtime.py linux-library --output /opt/pan-sqlite

FROM ${PYTHON_BASE_IMAGE}

WORKDIR /app

# 设置环境变量
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    LD_LIBRARY_PATH=/opt/pan-sqlite/lib
COPY --from=sqlite-native /opt/pan-sqlite/lib/ /opt/pan-sqlite/lib/
COPY --from=sqlite-native /opt/pan-sqlite/runtime-receipt.json /opt/pan-sqlite/runtime-receipt.json
COPY deploy/sqlite-runtime.lock.json /opt/pan-sqlite/sqlite-runtime.lock.json
RUN python -I -c "import json,sqlite3; p=json.load(open('/opt/pan-sqlite/sqlite-runtime.lock.json')); c=sqlite3.connect(':memory:'); assert sqlite3.sqlite_version==p['version'] and c.execute('select sqlite_source_id()').fetchone()[0]==p['source_id'], 'Pinned SQLite was not loaded'; c.close()"

# 安装系统基础工具（时区与健康检查所需 curl）
RUN apt-get update && apt-get install -y --no-install-recommends \
    tzdata \
    curl \
    && rm -rf /var/lib/apt/lists/*

# 安装依赖（配置国内镜像源以加速下载并防止网络中断）
COPY requirements.txt requirements.lock requirements-build.txt requirements-build.lock ./
RUN python -m pip install --no-cache-dir --default-timeout=100 -i https://mirrors.aliyun.com/pypi/simple/ \
    --require-hashes --only-binary=:all: -r requirements-build.lock -r requirements-build.txt \
    && python -m pip install --no-cache-dir --default-timeout=100 -i https://mirrors.aliyun.com/pypi/simple/ \
    --require-hashes --only-binary=:all: -r requirements.lock -r requirements.txt \
    && python -m pip check

# 复制项目代码
COPY . .

# 暴露默认端口
EXPOSE 5004

# 容器健康检查
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:5004/healthz || exit 1

# 启动应用
CMD ["python", "serve.py"]
