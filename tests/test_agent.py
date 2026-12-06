"""測試：Agent 完整流程和失敗情境（測試模式的 Tool，不需要任何帳號）。

LLM 這裡用測試集的標準答案代替，所以測的是「Agent 流程和錯誤處理」對不對；
LLM 本身準不準，用 python -m bidwatch eval 搭配 Ollama 上的開源模型來測。
"""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from bidwatch.agent import BidWatchAgent
from bidwatch.config import TZ, Config
from bidwatch.evaluate import LabelExtractor, run_eval
from bidwatch.extractor import ExtractionError
from bidwatch.store import Store
from bidwatch.tools.calendar_tool import ConsoleCalendar
from bidwatch.tools.fetch_posts_tool import FetchError, JsonFileFetcher, LoginRequiredError
from bidwatch.tools.notify_tool import ConsoleNotifier, NotifyError, format_auction_message
from bidwatch.trace import Trace

DATA = Path(__file__).parent / "data"
LABELS = json.loads((DATA / "labels.json").read_text(encoding="utf-8"))
EXPECTED_NOTIFY = {pid for pid, label in LABELS.items() if label["notify"]}


class CountingExtractor(LabelExtractor):
    def __init__(self, labels):
        super().__init__(labels)
        self.seen = []

    def extract(self, post):
        self.seen.append(post.post_id)
        return super().extract(post)


class Clock:
    def __init__(self):
        self.now = datetime(2026, 10, 20, 23, 50, tzinfo=TZ)

    def __call__(self):
        return self.now


def make_agent(fetcher=None, extractor=None, notifier=None, calendar=None, clock=None):
    fetcher = fetcher or JsonFileFetcher(DATA / "test_posts.json")
    cfg = Config(fb_group_ids=["100000000000001"], first_run_hours=24 * 365)
    return BidWatchAgent(
        cfg=cfg,
        fetcher=fetcher,
        extractor=extractor or CountingExtractor(LABELS),
        notifier=notifier or ConsoleNotifier(),
        calendar=calendar or ConsoleCalendar(),
        store=Store(":memory:"),
        trace=Trace(echo=False),
        now_fn=clock or Clock(),
    )


def notified_ids(agent):
    return set(agent.store.auction_ids("notified"))


def test_full_cycle_notifies_only_active_auctions():
    agent = make_agent()
    stats = agent.run_cycle()
    assert notified_ids(agent) == EXPECTED_NOTIFY
    assert stats["new_posts"] == len(LABELS) == 30 and stats["notified"] == len(EXPECTED_NOTIFY)
    # 沒有 #競標 的貼文不會浪費 LLM
    untagged = {pid for pid, label in LABELS.items() if label["llm"] is None}
    assert untagged.isdisjoint(agent.extractor.seen)


def test_bid_tag_variants():
    """實測發現的漏抓：賣家會用自訂的競標標籤。"""
    from bidwatch.agent import BID_TAG

    for text in ["#競標 散卡", "#撈撈短期競標 晚上10:00結標", "＃競標（全形）", "#售#競標"]:
        assert BID_TAG.search(text), text
    for text in ["推推朋友的競標文！", "#徵 不看N不看競標", "#售 PR 卡一張"]:
        assert not BID_TAG.search(text), text


def test_second_cycle_does_not_repeat():
    agent = make_agent()
    agent.run_cycle()
    stats = agent.run_cycle()
    assert stats["notified"] == 0 and stats["new_posts"] == 0


def test_follow_adds_calendar_event_with_reminders():
    calendar = ConsoleCalendar()
    agent = make_agent(calendar=calendar)
    agent.run_cycle()
    reply = agent.handle_follow("9000000000000002")  # 10/24早上8:00結標
    assert reply.startswith("✅ 已加入行事曆：10/24（六）08:00")
    event = calendar.events[0]
    assert event["start"]["dateTime"] == "2026-10-24T08:00:00+08:00"
    assert [r["minutes"] for r in event["reminders"]["overrides"]] == [30, 5]
    assert agent.store.auction_status("9000000000000002") == "followed"


