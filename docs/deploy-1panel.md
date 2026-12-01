# 在 1Panel 上部署

这个项目**不是 Web 服务**，没有端口、没有页面需要访问——它是一个跑在后台的定时爬虫，
抓到满足条件的票就通过 Server酱 推微信。所以 1Panel 里不需要「建网站」，
只需要一个长期运行的容器（或者用计划任务定时跑一次）。

仓库里已经带了 `Dockerfile`、`docker-compose.yml`、`.dockerignore`，直接用就行。

## 前置准备

1. **代码到服务器**：1Panel 主机 → 终端，或者你自己的 SSH：
   ```bash
   mkdir -p /opt/flight-monitor && cd /opt/flight-monitor
   git clone https://github.com/Shuuui/flight-monitor.git .
   ```
2. **写配置**：`cp config.example.yaml config.yaml`，然后按下面的「容器版配置」改。
   关键三点：`headless` 必须是 `true`（容器里没有显示器）、路径保持默认、
   `send_key` 填你的 Server酱 token。

### 容器版配置（`/opt/flight-monitor/config.yaml`）

```yaml
routes:
  - from: FOC
    from_name: 福州
    to: CGQ
    to_name: 长春
    dates:
      - "2027-02-03"

platforms:
  - fliggy
  - tongcheng
  - qunar

alert:
  max_price: 1800
  max_duration_minutes: 600
  max_stops: -1

schedule:
  times:
    - "09:00"
    - "21:00"
  run_on_start: false

crawler:
  headless: true          # 容器里必须 true
  timeout_seconds: 60
  delay_min: 5
  delay_max: 15
  debug: false
  user_data_dir: user_data

output:
  db_path: data/prices.db
  log_path: logs/monitor.log

notifier:
  push_drop_min: 30
  push_rise_min: 50
  serverchan:
    enabled: true
    send_key: "你的 SendKey"
```

## 方式一：1Panel「编排」启动（推荐，长期常驻）

1Panel → 容器 → 编排 → 创建编排：

- **名称**：`flight-monitor`
- **路径**：`/opt/flight-monitor`
- **内容**：粘贴仓库里的 `docker-compose.yml`（就是下面这份）

```yaml
services:
  flight-monitor:
    build:
      context: .
      args:
        PLAYWRIGHT_DOWNLOAD_HOST: ${PLAYWRIGHT_DOWNLOAD_HOST:-}
    image: flight-monitor:latest
    container_name: flight-monitor
    restart: unless-stopped
    environment:
      TZ: Asia/Shanghai
    volumes:
      - ./config.yaml:/app/config.yaml:ro
      - ./data:/app/data
      - ./logs:/app/logs
      - ./user_data:/app/user_data
    shm_size: "1gb"
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

保存后点「启动」，1Panel 会 `docker compose up -d --build` 帮你建镜像并拉起。

国内构建时 Chromium 大概率拉不下来（`cdn.playwright.dev` 超时）。在同目录建一个 `.env`：

```bash
PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright
```

compose 会把这个值当构建参数传给 `Dockerfile`。`/opt/flight-monitor/.env`
记得别提交（`.gitignore` 里没有它，别 `git add .` 就行了）。

## 方式二：1Panel「容器」手动创建

先在终端把镜像构建出来（只做一次，改代码后重跑）：

```bash
cd /opt/flight-monitor
docker build -t flight-monitor:latest . \
  --build-arg PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright
```

然后 1Panel → 容器 → 创建容器：

| 项目 | 填什么 |
|------|--------|
| 名称 | `flight-monitor` |
| 镜像 | `flight-monitor:latest` |
| 重启策略 | `unless-stopped` |
| 端口 | **不用映射**（没有 Web 端口） |
| 环境变量 | `TZ=Asia/Shanghai` |
| 挂载 1 | 宿主机 `/opt/flight-monitor/config.yaml` → 容器 `/app/config.yaml`（只读） |
| 挂载 2 | 宿主机 `/opt/flight-monitor/data` → 容器 `/app/data` |
| 挂载 3 | 宿主机 `/opt/flight-monitor/logs` → 容器 `/app/logs` |
| 挂载 4 | 宿主机 `/opt/flight-monitor/user_data` → 容器 `/app/user_data` |

## 方式三：1Panel 计划任务 + 一次性容器（更省资源）

不想常驻进程的话，用「计划任务 → Shell 脚本」定时跑 `--once`：

```bash
cd /opt/flight-monitor && docker run --rm \
  -v "$PWD/config.yaml:/app/config.yaml:ro" \
  -v "$PWD/data:/app/data" \
  -v "$PWD/logs:/app/logs" \
  -v "$PWD/user_data:/app/user_data" \
  --shm-size=1g \
  -e TZ=Asia/Shanghai \
  flight-monitor:latest python main.py --once
```

计划任务里建两条（09:00 / 21:00），或者一条 `0 9,21 * * *`。
这种方式下 `config.yaml` 里的 `schedule` 段可以删掉——调度交给 1Panel。

注意 `docker run --rm` 每次都是新容器，所以 `user_data/` 必须挂出来，
否则每次都要重新跑一遍浏览器握手去抓去哪儿 token，很慢还容易被风控。

## 验证部署

```bash
# 看容器是否在跑
docker ps | grep flight-monitor

# 看日志（应该有「已启用推送」「启动每日定时调度，时间点：09:00、21:00」）
docker logs -f flight-monitor

# 手动触发一轮，确认能抓到价、能收到推送
docker exec -it flight-monitor python main.py --once
```

日志文件同时落在宿主机 `/opt/flight-monitor/logs/monitor.log`，
也可以在 1Panel → 容器 → 日志 里直接看。

## 踩坑提醒

- **`headless` 一定要 `true`**。容器里没有 X server，设 `false` 会直接崩。
- **`shm_size` 别省**。Chromium 默认 64MB 共享内存会随机崩，给到 1GB。
  用「创建容器」方式时容易漏掉这一项，日志里表现为浏览器启动后立刻退出。
- **时区**。`TZ=Asia/Shanghai`，否则 `schedule.times` 的 09:00 会按 UTC 算。
- **国内拉镜像慢**。1Panel → 容器 → 配置 → 镜像加速，填个国内代理；
  1Panel 面板本身也提供「镜像加速」开关。
- **构建会卡两次下载**，都是国内网络问题，实测都遇到过：
  1. `pip install` 慢 → 给 pip 加国内源（1Panel 终端里 `pip config set global.index-url
     https://pypi.tuna.tsinghua.edu.cn/simple`，或者 Dockerfile 里加 `-i` 参数）。
  2. `playwright install` 报 `ENOTFOUND cdn.playwright.dev` → 用上面的
     `PLAYWRIGHT_DOWNLOAD_HOST` 换成 npmmirror。
- **`libatomic.so.1` 找不到**。`python:3.12-slim` 没有这个库，Playwright 自带的
  node 驱动会直接起不来，报
  `node: error while loading shared libraries: libatomic.so.1`。
  Dockerfile 里已经装了 `libatomic1`，自己改镜像时别漏。
- **飞猪风控**。容器 IP 和家里 IP 是同一个出口，触发 RGV587 后整机冷却十几分钟。
  `schedule.times` 别配太密，两次之间至少隔几小时。
- **数据持久化**。`data/`（SQLite）、`logs/`、`user_data/`（去哪儿 token 会话）
  必须挂出来，否则容器重建后历史价格和 token 全丢，去哪儿要重新跑一遍浏览器握手。
- **不要把 `config.yaml` 提交到 git**。它已经在 `.gitignore` 里，token 别泄露。
