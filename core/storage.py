"""SQLite 价格存储"""
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import List, Optional

from .models import FlightPrice


SCHEMA = """
CREATE TABLE IF NOT EXISTS flight_prices (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    platform    TEXT NOT NULL,
    from_city   TEXT NOT NULL,
    to_city     TEXT NOT NULL,
    depart_date TEXT NOT NULL,
    price       REAL NOT NULL,
    airline     TEXT,
    flight_no   TEXT,
    depart_time TEXT,
    arrive_time TEXT,
    duration_minutes INTEGER DEFAULT 0,
    stops       INTEGER DEFAULT 0,
    fetched_at  TEXT NOT NULL,
    extra       TEXT
);
CREATE INDEX IF NOT EXISTS idx_route_date
    ON flight_prices (from_city, to_city, depart_date, platform);
CREATE INDEX IF NOT EXISTS idx_fetched_at
    ON flight_prices (fetched_at);

CREATE TABLE IF NOT EXISTS alert_state (
    route_key   TEXT PRIMARY KEY,   -- from-to-date 组合
    last_price  REAL NOT NULL,
    last_sent_at TEXT NOT NULL
);
"""

# 老库补列（CREATE TABLE IF NOT EXISTS 不会改动已存在的表）
MIGRATIONS = [
    ("flight_prices", "duration_minutes", "INTEGER DEFAULT 0"),
    ("flight_prices", "stops", "INTEGER DEFAULT 0"),
]


class PriceStorage:
    def __init__(self, db_path: str):
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self.db_path = db_path
        self._init_schema()

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self):
        with self._conn() as c:
            try:
                c.execute("PRAGMA journal_mode=WAL")
                c.execute("PRAGMA synchronous=NORMAL")
            except Exception:
                pass
            c.executescript(SCHEMA)
            for table, column, decl in MIGRATIONS:
                try:
                    cols = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
                except Exception:
                    continue
                if column not in cols:
                    try:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
                    except Exception:
                        pass

    @staticmethod
    def _price_row(fp: FlightPrice) -> tuple:
        return (
            fp.platform, fp.from_city, fp.to_city, fp.depart_date, fp.price,
            fp.airline, fp.flight_no, fp.depart_time, fp.arrive_time,
            int(fp.duration_minutes or 0), int(fp.stops or 0),
            fp.fetched_at, fp.extra,
        )

    _INSERT_SQL = """INSERT INTO flight_prices
        (platform, from_city, to_city, depart_date, price,
         airline, flight_no, depart_time, arrive_time,
         duration_minutes, stops, fetched_at, extra)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)"""

    def save(self, fp: FlightPrice):
        with self._conn() as c:
            c.execute(self._INSERT_SQL, self._price_row(fp))

    def save_many(self, prices: List[FlightPrice]):
        if not prices:
            return
        rows = [self._price_row(p) for p in prices]
        with self._conn() as c:
            c.executemany(self._INSERT_SQL, rows)

    def cleanup_old_records(self, keep_days: int = 90) -> int:
        """清理早于 keep_days 天的历史抓取记录，防止数据库无限增长。"""
        if keep_days <= 0:
            return 0
        cutoff = (datetime.now() - timedelta(days=keep_days)).strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as c:
            cur = c.execute("DELETE FROM flight_prices WHERE fetched_at < ?", (cutoff,))
            return cur.rowcount

    def last_lowest(self, from_city: str, to_city: str, depart_date: str,
                    platform: Optional[str] = None) -> Optional[sqlite3.Row]:
        sql = ("SELECT * FROM flight_prices WHERE from_city=? AND to_city=? "
               "AND depart_date=?")
        args = [from_city, to_city, depart_date]
        if platform:
            sql += " AND platform=?"
            args.append(platform)
        sql += " ORDER BY price ASC LIMIT 1"
        with self._conn() as c:
            return c.execute(sql, args).fetchone()

    # ---- alert_state: 记录上次已推送价格，用于去抖 ----
    def get_alert_state(self, route_key: str) -> Optional[float]:
        with self._conn() as c:
            row = c.execute(
                "SELECT last_price FROM alert_state WHERE route_key=?",
                (route_key,),
            ).fetchone()
            return float(row["last_price"]) if row else None

    def set_alert_state(self, route_key: str, price: float):
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._conn() as c:
            c.execute(
                "INSERT INTO alert_state (route_key, last_price, last_sent_at) "
                "VALUES (?,?,?) ON CONFLICT(route_key) DO UPDATE SET "
                "last_price=excluded.last_price, last_sent_at=excluded.last_sent_at",
                (route_key, price, now),
            )

    def clear_alert_state(self, route_key: str):
        with self._conn() as c:
            c.execute("DELETE FROM alert_state WHERE route_key=?", (route_key,))