def test_unclear_time_asks_user_then_adds_event():
    calendar = ConsoleCalendar()
    agent = make_agent(calendar=calendar)
    agent.run_cycle()
    assert "請直接回覆結標時間" in agent.handle_follow("9000000000000003")
    assert "看不懂" in agent.handle_text("週末吧")
    assert "已經過了" in agent.handle_text("10/20 21:00")
    assert agent.handle_text("10/27 21:00").startswith("✅ 已加入行事曆")
    assert calendar.events[0]["start"]["dateTime"] == "2026-10-27T21:00:00+08:00"
    assert agent.handle_text("隨便打字") is None  # 沒有在等時間時不處理


def test_skip():
    agent = make_agent()
    agent.run_cycle()
    agent.handle_skip("9000000000000004")
    assert agent.store.auction_status("9000000000000004") == "skipped"


def test_message_format():
    agent = make_agent()
    agent.run_cycle()
    cheap = format_auction_message(agent.store.get_auction("9000000000000014"))
    assert cheap.splitlines()[0] == "⚡ 有直購：$150"  # 直購放第一行
    multi = format_auction_message(agent.store.get_auction("9000000000000002"))
    assert "🔔 新競標：見圖片" in multi
    unclear = format_auction_message(agent.store.get_auction("9000000000000003"))
    assert "⚠️ 結標時間不明確" in unclear
    early = format_auction_message(agent.store.get_auction("9000000000000013"))
    assert "🔁 有防尾刀" in early and "可能提早結束" in early


# ---------------- 失敗情境 ----------------


class BrokenFetcher:
    def __init__(self, error, state_path=None):
        self.error = error
        self.state_path = state_path
        self.calls = 0

    def fetch(self, group_id, known_ids):
        self.calls += 1
        raise self.error


def test_failure_fb_login_expired(tmp_path):
    """失敗情境 1：FB 登入失效 → 通知使用者，之後先暫停，等重新登入才繼續。"""
    state = tmp_path / "fb_state.json"
    state.write_text("{}")
    fetcher = BrokenFetcher(LoginRequiredError("FB 登入失效（被導到登入頁或安全驗證頁）"), state)
    notifier = ConsoleNotifier()
    agent = make_agent(fetcher=fetcher, notifier=notifier)
    assert agent.run_cycle()["login_required"] == 1
    assert "重新執行 login-fb" in notifier.sent[-1]
    agent.run_cycle()
    assert fetcher.calls == 1  # 登入檔沒更新 → 不再一直嘗試
    state.write_text('{"cookies": []}')
    import os

    os.utime(state, (state.stat().st_mtime + 10,) * 2)  # 模擬使用者重新登入
    agent.run_cycle()
    assert fetcher.calls == 2


def test_failure_fetch_error_skips_group():
    """抓貼文時網路錯誤 → 這次跳過，不會整個程式當掉。"""
    agent = make_agent(fetcher=BrokenFetcher(FetchError("timeout")))
    assert agent.run_cycle()["fetch_failed"] == 1


def test_failure_llm_error_falls_back_to_user():
    """失敗情境 2：LLM 連不上或格式一直錯 → 通知使用者自己看，不會漏掉。"""

    class AlwaysFail:
        def extract(self, post):
            raise ExtractionError("APIConnectionError")

    notifier = ConsoleNotifier()
    agent = make_agent(extractor=AlwaysFail(), notifier=notifier)
    stats = agent.run_cycle()
    tagged = sum(1 for label in LABELS.values() if label["llm"] is not None)
    assert stats["llm_failed"] == tagged
    assert all("請自己看" in s for s in notifier.sent)


