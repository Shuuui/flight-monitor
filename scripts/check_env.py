"""环境自检：判断「抓不到价」是代码问题还是出口 IP 被风控。

用法：
    python3 scripts/check_env.py                 # 用 config.yaml
    python3 scripts/check_env.py -c config.yaml

做三件事：
  1. 报告当前出口公网 IP（风控通常按 IP 封，先看清自己被认成哪里）
  2. 逐个平台做一次轻量探测，输出「正常 / 风控 / 接口变更 / 网络不通」
  3. 给出针对性的处理建议

注意：本脚本只发极少量请求（飞猪一次、去哪儿一次），不会把 IP 打进更深的冷却。
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402
import yaml  # noqa: E402

from crawlers import REGISTRY  # noqa: E402
from crawlers.base import MOBILE_UA  # noqa: E402

OK, BLOCKED, CHANGED, NETFAIL, SKIP = "正常", "风控", "接口变更", "网络不通", "跳过"


def egress_ips(proxy):
    """查当前出口公网 IP（多个源交叉验证，因为有的源会被 CDN/中转改写）。"""
    found = []
    for url in ("https://api.ipify.org?format=json",
                "https://myip.ipip.net/"):
        try:
            r = httpx.get(url, timeout=10, proxy=proxy)
            if r.status_code != 200:
                continue
            text = (r.text or "").strip()
            try:
                ip = json.loads(text).get("ip")
            except Exception:
                ip = None
            if not ip:
                # myip.ipip.net 返回 "当前 IP：1.2.3.4  来自于：..."
                m = __import__("re").search(r"(\d{1,3}(?:\.\d{1,3}){3})", text)
                ip = m.group(1) if m else None
                geo = text if m else ""
            else:
                geo = ""
            if ip:
                geo = geo.strip() or ""
                if any(ip == x[0] for x in found):
                    # 同一个 IP 只报一次，但优先保留带归属地的那条
                    if geo and not any(x[1] for x in found if x[0] == ip):
                        found = [x for x in found if x[0] != ip] + [(ip, geo)]
                    continue
                found.append((ip, geo))
        except Exception:
            continue
    return found


def check_fliggy(cfg, logger, proxy):
    """飞猪：直接发一次 listingsearch，看返回是价格、还是 RGV587 / NOT_SUPPORT。"""
    from crawlers.fliggy import FliggyCrawler, SEARCH_API, SEARCH_VER

    c = FliggyCrawler(cfg, logger)
    client = httpx.Client(
        headers={
            "User-Agent": c._ua(),
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://market.m.taobao.com/app/trip/rx-traffic-search/pages/index?biz=flight",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        timeout=20,
        follow_redirects=True,
        proxy=proxy,
    )
    try:
        payload = c._payload("SZX", "KMG", "2026-12-20")
        last = ""
        for _ in range(2):  # 第一次通常是 FAIL_SYS_TOKEN_EMPTY，属正常引导
            r = c._mtop_post(client, SEARCH_API, SEARCH_VER, payload)
            last = r.text or ""
            if "TOKEN_EMPTY" in last or "令牌为空" in last:
                continue
            break
    except Exception as e:
        return NETFAIL, f"请求异常: {e}"
    finally:
        try:
            client.close()
        except Exception:
            pass

    low = last.lower()
    if "rgv587" in low or "x5sec" in low or "哎哟喂" in last:
        return BLOCKED, "RGV587：阿里把当前 IP 判定为机器流量"
    if "not_support" in low:
        return CHANGED, "NOT_SUPPORT：接口被业务下线（代码里的 API 版本需要更新）"
    if "fail_sys_api_not_found" in low:
        return CHANGED, "API_NOT_FOUND：接口名或版本变了"
    try:
        obj = json.loads(last)
    except Exception:
        return NETFAIL, f"返回不是 JSON：{last[:120]}"
    data = obj.get("data") or {}
    if data.get("success") and (data.get("lowestPrice") or data.get("items")):
        return OK, f"拿到价格，最低 ¥{data.get('lowestPrice')}"
    ret = obj.get("ret")
    return NETFAIL, f"未拿到价格，ret={ret}"


def check_qunar(cfg, logger, proxy):
    """去哪儿：有保存的 token 才能用 httpx 验，否则只能说明需要浏览器。"""
    from crawlers.qunar import QunarCrawler

    c = QunarCrawler(cfg, logger)
    token_path = os.path.join(c.user_data_dir, "token.json")
    if not os.path.exists(token_path):
        return SKIP, "没有 token 缓存，首次必须跑一次浏览器（直接执行 main.py 即可）"
    text = c._post_token_api("SZX", "KMG", "2026-12-20", "深圳", "昆明", "checkenv")
    if not text:
        return BLOCKED, "httpx 未拿到响应（1999 限流 / token 过期 / 网络不通）"
    flights = c._extract_qunar_flights(text)
    if flights:
        return OK, f"拿到 {len(flights)} 个航班，最低 ¥{min(x['price'] for x in flights):.0f}"
    return NETFAIL, "有响应但解析不出航班（字段结构可能变了）"


def check_tongcheng(cfg, logger, proxy):
    """同程：靠浏览器拦 XHR，自检里只做连通性判断，完整验证请直接跑 main.py。"""
    try:
        r = httpx.get(
            "https://m.ly.com/",
            timeout=15,
            proxy=proxy,
            headers={"User-Agent": MOBILE_UA},
        )
        if r.status_code < 400:
            return SKIP, f"域名可达（HTTP {r.status_code}），完整验证请跑 main.py（需浏览器）"
        return NETFAIL, f"HTTP {r.status_code}"
    except Exception as e:
        return NETFAIL, f"请求异常: {e}"


CHECKS = {
    "fliggy": check_fliggy,
    "qunar": check_qunar,
    "tongcheng": check_tongcheng,
}

ADVICE = {
    BLOCKED: [
        "当前出口 IP 已被平台列入风控，和代码无关。",
        "依次尝试：",
        "  1) 等 15~30 分钟再跑（临时冷却会自然恢复）",
        "  2) 降低频率：schedule.times 两次之间至少隔几小时，别用 interval 模式",
        "  3) 换出口 IP：config.yaml 的 crawler.proxy 填住宅代理，最稳",
        "  4) 云服务器换弹性公网 IP（通常能立刻解封，但可能再次被封）",
    ],
    CHANGED: [
        "接口本身变了（不是风控），需要更新爬虫里的 API 名/版本/字段解析。",
        "crash 前的原始响应在 debug/ 目录下，可据此定位。",
    ],
    NETFAIL: [
        "网络层就到了问题：先确认这台机器能直连目标域名（不走代理时）。",
        "容器里还要确认 DNS 正常：docker run --rm alpine nslookup h5api.m.taobao.com",
    ],
}


def main():
    ap = argparse.ArgumentParser(description="flight-monitor 环境自检")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("--platforms", default="", help="只测指定平台，逗号分隔")
    args = ap.parse_args()

    import logging
    logging.basicConfig(level=logging.ERROR, format="%(message)s")
    logger = logging.getLogger("jipiao")

    cfg = {}
    if os.path.exists(args.config):
        with open(args.config, "r", encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
    else:
        print(f"（未找到 {args.config}，用默认配置自检）\n")

    crawler_cfg = cfg.get("crawler") or {}
    proxy = str(crawler_cfg.get("proxy") or "").strip() or None

    print("=" * 62)
    print("flight-monitor 环境自检")
    print("=" * 62)
    print(f"配置文件   : {args.config}{'' if os.path.exists(args.config) else '（不存在）'}")
    print(f"出口代理   : {proxy or '未配置（直连）'}")
    sha = os.environ.get("FLIGHT_MONITOR_SHA", "").strip()
    print(f"镜像版本   : {sha or '未标注（镜像多半是旧的，代码更新后要重新 build）'}")

    ips = egress_ips(proxy)
    if ips:
        for ip, geo in ips:
            extra = f"   {geo}" if geo else ""
            print(f"出口公网IP : {ip}{extra}")
        if len(ips) > 1:
            print("             （多个探测源结果不一致，说明中间有 CDN/代理改写，"
                  "以国内源那条为准）")
    else:
        print("出口公网IP : 查询失败（可能没有外网）")
    if proxy and not ips:
        print("             ⚠️ 配了代理但查不到 IP，代理可能不通")
    print("-" * 62)

    names = [x.strip() for x in args.platforms.split(",") if x.strip()] \
        or [x for x in (cfg.get("platforms") or ["fliggy", "qunar", "tongcheng"])
            if x in CHECKS]
    results = {}
    for name in names:
        fn = CHECKS.get(name)
        if not fn:
            continue
        t0 = time.time()
        try:
            status, detail = fn(crawler_cfg, logger, proxy)
        except Exception as e:
            status, detail = NETFAIL, f"自检异常: {e}"
        cost = time.time() - t0
        results[name] = status
        print(f"{name:<10} {status:<6} ({cost:.1f}s)  {detail}")

    print("-" * 62)
    bad = {s for s in results.values() if s in ADVICE}
    if not bad:
        print("结论：至少没有检测到风控；直接 python3 main.py 跑一轮验证即可。")
    for s in bad:
        print(f"\n[{s}] 建议：")
        for line in ADVICE[s]:
            print(f"  {line}")
    if results.get("fliggy") == BLOCKED and results.get("qunar") == BLOCKED:
        print("\n两个平台同时风控，基本可以确定是出口 IP 的问题，不是代码。")
    print("=" * 62)
    return 0


if __name__ == "__main__":
    sys.exit(main())
