"""測試：規則檢查（Guardrails）、使用者輸入時間、排程時段。"""

from datetime import datetime

import pytest

from bidwatch.config import TZ
from bidwatch.guardrails import check
from bidwatch.models import AuctionInfo, Post
from bidwatch.scheduler import other_hours, parse_hours
from bidwatch.timeparse import parse_user_time

NOW = datetime(2026, 10, 20, 23, 50, tzinfo=TZ)
POST = Post("1", "g", datetime(2026, 10, 20, 21, 0, tzinfo=TZ), "#競標", "https://example.com/1")


def info(**kw):
    base = dict(is_auction=True, is_active=True, end_time="2026-10-25 22:00", end_time_certain=True)
    base.update(kw)
    return AuctionInfo(**base)


def test_normal_auction_passes():
    r = check(POST, info(), NOW)
    assert r.should_notify and r.end_dt == datetime(2026, 10, 25, 22, 0, tzinfo=TZ) and not r.warnings


def test_end_before_post_is_treated_as_unclear():
    r = check(POST, info(end_time="2026-10-19 22:00"), NOW)
    assert r.should_notify and r.end_dt is None
    assert "結標時間比發文時間還早，可能抓錯了" in r.warnings and "結標時間不明確" in r.warnings


def test_end_too_far_is_treated_as_unclear():
    r = check(POST, info(end_time="2027-03-01 22:00"), NOW)
    assert r.end_dt is None and "結標時間離發文太久，可能抓錯了" in r.warnings


def test_already_ended_by_time_is_not_notified():
    r = check(POST, info(end_time="2026-10-20 23:00"), NOW)
    assert not r.should_notify and r.reason == "結標時間已經過了"


def test_inactive_or_not_auction_is_not_notified():
    assert not check(POST, info(is_active=False), NOW).should_notify
    assert not check(POST, info(is_auction=False), NOW).should_notify


def test_uncertain_time_is_not_used():
    r = check(POST, info(end_time="2026-10-24 22:00", end_time_certain=False), NOW)
    assert r.should_notify and r.end_dt is None and "結標時間不明確" in r.warnings


def test_no_buy_now_clears_price():
    i = info(has_buy_now=False, buy_now_price=500)
    check(POST, i, NOW)
    assert i.buy_now_price is None


@pytest.mark.parametrize(
    "text, expected",
    [
        ("10/25 22:00", datetime(2026, 10, 25, 22, 0, tzinfo=TZ)),
        ("10/25 22：00", datetime(2026, 10, 25, 22, 0, tzinfo=TZ)),
        ("2026/10/27 21:30", datetime(2026, 10, 27, 21, 30, tzinfo=TZ)),
        ("10月25日 22點", datetime(2026, 10, 25, 22, 0, tzinfo=TZ)),
        ("結標是 10/25 22:00 喔", datetime(2026, 10, 25, 22, 0, tzinfo=TZ)),
    ],
)
def test_parse_user_time(text, expected):
    assert parse_user_time(text, NOW) == expected


def test_parse_user_time_next_year_and_invalid():
    december = datetime(2026, 12, 30, 12, 0, tzinfo=TZ)
    assert parse_user_time("1/2 21:00", december) == datetime(2027, 1, 2, 21, 0, tzinfo=TZ)
    assert parse_user_time("明天晚上", NOW) is None
    assert parse_user_time("13/40 25:00", NOW) is None


def test_peak_and_normal_hours():
    assert parse_hours("19-23") == {19, 20, 21, 22, 23}
    assert other_hours("19-23") == ",".join(str(h) for h in range(19))
    with pytest.raises(ValueError):
        parse_hours("20-25")
