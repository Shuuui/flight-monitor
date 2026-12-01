"""数据模型"""
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional


@dataclass
class FlightPrice:
    platform: str           # ctrip / fliggy / tongcheng / qunar
    from_city: str          # 出发地（三字码）
    to_city: str            # 目的地（三字码）
    depart_date: str        # YYYY-MM-DD
    price: float            # 该航班在该平台的最低价（含税，元）
    airline: str = ""       # 航司
    flight_no: str = ""     # 航班号（中转航班用 / 连接，如 3U6796/3U6619）
    depart_time: str = ""   # HH:MM
    arrive_time: str = ""   # HH:MM
    duration_minutes: int = 0   # 总行程时间（分钟），0 表示平台未提供
    stops: int = 0              # 经停/中转次数，0 表示直飞
    fetched_at: str = field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    extra: str = ""         # 备用字段（JSON 字符串等）

    @property
    def flight_key(self) -> str:
        """跨平台识别"同一个航班"用的键：出发日期 + 航班号 + 起飞时刻。

        同一航班在不同平台航班号写法一致（中转航班段号顺序也一致），
        起飞时刻能区分同号航班一天多班，出发日期避免多日期监控时跨天误合并。
        """
        no = "".join(str(self.flight_no or "").upper().split())
        if not no:
            return ""
        return f"{self.depart_date or ''}|{no}@{self.depart_time or ''}"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Route:
    from_code: str
    from_name: str
    to_code: str
    to_name: str
    dates: list
    # None 表示继承全局 alert 配置；0（max_stops 为 -1）表示显式覆盖为不限
    alert_threshold: Optional[float] = None
    max_duration_minutes: Optional[int] = None
    max_stops: Optional[int] = None


def parse_duration(value) -> int:
    """把各平台五花八门的时长写法统一成分钟。

    支持 "2h35m"（同程）、"2时15分"（去哪儿）、"2小时35分"、
    "155"（飞猪，单位分钟）、"155分钟"、"1天2时"。
    无法解析时返回 0。
    """
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value) if value > 0 else 0
    s = str(value).strip()
    if not s:
        return 0
    if s.isdigit():
        return int(s)
    total = 0
    # 注意：这里不能用 \b —— 中文与数字之间不构成单词边界，
    # "2时15分" 若用 \b 匹配会把时数漏掉，只剩 15 分。
    m = re.search(r"(\d+)\s*(?:天|day)", s, re.I)
    if m:
        total += int(m.group(1)) * 24 * 60
    m = re.search(r"(\d+)\s*(?:小时|时|h)", s, re.I)
    if m:
        total += int(m.group(1)) * 60
    m = re.search(r"(\d+)\s*(?:分钟|分|m)", s, re.I)
    if m:
        total += int(m.group(1))
    if total:
        return total
    # 兜底：HH:MM 或 "1:55"
    m = re.search(r"(\d{1,2}):(\d{2})", s)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    return 0


def duration_from_times(depart_time: str, arrive_time: str, cross_days: int = 0) -> int:
    """由起降 HH:MM 估算时长（跨天用 cross_days 修正）。

    只在平台没给时长时兜底使用；解析失败返回 0。
    """
    dm = re.match(r"^(\d{1,2}):(\d{2})$", (depart_time or "").strip())
    am = re.match(r"^(\d{1,2}):(\d{2})$", (arrive_time or "").strip())
    if not (dm and am):
        return 0
    dep = int(dm.group(1)) * 60 + int(dm.group(2))
    arr = int(am.group(1)) * 60 + int(am.group(2)) + cross_days * 24 * 60
    diff = arr - dep
    while diff <= 0:
        diff += 24 * 60
    return diff if diff < 3 * 24 * 60 else 0


# 各平台对时长的取整差异在这个范围内视为一致
DURATION_TOLERANCE_MINUTES = 15


def resolve_duration(depart_time: str, arrive_time: str,
                     given_minutes: int, cross_days: int = 0) -> int:
    """校验平台给的时长，必要时用起降时刻纠正。

    起降时刻在响应里总是自洽的，由它反推的分钟数是**下界**
    （真实跨天次数未知时只会少算、不会多算）。所以：

    - 平台值 ≥ 下界 → 可信（多出来的是真正的隔夜/中转时间），保留平台值；
    - 平台值 < 下界 → 物理上不可能，说明这个时长串到了别的航班头上
      （去哪儿被打散的响应里实测出现过），改用起降时刻推算。

    两边都拿不到时返回 0。
    """
    by_clock = duration_from_times(depart_time, arrive_time, cross_days)
    if not given_minutes:
        return by_clock
    if not by_clock:
        return given_minutes
    if given_minutes + DURATION_TOLERANCE_MINUTES < by_clock:
        return by_clock
    return given_minutes
