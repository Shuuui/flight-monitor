# 在 1Panel 上部署

这个项目**不是 Web 服务**，没有端口、没有页面需要访问——它是一个跑一轮就退出的爬虫，
抓到满足条件的票就通过 Server酱 推微信。

`main.py` 默认是**单次执行**：抓一轮 → 汇总推送 → 退出。所以标准做法是
**「构建镜像一次 + 用 1Panel 计划任务定时跑」**，不需要常驻容器。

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

# 单次执行模式下这段不起作用，调度交给 1Panel 计划任务；
# 只有改用 `--daemon` 常驻时才需要它。
# schedule:
#   times: ["09:00", "21:00"]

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

## 整体流程（三步）

1. **建镜像**（改代码后才需要重建）
2. **手动跑一轮**，确认能抓到价、能收到微信
3. **建计划任务**，让它每天定时跑

下面分别说两种建镜像的方式，计划任务在最后。

> ⚠️ **最容易踩的坑：改了代码却没重建镜像。**
> `docker compose run` 和 `docker run` **只运行现成镜像，不会自动重新构建**。
> `git pull` 拉到新代码后，容器里跑的仍然是构建时的旧快照，表现就是
> 「明明有这个文件/功能，容器里却说找不到」。所以每次更新代码后都要重建一次：
>
> ```bash
> cd /opt/flight-monitor && ./update.sh     # 拉代码 + 重建 + 跑一轮验证
> ```
>
> 验证镜像版本是否最新：`check_env.py` 会打印「镜像版本」，与 `git rev-parse --short HEAD` 对比。

## 方式一：1Panel「编排」建镜像（推荐）

### 先建 `.env`（这一步不做，一定会报 `open Dockerfile: no such file or directory`）

1Panel 的「编排」并不是在你 clone 的目录里执行 compose，而是把内容复制到它自己的
编排目录（常见为 `/opt/1panel/docker/compose/<编排名称>/`，不同版本可能略有差异）下运行。
所以 compose 里的 `.` 指的是**那个目录**，不是 `/opt/flight-monitor`，
于是构建时找不到 Dockerfile、挂载也会指到空目录。必须用 `.env` 显式指定代码目录：

```bash
cd /opt/flight-monitor
cat > .env <<'EOF'
FLIGHT_MONITOR_DIR=/opt/flight-monitor
PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright
EOF
```

`.env` 的内容会作为变量参与 compose 解析，`docker-compose.yml` 里所有
`context` / `volumes` 都写成 `${FLIGHT_MONITOR_DIR:-.}/...`，两种用法都能兼容：
本地直接 `docker compose up` 时变量为空就用当前目录，1Panel 里则由 `.env` 提供绝对路径。

### 再创建编排

1Panel → 容器 → 编排 → 创建编排：

- **名称**：`flight-monitor`
- **路径**：`/opt/flight-monitor`
- **内容**：粘贴仓库里的 `docker-compose.yml`（就是下面这份）

```yaml
services:
  flight-monitor:
    build:
      context: ${FLIGHT_MONITOR_DIR:-.}
      args:
        PLAYWRIGHT_DOWNLOAD_HOST: ${PLAYWRIGHT_DOWNLOAD_HOST:-}
        BASE_IMAGE: ${BASE_IMAGE:-python:3.12-slim}
        PIP_INDEX_URL: ${PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}
        GIT_SHA: ${GIT_SHA:-unknown}
    image: flight-monitor:latest
    container_name: flight-monitor
    restart: "no"
    environment:
      TZ: Asia/Shanghai
    volumes:
      - ${FLIGHT_MONITOR_DIR:-.}/config.yaml:/app/config.yaml:ro
      - ${FLIGHT_MONITOR_DIR:-.}/data:/app/data
      - ${FLIGHT_MONITOR_DIR:-.}/logs:/app/logs
      - ${FLIGHT_MONITOR_DIR:-.}/user_data:/app/user_data
    shm_size: "1gb"
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
```

保存后点「启动」，1Panel 会 `docker compose up -d --build` 建镜像。
因为 `restart: "no"`，容器跑完一轮自己就退了——这是正常的，不是失败。
你可以先在这里手动跑一轮验证，之后建计划任务定时调用它。

> `.env` 里没写 `FLIGHT_MONITOR_DIR` 时，`${FLIGHT_MONITOR_DIR:-.}` 退化成 `.`，
> 就又回到了"在 1Panel 目录里找 Dockerfile"的错误——所以这一项**必须写**。

