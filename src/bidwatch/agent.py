"""BidWatch Agent 主流程（Model-Based Reflex Agent）。

每次檢查：
  感知（抓貼文）→ 狀態（看過了嗎？）→ 判斷（競標標籤初篩 → LLM → 自我檢查 → 規則檢查）→ 行動（通知）
  （自我檢查是作業 3 加的：時間寫法容易出錯的貼文，請 LLM 對照原文再檢查一次結標時間）
使用者按「關注」之後：
  結標時間清楚 → 加進行事曆；不清楚 → 請使用者輸入時間 → 加進行事曆
"""

from __future__ import annotations

import re
import threading
from collections import Counter
from datetime import datetime, timedelta
from typing import Callable

from . import guardrails
from .config import TZ, Config
from .extractor import ExtractionError, LLMExtractor
from .models import Auction, AuctionInfo, Post
from .reflection import Reflector
from .store import Store
from .timeparse import parse_user_time
from .tools.calendar_tool import CalendarError
from .tools.fetch_posts_tool import FetchError, LoginRequiredError
from .tools.notify_tool import NotifyError, fmt_dt
from .trace import Trace

# 競標標籤：hashtag 裡有「競標」就算（實測有賣家用「#撈撈短期競標」這種自訂標籤）
BID_TAG = re.compile(r"[#＃][^\s#＃]*競標")
ALERT_AFTER_FAILURES = 3  # 連續幾次抓不到貼文就通知使用者

STAT_NAMES = {
    "new_posts": "新貼文",
    "reflected": "自我檢查",
    "corrected": "自我修正",
    "notified": "通知",
    "ignored": "不通知",
    "llm_failed": "LLM 失敗",
    "notify_failed": "通知失敗",
    "fetch_failed": "抓取失敗",
    "login_required": "登入失效",
}


def describe_stats(stats: Counter) -> str:
    if not stats:
        return "沒有新貼文"
    return "、".join(f"{STAT_NAMES.get(k, k)} {v} 篇" for k, v in stats.items())


def describe(info: AuctionInfo) -> str:
    if not info.is_auction:
        return "LLM 判斷：不是競標貼文"
    parts = [
        "是競標",
        "進行中" if info.is_active else "已結束",
        f"結標 {info.end_time or '沒寫'}" + ("" if info.end_time_certain else "（不明確）"),
    ]
    if info.has_buy_now is True:
        parts.append(f"直購 {info.buy_now_price or info.buy_now_note or '有'}")
    elif info.has_buy_now is False:
        parts.append("沒有直購")
    if info.extension_rule:
        parts.append("有防尾刀")
    if info.may_end_early:
        parts.append("可能提早結束")
    return "LLM 判斷：" + "、".join(parts)


