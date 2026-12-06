"""規則檢查（Guardrails）：LLM 的答案不直接相信，先用簡單規則檢查一次。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .config import TZ
from .models import AuctionInfo, Post

MAX_DAYS = 45  # 結標時間不太可能在發文 45 天以後


@dataclass
class CheckResult:
    should_notify: bool
    end_dt: datetime | None  # 檢查過、可以放進行事曆的結標時間；不確定就是 None
    reason: str = ""
    warnings: list[str] = field(default_factory=list)


def parse_end_time(value: str | None) -> datetime | None:
    if not value:
        return None
    value = value.strip().replace("T", " ")[:16]
    for fmt in ("%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    return None


def check(post: Post, info: AuctionInfo, now: datetime) -> CheckResult:
    if not info.is_auction:
        return CheckResult(False, None, "不是競標貼文")
    if not info.is_active:
        return CheckResult(False, None, "賣家已經寫了結標或流標")

    warnings: list[str] = []
    # LLM 自己說不確定的時間（例如只寫「週末」）不採用，之後請使用者輸入
    end_dt = parse_end_time(info.end_time) if info.end_time_certain else None
    if info.end_time_certain and info.end_time and end_dt is None:
        warnings.append(f"LLM 給的時間格式看不懂：{info.end_time}")

    if end_dt is not None:
        if end_dt <= post.created_at:
            warnings.append("結標時間比發文時間還早，可能抓錯了")
            end_dt = None
        elif end_dt > post.created_at + timedelta(days=MAX_DAYS):
            warnings.append("結標時間離發文太久，可能抓錯了")
            end_dt = None
        elif end_dt <= now:
            return CheckResult(False, end_dt, "結標時間已經過了")

    if end_dt is None:
        warnings.append("結標時間不明確")

    # 直購：寫「沒有直購」時不該有金額；金額是 0 或負的也不合理
    if info.has_buy_now is False or (info.buy_now_price is not None and info.buy_now_price <= 0):
        info.buy_now_price = None

    return CheckResult(True, end_dt, "進行中的競標", warnings)