## 方式二：终端里直接 build（最省事）

不用编排，直接在终端建镜像，只做一次，改代码后重跑：

```bash
cd /opt/flight-monitor
docker build -t flight-monitor:latest . \
  --build-arg GIT_SHA="$(git rev-parse --short HEAD)" \
  --build-arg PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright
```

> 如果镜像已经建过、只想更新代码，用 `./update.sh` 更省事（它会带上 `GIT_SHA`）。

构建完手动跑一轮验证：

```bash
cd /opt/flight-monitor
docker run --rm \
  -v "$PWD/config.yaml:/app/config.yaml:ro" \
  -v "$PWD/data:/app/data" \
  -v "$PWD/logs:/app/logs" \
  -v "$PWD/user_data:/app/user_data" \
  --shm-size=1g \
  -e TZ=Asia/Shanghai \
  flight-monitor:latest
```

看到日志里出现「本轮抓取结束」并且进程退出（exit 0）就对了。
`data/`、`logs/`、`user_data/` 必须挂出来，否则每次都是新环境：历史价格丢失，
去哪儿还要重新跑一遍浏览器握手抓 token，慢且容易触发风控。

## 方式三：1Panel 计划任务（定时触发，必须做）

1Panel → 计划任务 → 创建计划任务：

- **类型**：Shell 脚本
- **名称**：`flight-monitor-daily`
- **执行周期**：每天 → `09:00`、`21:00`（或自定义 Cron `0 9,21 * * *`）
- **脚本内容**（二选一，取决于你怎么建的镜像）：

```bash
# A. 用方式二的镜像
cd /opt/flight-monitor && docker run --rm \
  -v "$PWD/config.yaml:/app/config.yaml:ro" \
  -v "$PWD/data:/app/data" \
  -v "$PWD/logs:/app/logs" \
  -v "$PWD/user_data:/app/user_data" \
  --shm-size=1g -e TZ=Asia/Shanghai \
  flight-monitor:latest >> logs/cron.log 2>&1
```

```bash
# B. 用方式一的编排（镜像已经在 compose 里建好了）
cd /opt/flight-monitor && docker compose run --rm flight-monitor >> logs/cron.log 2>&1
```

> 脚本里不要加 `-it`。计划任务没有终端，带 `-t` 会报
> `the input device is not a TTY` 然后失败。

两条时间点可以建两条任务，也可以一条 `0 9,21 * * *`。
这种方式下配置里的 `schedule` 段可以整段删掉——调度交给 1Panel。

## 如果你想改成常驻模式

不用计划任务、让容器自己按 `schedule.times` 定时跑：在编排里把 `restart` 改成
`unless-stopped`，并加一行 `command: ["python", "main.py", "--daemon"]`。

代价：容器常驻占内存；进程挂了要靠 `restart` 拉起；`docker logs` 会越来越大。
单次执行 + 计划任务更省资源，也更容易排查（每次都有干净的一轮日志）。

## 验证部署

```bash
# 配置对不对、能不能抓、能不能推（跑完会自己退出）
cd /opt/flight-monitor && docker compose run --rm flight-monitor

# 环境自检：出口 IP 有没有被风控
cd /opt/flight-monitor && docker compose run --rm flight-monitor python scripts/check_env.py

# 历史数据是否落盘
ls -l /opt/flight-monitor/data/prices.db
```

> `check_env.py` 会打印「镜像版本」。如果显示「未标注」，说明镜像是旧的
> （在加版本戳之前构建的），跑一次 `./update.sh` 重建即可。

日志同时落在宿主机 `/opt/flight-monitor/logs/monitor.log`。

想看付费结果又不想等定时，直接手动执行计划任务里那段脚本即可。

## 服务器上抓不到价格（重要）

云服务器的机房 IP 经常被飞猪/去哪儿/同程一起判定成爬虫，表现是**三个平台全都 0 条记录**，
日志里分别是：飞猪 `RGV587_ERROR`、去哪儿 `1999`、同程不下发列表 XHR。
这跟代码、容器、部署都没关系，是出口 IP 被风控了。

先跑自检确认（在宿主机上，容器外）：

```bash
cd /opt/flight-monitor
docker compose run --rm flight-monitor python scripts/check_env.py
```