def test_failure_calendar_falls_back_to_telegram_reminders():
    """失敗情境 3：Google 行事曆失敗 → 改用 Telegram 在結標前提醒（提醒存在資料庫，重開也不會不見）。"""
    clock, notifier = Clock(), ConsoleNotifier()
    agent = make_agent(calendar=ConsoleCalendar(fail=True), notifier=notifier, clock=clock)
    agent.run_cycle()
    reply = agent.handle_follow("9000000000000002")
    assert "改成用 Telegram" in reply
    end = datetime(2026, 10, 24, 8, 0, tzinfo=TZ)
    assert agent.store.pending_reminders() == [end - timedelta(minutes=30), end - timedelta(minutes=5)]
    assert agent.send_due_reminders() == 0  # 還沒到時間
    clock.now = end - timedelta(minutes=29)
    assert agent.send_due_reminders() == 1 and "30 分鐘後結標" in notifier.sent[-1]
    assert agent.send_due_reminders() == 0  # 不會重複送
    assert agent.store.pending_reminders() == [end - timedelta(minutes=5)]


def test_failure_notification_is_retried_next_cycle():
    """失敗情境 4：Telegram 傳送失敗 → 記下來，下次檢查自動補送。"""

    class FlakyNotifier(ConsoleNotifier):
        def __init__(self):
            super().__init__()
            self.broken = True

        def send_auction(self, a):
            if self.broken:
                raise NotifyError("sendMessage 失敗：Too Many Requests")
            return super().send_auction(a)

    notifier = FlakyNotifier()
    agent = make_agent(notifier=notifier)
    assert agent.run_cycle()["notify_failed"] == len(EXPECTED_NOTIFY)
    notifier.broken = False
    assert agent.run_cycle()["notified"] == len(EXPECTED_NOTIFY)
    assert notified_ids(agent) == EXPECTED_NOTIFY
    assert len(agent.store.get_auction("9000000000000004").post.image_urls) == 5  # 補送時照片還在


def test_eval_table_runs(tmp_path):
    result = run_eval(DATA / "test_posts.json", DATA / "labels.json", LabelExtractor(LABELS), tmp_path / "eval.md")
    assert result["summary"]["passed"] == len(LABELS)  # 標準答案當 LLM，流程應該全部通過
    assert "| T01 |" in (tmp_path / "eval.md").read_text(encoding="utf-8")


def test_follow_twice_does_not_create_two_events():
    calendar = ConsoleCalendar()
    agent = make_agent(calendar=calendar)
    agent.run_cycle()
    agent.handle_follow("9000000000000002")
    assert agent.handle_follow("9000000000000002") == "這篇已經關注過了"
    assert len(calendar.events) == 1


class EmptyFetcher:
    state_path = None

    def fetch(self, group_id, known_ids):
        return []


def test_failure_alert_after_three_empty_fetches():
    """抓不到任何貼文（FB 改版、被擋）連續 3 次 → 通知使用者一次，不會一直吵。"""
    notifier = ConsoleNotifier()
    agent = make_agent(fetcher=EmptyFetcher(), notifier=notifier)
    for _ in range(5):
        agent.run_cycle()
    alerts = [s for s in notifier.sent if "連續 3 次抓不到" in s]
    assert len(alerts) == 1


def test_store_is_safe_with_two_threads():
    """排程和 Telegram 是不同執行緒，同時寫資料庫也不能出錯。"""
    import threading

    from bidwatch.models import Post

    store = Store(":memory:")
    errors = []

    def worker(offset):
        try:
            for i in range(300):
                post = Post(f"{offset}{i:05d}", "g", datetime(2026, 10, 20, 21, 0, tzinfo=TZ), "x", "u", ["a"])
                store.mark_seen(post)
                store.set_waiting_time(post.post_id)
                store.is_seen(post.post_id)
        except Exception as e:  # pragma: no cover - 失敗時才會進來
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(store.seen_ids("g", limit=1000)) == 600
