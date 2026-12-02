# 机票价格监控 —— 容器镜像
#
# 基于 python:3.12-slim + Playwright 自带 Chromium 依赖。
# 去哪儿/同程/携程都靠浏览器跑风控 JS，所以镜像里必须装 Chromium，
# 装的时候带上 --with-deps 把系统库一起装了（slim 镜像默认没有）。
# 基础镜像可替换：国内直连 registry-1.docker.io 常常 context deadline exceeded，
# 可以换镜像站，例如：
#   docker build --build-arg BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim .
ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}

# 国内网络拉 Chromium 慢或失败时，构建时加：
#   docker build --build-arg PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright -t flight-monitor .
# 留空则用 Playwright 官方源 cdn.playwright.dev
ARG PLAYWRIGHT_DOWNLOAD_HOST=""
ENV PLAYWRIGHT_DOWNLOAD_HOST=${PLAYWRIGHT_DOWNLOAD_HOST}

# 同理，国内 pip 直连 pypi.org 也慢，可换清华源：
#   docker build --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple .
ARG PIP_INDEX_URL="https://pypi.tuna.tsinghua.edu.cn/simple"

ENV TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# 构建时代码版本，运行时会打到日志和 check_env 输出里。
# 用来判断「镜像是不是旧的」——docker compose run 只运行镜像，不会自动重建，
# 忘了 rebuild 就会出现「服务器上跑的还是没有新功能的旧代码」。
ARG GIT_SHA=unknown
ENV FLIGHT_MONITOR_SHA=${GIT_SHA}

WORKDIR /app

# 先单独装依赖，改代码时不用重跑这一层
COPY requirements.txt ./
# libatomic1 是 Playwright 自带 node 驱动的前置依赖，slim 镜像里没有，
# 缺失时 `playwright install --with-deps` 会直接报
# "node: error while loading shared libraries: libatomic.so.1"
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 ca-certificates \
    && pip install --no-cache-dir -i "${PIP_INDEX_URL}" -r requirements.txt \
    && python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY . .

# config.yaml 由挂载提供，这里只放个示例兜底
RUN if [ ! -f config.yaml ]; then cp config.example.yaml config.yaml; fi

# Chromium 在容器里需要更大的 /dev/shm，compose 里用 shm_size 给
CMD ["python", "main.py"]
