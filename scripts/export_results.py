"""从 SQLite 导出最近一次抓取结果为标准 JSON（供 GitHub Pages 使用）。"""
import argparse
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

# 报告里显示的中文城市名（三字码 → 名）。DB 里只存三字码，
# 这里补齐让报告标题不至于变成 "SZX (SZX) ⇄ KMG (KMG)"。
CITY_NAMES = {
    "PEK": "北京", "PKX": "北京大兴", "SHA": "上海虹桥", "PVG": "上海浦东",
    "CAN": "广州", "SZX": "深圳", "CTU": "成都", "TFU": "成都天府",
    "CKG": "重庆", "XIY": "西安", "KMG": "昆明", "HGH": "杭州",
    "NKG": "南京", "WUH": "武汉", "CSX": "长沙", "XMN": "厦门",
    "TAO": "青岛", "TSN": "天津", "CGO": "郑州", "SYX": "三亚",
    "HAK": "海口", "LZO": "泸州", "BJS": "北京", "HRB": "哈尔滨",
    "SHE": "沈阳", "DLC": "大连", "FOC": "福州", "NNG": "南宁",
    "KWE": "贵阳", "LHW": "兰州", "URC": "乌鲁木齐", "TNA": "济南",
    "HFE": "合肥", "NGB": "宁波", "WNZ": "温州", "ZUH": "珠海",
    "CGQ": "长春",
}

def city_name(code: str) -> str:
    return CITY_NAMES.get((code or "").upper(), code or "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/prices.db")
    ap.add_argument("--out", default="docs/data/latest.json")
    ap.add_argument("--window-minutes", type=int, default=30,
                    help="把最近 N 分钟的抓取视为\"同一轮\"")
    args = ap.parse_args()

    db = Path(args.db)
    if not db.exists():
        print("DB not found, skipping export")
        return

    con = sqlite3.connect(str(db))
    # 找最新的 fetched_at
    latest_ts = con.execute("SELECT MAX(fetched_at) FROM flight_prices").fetchone()[0]
    if not latest_ts:
        print("No data in DB")
        return

    cutoff = (datetime.fromisoformat(latest_ts) - timedelta(minutes=args.window_minutes)).isoformat(sep=" ")
    rows = con.execute(
        "SELECT platform, from_city, to_city, depart_date, price, airline, "
        "flight_no, depart_time, arrive_time, fetched_at, "
        "COALESCE(duration_minutes,0), COALESCE(stops,0) "
        "FROM flight_prices WHERE fetched_at >= ? ORDER BY fetched_at",
        (cutoff,),
    ).fetchall()

    # 历史走势（近7天）
    hist_rows = con.execute(
        "SELECT from_city, to_city, depart_date, platform, price, fetched_at "
        "FROM flight_prices WHERE fetched_at >= datetime('now','-7 days') ORDER BY fetched_at"
    ).fetchall()
    con.close()

    results = [
        {
            "platform": r[0], "from": r[1], "to": r[2], "date": r[3],
            "price": r[4], "airline": r[5], "flight_no": r[6],
            "depart_time": r[7], "arrive_time": r[8], "fetched_at": r[9],
            "duration_minutes": r[10], "stops": r[11],
        }
        for r in rows
    ]

    # 汇总 summary（每个平台取该航线当日的最低价，再取全平台最低）
    routes: dict = {}
    for r in results:
        key = (r["from"], r["to"], r["date"])
        routes.setdefault(key, []).append(r)
    summary = []
    for (fc, tc, d), items in sorted(routes.items()):
        best = min(items, key=lambda x: x["price"])
        per_platform = {}
        for i in items:
            cur = per_platform.get(i["platform"])
            if cur is None or i["price"] < cur:
                per_platform[i["platform"]] = i["price"]
        # 跨平台的同一航班（航班号+起飞时刻相同）只算一个
        uniq = {(i["flight_no"], i["depart_time"]) for i in items if i["flight_no"]}
        summary.append({
            "from": fc, "to": tc, "date": d,
            "per_platform": per_platform,
            "min_price": best["price"],
            "best_platform": best["platform"],
            "best_flight": f"{best['airline']}{best['flight_no']}",
            "best_depart_time": best["depart_time"],
            "best_arrive_time": best["arrive_time"],
            "best_duration_minutes": best["duration_minutes"],
            "best_stops": best["stops"],
            "flight_count": len(uniq) or len(items),
        })

    if not summary:
        print("No results in latest window")
        return

    # 从 summary 推断 query 信息
    from_codes = list({s["from"] for s in summary})
    to_codes   = list({s["to"]   for s in summary})
    platforms  = sorted({r["platform"] for r in results})
    depart_dates = sorted({s["date"] for s in summary if s["from"] == from_codes[0]})
    return_dates = sorted({s["date"] for s in summary if s["from"] == to_codes[0]}) if len(to_codes) > 1 else []

    # 历史 trend_data：同一轮抓取里有几十个航班，走势线只该画"该轮最低价"，
    # 否则每个航班都会在同一条竖线上点一个点，图会糊成一片。
    trend: dict = {}
    for fc, tc, d, p, price, ts in hist_rows:
        bucket = (ts or "")[:16]          # 按分钟归并成"同一轮"
        series = trend.setdefault(d, {}).setdefault(p, {})
        cur = series.get(bucket)
        if cur is None or float(price) < cur:
            series[bucket] = float(price)
    trend = {
        d: {p: [{"t": b, "v": v} for b, v in sorted(series.items())]
            for p, series in plats.items()}
        for d, plats in trend.items()
    }

    payload = {
        "ok": True,
        "data": {
            "query": {
                "from": {"code": from_codes[0], "name": city_name(from_codes[0])},
                "to":   {"code": to_codes[0],   "name": city_name(to_codes[0])},
                "depart_dates": depart_dates,
                "return_dates": return_dates,
                "platforms": platforms,
                "threshold": 0,
                "query_time": latest_ts,
            },
            "results": results,
            "summary": summary,
            "trend": trend,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Exported {len(results)} records → {out}")


if __name__ == "__main__":
    main()