class BidWatchAgent:
    def __init__(
        self,
        cfg: Config,
        fetcher,
        extractor: LLMExtractor,
        notifier,
        calendar,
        store: Store,
        trace: Trace,
        now_fn: Callable[[], datetime] | None = None,
        reflector: Reflector | None = None,
    ):
        self.cfg = cfg
        self.fetcher = fetcher
        self.extractor = extractor
        self.reflector = reflector  # None 或 mode=off：不做自我檢查（作業 2 的流程）
        self.notifier = notifier
        self.calendar = calendar
        self.store = store
        self.trace = trace
        self.now_fn = now_fn or (lambda: datetime.now(TZ))
        self._lock = threading.Lock()
        self._login_broken_at: float | None = None  # FB 登入失效時，記下登入檔的修改時間
        self._failures: Counter = Counter()  # 每個社團連續抓不到貼文的次數

    def now(self) -> datetime:
        return self.now_fn()

    # ------------------------------------------------------------------ 定時檢查
    def run_cycle(self) -> Counter:
        if not self._lock.acquire(blocking=False):  # 上一次還沒跑完就跳過
            return Counter()
        try:
            return self._run_cycle()
        finally:
            self._lock.release()

    def _run_cycle(self) -> Counter:
        stats: Counter = Counter()
        self.trace.step("輸入", f"排程觸發：檢查 {len(self.cfg.fb_group_ids)} 個社團")
        if self._login_still_broken():
            self.trace.step("決策", "FB 登入還沒修好 → 這次先不檢查")
            return stats
        self._retry_failed_notifications(stats)

        for group_id in self.cfg.fb_group_ids:
            first_run = not self.store.has_any_post(group_id)
            known = self.store.seen_ids(group_id)
            self.trace.step("工具呼叫", f"fetch_group_posts(group_id={group_id}, 已看過 {len(known)} 篇)")
            try:
                posts = self.fetcher.fetch(group_id, known)
            except LoginRequiredError as e:
                self.trace.step("錯誤", f"{e} → 暫停檢查，通知使用者重新登入")
                self._mark_login_broken()
                self._safe_send(f"⚠️ BidWatch：{e}\n請照 README 的步驟在電腦上重新執行 login-fb，存好之後會自動恢復。")
                stats["login_required"] += 1
                return stats
            except FetchError as e:
                self.trace.step("錯誤", f"抓貼文失敗：{e} → 這個社團下次再試")
                self._count_failure(group_id, stats)
                continue
            self.trace.step("觀察", f"抓到 {len(posts)} 篇貼文")
            if not posts:  # 正常的社團不會一篇都抓不到，可能是 FB 改版或被擋
                self._count_failure(group_id, stats)
                continue
            self._failures[group_id] = 0

            new_posts = [p for p in posts if not self.store.is_seen(p.post_id)]
            if first_run:
                cutoff = self.now() - timedelta(hours=self.cfg.first_run_hours)
                skipped = [p for p in new_posts if p.created_at < cutoff]
                for p in skipped:
                    self.store.mark_seen(p)
                new_posts = [p for p in new_posts if p.created_at >= cutoff]
                if skipped:
                    self.trace.step(
                        "決策", f"第一次執行：{len(skipped)} 篇超過 {self.cfg.first_run_hours} 小時的舊貼文只記下來、不通知"
                    )
            candidates = [p for p in new_posts if BID_TAG.search(p.text)]
            if new_posts:
                self.trace.step(
                    "決策", f"新貼文 {len(new_posts)} 篇，其中有競標標籤的 {len(candidates)} 篇 → 交給 LLM 判斷"
                )
            else:
                self.trace.step("決策", "沒有新貼文 → 這次不用做事")
            for p in new_posts:
                self.store.mark_seen(p)
            stats["new_posts"] += len(new_posts)
            for p in sorted(candidates, key=lambda p: p.created_at):
                self._handle_candidate(p, stats)

        purged = self.store.purge_old(self.now())
        if purged:
            self.trace.step("決策", f"隱私：刪掉 {purged} 篇超過 7 天的貼文內文")
        self.trace.step("結果", f"本次檢查完成：{describe_stats(stats)}")
        return stats

    def _handle_candidate(self, post: Post, stats: Counter) -> None:
        self.trace.step("工具呼叫", f"llm_extract(post={post.post_id})")
        try:
            info = self.extractor.extract(post)
        except ExtractionError as e:
            self.trace.step("錯誤", f"LLM 判斷失敗：{e} → 改成請使用者自己看")
            self._safe_send(f"有一篇可能是競標，但我沒辦法判斷內容，請自己看：\n{post.url}")
            stats["llm_failed"] += 1
            return
        self.trace.step("觀察", describe(info))
        if self.reflector is not None and self.reflector.mode != "off":
            info = self._self_check(post, info, stats)

        result = guardrails.check(post, info, self.now())
        auction = Auction(post=post, info=info, end_dt=result.end_dt, warnings=result.warnings)
        if not result.should_notify:
            self.trace.step("決策", f"{result.reason} → 不通知")
            self.store.save_auction(auction, "ignored")
            stats["ignored"] += 1
            return
        if result.warnings:
            self.trace.step("決策", "規則檢查：" + "、".join(result.warnings) + " → 還是通知，並標示出來")
        else:
            self.trace.step("決策", "規則檢查通過 → 通知使用者")
        self._send_auction(auction, stats)

    def _self_check(self, post: Post, info: AuctionInfo, stats: Counter) -> AuctionInfo:
        """作業 3：時間寫法容易出錯的貼文，請 LLM 對照原文再檢查一次結標時間（最多一次）。"""
        review = self.reflector.plan(post, info)
        if not review.checked:
            if review.skip_reason == "時間寫法單純":
                self.trace.step("決策", "時間寫法單純 → 不用再檢查")
            return info
        why = "、".join(review.reasons) if review.reasons else "設定成每篇都檢查"
        self.trace.step("決策", f"{why} → 請 LLM 對照原文再檢查一次結標時間")
        self.trace.step("工具呼叫", f"llm_reflect(post={post.post_id})")
        info, review = self.reflector.check(post, info, review)
        self.trace.step("觀察", review.describe())
        stats["reflected"] += 1
        if review.changed:
            stats["corrected"] += 1
        return info

    def _send_auction(self, auction: Auction, stats: Counter) -> None:
        post = auction.post
        self.trace.step("工具呼叫", f"send_notification(post={post.post_id}, 照片 {len(post.image_urls)} 張)")
        try:
            message_id = self.notifier.send_auction(auction)
        except NotifyError as e:
            self.trace.step("錯誤", f"通知失敗：{e} → 下次檢查再補送")
            self.store.save_auction(auction, "notify_failed")
            stats["notify_failed"] += 1
            return
        self.store.save_auction(auction, "notified", str(message_id))
        self.trace.step("觀察", "通知已送出，等使用者按「關注」或「略過」")
        stats["notified"] += 1

    def _retry_failed_notifications(self, stats: Counter) -> None:
        for post_id in self.store.auction_ids("notify_failed"):
            auction = self.store.get_auction(post_id)
            if auction and (auction.end_dt is None or auction.end_dt > self.now()):
                self.trace.step("決策", f"上次通知失敗的貼文 {post_id} → 重新傳送")
                self._send_auction(auction, stats)

    def _count_failure(self, group_id: str, stats: Counter) -> None:
        stats["fetch_failed"] += 1
        self._failures[group_id] += 1
        if self._failures[group_id] == ALERT_AFTER_FAILURES:  # 只在剛好第 3 次時通知，不會一直吵
            self.trace.step("決策", f"社團 {group_id} 連續 {ALERT_AFTER_FAILURES} 次抓不到貼文 → 通知使用者")
            self._safe_send(
                f"⚠️ BidWatch 連續 {ALERT_AFTER_FAILURES} 次抓不到社團 {group_id} 的貼文，"
                "可能是網路、FB 改版或帳號被要求驗證，請看一下電腦上的執行紀錄。"
            )

    # ------------------------------------------------------------------ 使用者操作
    def handle_follow(self, post_id: str) -> str:
        auction = self.store.get_auction(post_id)
        if auction is None:
            return "找不到這篇競標的資料"
        self.trace.step("輸入", f"使用者按了「關注」（post={post_id}）")
        status = self.store.auction_status(post_id)
        if status == "followed":
            return "這篇已經關注過了"
        if auction.end_dt is None:
            self.store.update_auction(post_id, status="waiting_time")
            self.store.set_waiting_time(post_id)
            self.trace.step("決策", "結標時間不明確 → 請使用者輸入")
            return "這篇的結標時間不明確，請直接回覆結標時間，例如：10/25 22:00"
        return self._add_to_calendar(auction)

    def handle_skip(self, post_id: str) -> str:
        self.trace.step("輸入", f"使用者按了「略過」（post={post_id}）")
        self.store.update_auction(post_id, status="skipped")
        if self.store.get_waiting_time() == post_id:
            self.store.set_waiting_time(None)
        return "好的，這篇略過"

    def handle_text(self, text: str) -> str | None:
        post_id = self.store.get_waiting_time()
        if not post_id:
            return None
        self.trace.step("輸入", f"使用者輸入結標時間：{text}")
        dt = parse_user_time(text, self.now())
        if dt is None:
            return "看不懂這個時間，請用「10/25 22:00」的格式再輸入一次"
        if dt <= self.now():
            return "這個時間已經過了，請再確認一次"
        auction = self.store.get_auction(post_id)
        if auction is None:
            self.store.set_waiting_time(None)
            return "找不到這篇競標的資料"
        auction.end_dt = dt
        self.store.update_auction(post_id, end_time=dt.isoformat())
        self.store.set_waiting_time(None)
        return self._add_to_calendar(auction)

    def _add_to_calendar(self, auction: Auction) -> str:
        post_id = auction.post.post_id
        title = f"結標：{auction.info.item_summary or '競標商品（見貼文照片）'}"
        minutes = "、".join(map(str, self.cfg.reminder_minutes))
        self.trace.step("工具呼叫", f"create_calendar_event(title={title}, time={fmt_dt(auction.end_dt)})")
        try:
            event_id = self.calendar.create_event(title, auction.end_dt, auction.post.url, self.cfg.reminder_minutes)
        except CalendarError as e:
            self.trace.step("錯誤", f"行事曆失敗：{e} → 改用 Telegram 定時提醒")
            scheduled = self._add_telegram_reminders(auction)
            self.store.update_auction(post_id, status="followed")
            if not scheduled:
                return f"⚠️ 行事曆加入失敗，請自己記下結標時間：{fmt_dt(auction.end_dt)}"
            return f"⚠️ 行事曆加入失敗，改成用 Telegram 在結標前 {minutes} 分鐘提醒你"
        self.store.update_auction(post_id, status="followed", calendar_event=event_id)
        self.trace.step("結果", f"已加入行事曆（結標前 {minutes} 分鐘提醒）")
        return f"✅ 已加入行事曆：{fmt_dt(auction.end_dt)}，會在結標前 {minutes} 分鐘提醒"

    def _add_telegram_reminders(self, auction: Auction) -> bool:
        """行事曆失敗時的備案：提醒存進資料庫，排程每分鐘檢查一次到期的提醒。"""
        scheduled = False
        for m in self.cfg.reminder_minutes:
            when = auction.end_dt - timedelta(minutes=m)
            if when > self.now():
                self.store.add_reminder(auction.post.post_id, when, f"⏰ {m} 分鐘後結標！\n{auction.post.url}")
                scheduled = True
        return scheduled

    def send_due_reminders(self) -> int:
        sent = 0
        for reminder_id, text in self.store.due_reminders(self.now()):
            try:
                self.notifier.send_text(text)
            except NotifyError as e:
                self.trace.step("錯誤", f"提醒送不出去：{e} → 1 分鐘後再試")
                continue
            self.store.mark_reminder_sent(reminder_id)
            sent += 1
        return sent

    def status_text(self) -> str:
        counts = self.store.count_by_status()
        return (
            "BidWatch 運作中\n"
            f"已通知 {counts.get('notified', 0)}、已關注 {counts.get('followed', 0)}、略過 {counts.get('skipped', 0)}"
        )

    # ------------------------------------------------------------------ 小工具
    def _safe_send(self, text: str) -> None:
        try:
            self.notifier.send_text(text)
        except NotifyError as e:
            self.trace.step("錯誤", f"連通知都傳不出去：{e}")

    def _mark_login_broken(self) -> None:
        path = getattr(self.fetcher, "state_path", None)
        self._login_broken_at = path.stat().st_mtime if path and path.exists() else 0.0

    def _login_still_broken(self) -> bool:
        """登入失效後就先停；等使用者重新執行 login-fb（登入檔有更新）才繼續。"""
        if self._login_broken_at is None:
            return False
        path = getattr(self.fetcher, "state_path", None)
        mtime = path.stat().st_mtime if path and path.exists() else 0.0
        if mtime > self._login_broken_at:
            self._login_broken_at = None
            return False
        return True