输出会给出当前出口公网 IP、每个平台的状态（`正常 / 风控 / 接口变更 / 网络不通`）和建议。
两个平台同时显示「风控」，就基本可以坐实是 IP 问题。

解决办法，从省事到费事：

1. **等**：临时冷却一般十几分钟自行恢复。
2. **降频**：计划任务别配密，一天 2 次足够。
3. **配住宅代理（推荐）**：`/opt/flight-monitor/config.yaml` 里

   ```yaml
   crawler:
     proxy: "http://user:pass@1.2.3.4:8080"   # 或 socks5://...（需装 httpx[socks]）
   ```

   改完重跑 `check_env.py`，确认「出口公网 IP」变成代理的 IP。
   容器用的是宿主机网络出口，代理在容器里同样生效。
4. **换弹性公网 IP**：云厂商控制台换一个，通常立刻解封，但可能再次被封。

## 踩坑提醒

- **`python: can't open file '/app/scripts/xxx.py': No such file or directory`**。
  十有八九是**镜像太旧**，不是文件不存在：老镜像里没有后加的文件。
  `docker compose run` 不会重新构建镜像，`git pull` 之后必须
  `cd /opt/flight-monitor && ./update.sh`（或 `docker compose build`）重建。
  确认镜像里到底有什么：`docker run --rm flight-monitor:latest ls scripts`。
- **`headless` 一定要 `true`**。容器里没有 X server，设 `false` 会直接崩。
- **`shm_size` 别省**。Chromium 默认 64MB 共享内存会随机崩，给到 1GB。
  用「创建容器」方式时容易漏掉这一项，日志里表现为浏览器启动后立刻退出。
- **时区**。`TZ=Asia/Shanghai`，否则日志时间和日期判断会按 UTC 算。
- **容器跑完就退出不是故障**。默认单次执行，`docker ps` 里看不到它是正常的，
  用 `docker ps -a` 或看日志确认这一轮有没有跑完。
- **`context deadline exceeded` 拉不到 `registry-1.docker.io`**。这是 Docker Hub
  直连超时，和代码无关。有两种解法：
  1. **配镜像加速（推荐先做这个）**：1Panel → 容器 → 配置 → 镜像加速，
     填一个可用地址。注意 2024 年后很多公共加速器已关停，填完先用
     `docker pull python:3.12-slim` 单独试一下能不能拉，别直接去构建。
  2. **换基础镜像源**：`.env` 里加一行，Dockerfile 的 `ARG BASE_IMAGE` 会生效：
     ```bash
     BASE_IMAGE=docker.m.daocloud.io/library/python:3.12-slim
     ```
     或 `docker.1ms.run/library/python:3.12-slim` 等可用镜像站。
  这条报错发生在 `#1 load local bake definitions` 之后、`load build definition`
  之前，说明构建还没真正开始——**先解决拉基础镜像，再谈 Dockerfile 的问题**。
- **`failed to read dockerfile: open Dockerfile: no such file or directory`**。
  典型的 1Panel 编排路径问题，不是 Dockerfile 缺失。原因见「方式一」开头：
  编排在 `/opt/1panel/docker/compose/<名称>/` 下执行，`.` 不是你的代码目录。
  在 `/opt/flight-monitor/.env` 写 `FLIGHT_MONITOR_DIR=/opt/flight-monitor` 即可。
  想确认代码目录确实有 Dockerfile：`ls -l /opt/flight-monitor/Dockerfile`。
- **`libatomic.so.1` 找不到**。`python:3.12-slim` 没有这个库，Playwright 自带的
  node 驱动会直接起不来，报
  `node: error while loading shared libraries: libatomic.so.1`。
  Dockerfile 里已经装了 `libatomic1`，自己改镜像时别漏。
- **`the input device is not a TTY`**。计划任务里 `docker run` / `docker compose run`
  不要带 `-it`。
- **飞猪风控**。容器 IP 和家里 IP 是同一个出口，触发 RGV587 后整机冷却十几分钟。
  计划任务别配太密，两次之间至少隔几小时。机房 IP 尤其容易被封，见上一节。
- **数据持久化**。`data/`（SQLite）、`logs/`、`user_data/`（去哪儿 token 会话）
  必须挂出来，否则容器重建后历史价格和 token 全丢，去哪儿要重新跑一遍浏览器握手。
- **不要把 `config.yaml` 提交到 git**。它已经在 `.gitignore` 里，token 别泄露。
