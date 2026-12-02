#!/usr/bin/env bash
# 更新代码 + 重建镜像。改完代码一定要跑这个，否则容器里跑的还是旧代码。
#
# 用法：
#   cd /opt/flight-monitor && ./update.sh          # 更新并重建，然后跑一轮验证
#   cd /opt/flight-monitor && ./update.sh --no-run # 只更新重建，不跑
#
# 为什么需要它：`docker compose run` 只用现成镜像，不会自动重新构建。
# git pull 拉到新代码后如果不 rebuild，容器里跑的还是旧快照。
set -euo pipefail

cd "$(dirname "$0")"

RUN_AFTER=1
if [ "${1:-}" = "--no-run" ]; then
    RUN_AFTER=0
fi

echo "==> 拉取最新代码"
git pull --ff-only

SHA="$(git rev-parse --short HEAD)"
echo "==> 当前版本 ${SHA}，开始重建镜像（首次构建要下载 Chromium，约 5-10 分钟）"

docker build -t flight-monitor:latest . \
    --build-arg GIT_SHA="${SHA}" \
    --build-arg PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright

echo "==> 镜像重建完成，版本 ${SHA}"

if [ "${RUN_AFTER}" -eq 1 ]; then
    echo "==> 跑一轮验证"
    docker run --rm \
        -v "$PWD/config.yaml:/app/config.yaml:ro" \
        -v "$PWD/data:/app/data" \
        -v "$PWD/logs:/app/logs" \
        -v "$PWD/user_data:/app/user_data" \
        --shm-size=1g \
        -e TZ=Asia/Shanghai \
        flight-monitor:latest
fi
