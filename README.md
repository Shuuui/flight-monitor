# ✈️ flight-monitor — 中国多平台机票价格监控

<div align="center">

**自动监控飞猪 / 去哪儿 / 同程，多日期比价，降价推送到微信。**

[![GitHub Actions](https://github.com/Shuuui/flight-monitor/actions/workflows/monitor.yml/badge.svg)](https://github.com/Shuuui/flight-monitor/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

</div>

---

## 平台支持现状

| 平台 | 实现方式 | 状态 |
|------|----------|------|
| 飞猪 | httpx 逆向 MTOP 接口 | ✅ 可用 |
| 去哪儿 | Playwright 抓 token + httpx 复用 | ✅ 可用 |
| 同程 | Playwright 拦截 XHR | ✅ 可用 |
| 携程 | Playwright 拦截 XHR | ⚠️ 代码保留，实测未抓成功 |
| 途牛 | httpx 逆向 | ❌ 已下线，查价接口要求登录 |

以上为 2026-12 实测结果。**只有前三个平台验证过能拿到价格**，`platforms` 里填 `fliggy,qunar,tongcheng` 就行。`ctrip` 和 `tuniu` 的代码留在仓库里供参考：携程页面能打开但接口返回「服务器发生异常」，没继续排查；途牛是查价接口整体要求登录，没有账号就没法用。

## 功能

- **多平台比价**：同一航线同一天，抓全部航班（不只最低价），跨平台同航班合并取最低价
- **飞猪优先**：同一航班在多个平台价格相同时，算飞猪的
- **条件筛选**：可设价格上限、总行程时长上限、经停次数上限，只推达标的航班
- **多日期对比**：一次配置多个出发日期，自动挑出最便宜那天
- **定时推送**：可以配置每天固定时间点（如 09:00 / 21:00）抓一轮并推送，也可以按间隔跑
- **历史入库**：SQLite 存储每轮价格，报告里画 7 天走势
- **降价提醒**：Server酱推送到微信，每条航线列出所有达标航班（价格/航班号/起降时间/时长/经停/平台），带去抖
- **GitHub Actions 定时跑**：每天 4 次（北京时间 03:00 / 09:00 / 15:00 / 21:00），不用自己开服务器
- **自动生成报告**：每轮抓完生成 HTML 报告并提交到 `docs/data/`

## 快速开始

### 方式一：GitHub Actions

1. **Fork 或直接使用本仓库**（直接在别人的仓库上跑，数据提交不上去，建议 Fork 一份到自己的账号）

2. **配置行程**：不需要改代码。在 Actions 页面手动触发时填参数即可；也可以用默认值——默认是泸州 → 北京，2026-09-30 / 10-01 / 10-02

3. **开启 GitHub Pages**（可选，为了看报告）：Settings → Pages → Source 选 `Deploy from branch` → Branch `main`，目录 `/docs`

4. **配置微信提醒**（可选）：
   - 到 [sct.ftqq.com](https://sct.ftqq.com/) 扫码登录，拿到 `SendKey`
   - Settings → Secrets and variables → Actions → New repository secret
   - Name 填 `SERVERCHAN_SEND_KEY`，Value 填你的 SendKey
   - **名字必须一模一样**，对不上会导致提醒静默失效（不是报错，是无声无息不推）

5. **手动触发**：Actions → `Flight Price Monitor` → `Run workflow` → 填参数 → Run

触发的参数包括 `from_code` / `from_name` / `to_code` / `to_name` / `depart_dates` / `return_dates` / `platforms` / `threshold`（价格上限）/ `max_duration_minutes`（时长上限）/ `max_stops`（经停上限），都会传给 `scripts/build_config.py` 生成当次的 `config.yaml`。

Actions 里跑的是 `main.py --once`（跑一轮就退出），所以 `schedule.times` 对 Actions 不生效——**Actions 的触发时间由 `.github/workflows/monitor.yml` 里的 cron 决定**，想改时间点就改 cron（现在是每天 4 次：北京时间 03:00 / 09:00 / 15:00 / 21:00）。`schedule.times` 只在本地常驻运行时才有意义。

### 方式二：本地运行

```bash
git clone https://github.com/Shuuui/flight-monitor.git
cd flight-monitor

# Python 3.12+
# 下文统一用 python3；如果你的环境里命令就叫 python，换成 python 即可
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python3 -m playwright install chromium               # 去哪儿/同程/携程需要

# 配置
cp config.example.yaml config.yaml                   # Windows: Copy-Item config.example.yaml config.yaml

# 跑一轮：抓取 → 汇总推送 → 生成报告，然后退出
python3 main.py

# 配 crontab 定时（推荐；服务器上就是这么跑的）
0 9,21 * * * cd /opt/flight-monitor && python3 main.py >> logs/cron.log 2>&1

# 可选：常驻模式，用内置 APScheduler 按 config.yaml 的 schedule 段定时
python3 main.py --daemon
```

`main.py` 默认就是**单次执行**，跑完一轮立即退出——定时交给 crontab / 1Panel 计划任务 /
Windows 任务计划程序。`--daemon` 才是不退出的常驻模式，`schedule.times` 只在 `--daemon`
下生效。`config.yaml` 在 `.gitignore` 里，不会被提交。


首次跑建议把 `crawler.headless` 设成 `false`，能看见浏览器在做什么，出问题好排查。

### 方式三：Docker / 服务器

`main.py` 默认单次执行，所以容器跑完一轮就退出，**定时靠外部触发**。仓库带了
`Dockerfile`、`docker-compose.yml`、`.dockerignore`，编排里 `restart: "no"` 就是这个意思。

```bash
cp config.example.yaml config.yaml     # 改 headless: true
docker compose run --rm flight-monitor        # 手动跑一轮，看日志
```

> ⚠️ **改完代码要重建镜像**。`docker compose run` 只运行现成镜像，不会自动构建；
> `git pull` 之后不 rebuild，容器里跑的还是旧代码（典型表现：报
> `can't open file '/app/scripts/xxx.py'`，其实文件是有的）。
> 用 `./update.sh` 一步搞定：拉代码 + 重建 + 跑一轮验证。

之后配 crontab 或 1Panel「计划任务」定时调用同一行即可：

```bash
0 9,21 * * * cd /opt/flight-monitor && docker compose run --rm flight-monitor
```

容器里 `crawler.headless` 必须设成 `true`（没有显示器），`data/`、`logs/`、
`user_data/` 三个目录要挂出来，否则容器重建后历史价格和去哪儿 token 都会丢。
compose 里已经把 `shm_size` 设成 1GB，Chromium 用默认 64MB 会崩。

<details>
<summary>想改用常驻模式（容器自己按 schedule.times 定时，不用 crontab）</summary>

在 `docker-compose.yml` 的 service 里加两行，再 `docker compose up -d`：

```yaml
    command: ["python", "main.py", "--daemon"]
    restart: unless-stopped
```

此时 `schedule.times` 才生效，容器会一直挂着、到点自己跑一轮。代价是常驻占内存，
而且一旦进程挂了要靠 `restart` 拉起，日志也更容易堆积。
</details>


**1Panel 部署**（编排 / 创建容器 / 计划任务三种方式）见
[`docs/deploy-1panel.md`](docs/deploy-1panel.md)。

> 用 1Panel「编排」时必须在代码目录建 `.env` 写 `FLIGHT_MONITOR_DIR=/opt/flight-monitor`，
> 否则 1Panel 会在自己的编排目录里找 Dockerfile，报
> `failed to read dockerfile: open Dockerfile: no such file or directory`。
> 拉 `python:3.12-slim` 报 `context deadline exceeded` 是 Docker Hub 连不上，
> 配镜像加速或在 `.env` 里换 `BASE_IMAGE`，详见部署文档。

## 命令行参数

```
python3 main.py [-h] [-c CONFIG] [--once] [--daemon] [--login PLATFORM]
```

| 参数 | 说明 |
|------|------|
| `-c, --config` | 配置文件路径，默认 `config.yaml` |
| （无参数） | **默认行为**：跑一轮抓取并汇总推送，然后退出。定时交给 crontab / 计划任务 |
| `--once` | 同默认行为，保留兼容；显式写出来意图更清楚 |
| `--daemon` | 常驻模式，用内置 APScheduler 按 `schedule` 段定时，不退出 |
| `--login` | 弹出可见浏览器手动登录并保存会话，可选 `ctrip` / `fliggy` / `qunar` / `tongcheng` |

## 配置说明

```yaml
routes:
  - from: SZX          # 出发地三字码
    from_name: 深圳
    to: KMG            # 目的地三字码
    to_name: 昆明
    dates:
      - "2026-09-25"
    # 这两个是可选的单航线覆盖，不写就用下面全局 alert 里的值
    alert_threshold: 500
    max_duration_minutes: 200

  - from: KMG          # 回程单独写一条
    from_name: 昆明
    to: SZX
    to_name: 深圳
    dates:
      - "2026-10-07"
    alert_threshold: 1000

platforms: [fliggy, qunar, tongcheng]

# 推送条件：三条都满足才推（0 / -1 表示不限）
alert:
  max_price: 600            # 价格上限（元）
  max_duration_minutes: 240 # 总行程时长上限（分钟），含中转等待
  max_stops: -1             # 经停次数上限：0=只要直飞，-1=不限

schedule:
  # 只在 `--daemon` 常驻模式 / 容器常驻模式下生效；
  # 默认单次执行模式（crontab 触发）下这两段都不起作用。
  times: ["09:00", "21:00"] # 每天在这些时间点各抓一轮并推送
  interval_minutes: 90      # 不配 times 时才用：按间隔跑
  jitter_minutes: 30        # 间隔模式的随机扰动（分钟）
  run_on_start: false       # 启动时是否立刻先跑一轮

notifier:
  push_drop_min: 30    # 比上次推送价降 ≥ 30 元才再推
  push_rise_min: 50    # 涨 ≥ 50 元才再推
  serverchan:
    enabled: true
    send_key: "SCTxxxxxxxxxx"
```

`schedule.times` 和 `schedule.interval_minutes` 两种模式互斥：配了 `times` 就按时间点跑（每个时间点抓一轮、推一次），忽略间隔；没配就按间隔跑。

同一航班在不同平台都会报，推送前会按「航班号 + 起飞时间」合并，取最低价的那个平台的报价；价格一样时取飞猪。

其他可调项见 `config.example.yaml`，包括 `crawler.delay_min` / `delay_max`（请求间隔）、`output.db_path` / `log_path`。

## 抓不到价格？先跑自检

服务器上跑出「全是 0 条记录」时，先分清是**代码问题**还是**出口 IP 被风控**：

```bash
python3 scripts/check_env.py           # 用 config.yaml
python3 scripts/check_env.py -c other.yaml
```

它会报告当前出口公网 IP，并对每个平台发一次极轻量的探测（不会加深冷却），输出
`正常 / 风控 / 接口变更 / 网络不通`，并给出对应处理建议。

**最常见的场景：云服务器机房 IP 被风控。** 飞猪返回 `RGV587_ERROR`、去哪儿返回
`1999`、同程干脆不下发列表 XHR —— 三个平台同时抓不到，基本就是这个原因，换 UA、
换指纹、改代码都没用。几条路，从省事到费事：

1. **等**：临时冷却一般十几分钟到几小时自行恢复。
2. **降频**：`schedule.times` 拉开到一天 2 次，别用 `interval_minutes: 90` 那种跑法。
3. **挂代理**（最稳）：`config.yaml` 里填 `crawler.proxy`，住宅代理基本能绕过：

   ```yaml
   crawler:
     proxy: "http://user:pass@1.2.3.4:8080"
     # 或 socks5://1.2.3.4:1080（需 pip install "httpx[socks]"）
   ```

   填完再跑一次 `python3 scripts/check_env.py`，看「出口公网 IP」是不是已经变了。
4. **换 IP**：云厂商的弹性公网 IP 换一个通常立刻解封，但可能过阵子再被封。

命中风控后代码会标记本轮 `blocked`，**直接跳过剩余日期**，不会反复重试把封禁时间拉长。

### 常用城市三字码

| 城市 | 代码 | 城市 | 代码 | 城市 | 代码 |
|------|------|------|------|------|------|
| 北京 | BJS | 上海 | SHA | 广州 | CAN |
| 深圳 | SZX | 成都 | CTU | 重庆 | CKG |
| 杭州 | HGH | 西安 | XIY | 昆明 | KMG |
| 泸州 | LZO | 厦门 | XMN | 武汉 | WUH |
| 南京 | NKG | 贵阳 | KWE | 三亚 | SYX |
| 福州 | FOC | 长春 | CGQ | 哈尔滨 | HRB |
| 沈阳 | SHE | 青岛 | TAO | 大连 | DLC |

## 项目结构

```
flight-monitor/
├── main.py                    # 入口：读配置、建任务、定时调度
├── config.example.yaml        # 配置模板
├── requirements.txt
├── Dockerfile                 # 容器镜像（含 Playwright Chromium）
├── docker-compose.yml         # 容器部署（单次执行）
├── update.sh                  # 服务器更新：拉代码 + 重建镜像 + 验证
├── crawlers/
│   ├── base.py                # 爬虫基类（Playwright 启动、XHR 收集、重试）
│   ├── fliggy.py              # 飞猪（httpx 逆向，MTOP listingsearch v2.2）
│   ├── qunar.py               # 去哪儿（浏览器抓 token，httpx 复用）
│   ├── tongcheng.py           # 同程（Playwright）
│   ├── ctrip.py               # 携程（Playwright，实测失败）
│   └── tuniu.py               # 途牛（已下线，代码留作参考）
├── core/
│   ├── models.py              # FlightPrice / Route 数据模型
│   ├── storage.py             # SQLite 存储与告警状态
│   ├── alerter.py             # 比价与低价判断
│   ├── notifier.py            # Server酱推送
│   ├── scheduler.py           # APScheduler 定时
│   └── logger.py              # 日志（控制台 + 滚动文件）
├── scripts/
│   ├── build_config.py        # Actions 参数 → config.yaml
│   ├── check_env.py           # 环境自检：出口 IP / 风控 / 接口变更
│   ├── export_results.py      # SQLite → latest.json
│   └── render_report.py       # latest.json → report.html
├── .github/workflows/
│   └── monitor.yml            # GitHub Actions 工作流
└── docs/                      # GitHub Pages 根目录
    ├── index.html             # 项目介绍页
    ├── live.html              # 跳到 data/report.html
    └── deploy-1panel.md       # 1Panel 部署说明
```

运行时生成、不进仓库的目录：`data/`（SQLite）、`logs/`、`debug/`（解析失败时的截图和响应）、`user_data/`（各平台浏览器会话）。

## 注意事项

- 本项目仅用于**个人学习和出行参考**，别拿去做高频请求
- 价格是含税最低价，和实付可能有小幅差异，以购票页面为准
- **飞猪**走 MTOP `mtop.trip.flight.listingsearch` v2.2（POST，匿名可查，不需要登录）。
  旧版 `mtop.trip.flight.flightSearch` v1.0 已被阿里业务下线，返回 `NOT_SUPPORT`，
  换客户端指纹没用。同理，接口再改版的话需要重新逆向。
- 飞猪请求过密会触发风控（`RGV587_ERROR` / `x5secdata`），触发后是**整 IP 冷却**，
  换 UA、换指纹都没用，得等十几分钟。代码里限制 3 次/60 秒，命中后直接跳过本轮。
  一个航线配多个日期时要注意这个上限。
- 机房 IP（阿里云/腾讯云等）比住宅 IP 更容易被这三个平台同时风控。服务器上长期跑
  建议配 `crawler.proxy` 住宅代理，先用 `python3 scripts/check_env.py` 确认是 IP 问题。
- **去哪儿**的接口需要一个浏览器 token，第一次跑会启动浏览器抓一次存到
  `user_data/qunar/token.json`（代码里保守按 20 小时算过期，过期后自动重新抓）。
- **途牛已不可用**：`/wzt/flight/v1/listFlight` 现在对所有请求（包括真实浏览器会话）
  返回 `{"errorCode":710114,"msg":"请登录"}`，查价接口整体挪到了登录态后面。
  桌面站还有匿名接口，但只有城市列表和特价推荐，没有任意航线搜索。
- 平台改版导致抓不到价格时，把 `crawler.debug` 打开，截图和原始响应会落到 `debug_dir` 里。

## License

MIT © 2026 [Shuuui](https://github.com/Shuuui)
