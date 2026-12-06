"""解析使用者在 Telegram 自己輸入的結標時間，例如「10/25 22:00」。"""

from __future__ import annotations

import re
from datetime import datetime

from .config import TZ

_PATTERN = re.compile(
    r"(?:(\d{4})\s*[/\-.年]\s*)?(\d{1,2})\s*[/\-.月]\s*(\d{1,2})\s*日?\s+(\d{1,2})\s*[:：點]\s*(\d{2})?"
)


def parse_user_time(text: str, now: datetime) -> datetime | None:
    """支援 10/25 22:00、10/25 22：00、2026/10/25 22:00、10月25日 22點。
    沒寫年份時用今年；如果算出來是半年前，就當成明年（例如 12 月底輸入 1/2）。"""
    m = _PATTERN.search(text.strip())
    if not m:
        return None
    year, month, day, hour, minute = m.groups()
    try:
        dt = datetime(int(year or now.year), int(month), int(day), int(hour), int(minute or 0), tzinfo=TZ)
    except ValueError:
        return None
    if not year and (now - dt).days > 180:
        dt = dt.replace(year=dt.year + 1)
    return dt
