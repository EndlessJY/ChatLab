"""统一时区工具：默认固定按北京时间（Asia/Shanghai, UTC+8）解析微信时间戳。

避免本机系统时区设为海外（如 PST -08:00）时导致 24H 生物钟、深夜统计、
日历热力图、聊天记录时间与 AI 精读日期整体错位。
"""

from __future__ import annotations

import datetime

BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8), name="CST")


def bj_dt(ts: int | float) -> datetime.datetime:
    """将 Unix 秒级时间戳转为北京时间 datetime。"""
    return datetime.datetime.fromtimestamp(float(ts), tz=BEIJING_TZ)


def bj_date(ts: int | float) -> datetime.date:
    """将 Unix 秒级时间戳转为北京时间 date。"""
    return bj_dt(ts).date()


def bj_fmt(ts: int | float, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    if not ts:
        return ""
    return bj_dt(ts).strftime(fmt)


def bj_parse_date_ts(raw: str, *, end_of_day: bool = False) -> int | None:
    """将 YYYY-MM-DD 按北京时间转为当日 00:00:00 或 23:59:59 的 Unix 时间戳。"""
    s = (raw or "").strip()
    if not s:
        return None
    if s.isdigit():
        return int(s)
    dt = datetime.datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=BEIJING_TZ)
    if end_of_day:
        dt = dt.replace(hour=23, minute=59, second=59)
    return int(dt.timestamp())
