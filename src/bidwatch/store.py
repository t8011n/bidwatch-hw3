"""SQLite 狀態資料庫：記住看過的貼文、通知過的競標、使用者的選擇和待送的提醒。

Agent 每次檢查都會先問這裡「這篇看過了嗎？」，所以同一篇不會重複通知，
程式重開之後也還記得。排程和 Telegram 是不同的執行緒，所以每個動作都先上鎖。
"""

from __future__ import annotations

import functools
import json
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

from .config import TZ
from .models import Auction, AuctionInfo, Post

SCHEMA = """
CREATE TABLE IF NOT EXISTS posts (
    post_id    TEXT PRIMARY KEY,
    group_id   TEXT NOT NULL,
    created_at TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    text       TEXT,
    url        TEXT,
    images     TEXT
);
CREATE TABLE IF NOT EXISTS auctions (
    post_id          TEXT PRIMARY KEY,
    status           TEXT NOT NULL,   -- notified / followed / skipped / ignored / waiting_time / notify_failed
    end_time         TEXT,
    info_json        TEXT NOT NULL,
    message_id       TEXT,
    calendar_event   TEXT,
    updated_at       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reminders (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id   TEXT NOT NULL,
    remind_at TEXT NOT NULL,
    text      TEXT NOT NULL,
    sent      INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def _locked(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    # ---- 貼文 ----
    @_locked
    def is_seen(self, post_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM posts WHERE post_id = ?", (post_id,)).fetchone() is not None

    @_locked
    def seen_ids(self, group_id: str, limit: int = 300) -> set[str]:
        rows = self.conn.execute(
            "SELECT post_id FROM posts WHERE group_id = ? ORDER BY created_at DESC LIMIT ?", (group_id, limit)
        ).fetchall()
        return {r["post_id"] for r in rows}

    @_locked
    def has_any_post(self, group_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM posts WHERE group_id = ? LIMIT 1", (group_id,)).fetchone() is not None

    @_locked
    def mark_seen(self, post: Post) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO posts VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    post.post_id,
                    post.group_id,
                    post.created_at.isoformat(),
                    _now(),
                    post.text,
                    post.url,
                    json.dumps(post.image_urls),
                ),
            )

    @_locked
    def purge_old(self, now: datetime | None = None, days: int = 7) -> int:
        """隱私：超過 days 天的貼文刪掉內文和照片網址（只留 ID 和時間用來去重），
        也刪掉早就結束的競標紀錄和送過的提醒。now 用 Agent 的時鐘（測試模式是模擬的時間）。"""
        cutoff = ((now or datetime.now(TZ)) - timedelta(days=days)).isoformat()
        with self.conn:
            cur = self.conn.execute(
                "UPDATE posts SET text = NULL, images = NULL WHERE created_at < ? AND text IS NOT NULL", (cutoff,)
            )
            self.conn.execute(
                "DELETE FROM auctions WHERE updated_at < ? AND (end_time IS NULL OR end_time < ?)", (cutoff, cutoff)
            )
            self.conn.execute("DELETE FROM reminders WHERE sent = 1 AND remind_at < ?", (cutoff,))
        return cur.rowcount

    # ---- 競標 ----
    @_locked
    def save_auction(self, auction: Auction, status: str, message_id: str | None = None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO auctions VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    auction.post.post_id,
                    status,
                    auction.end_dt.isoformat() if auction.end_dt else None,
                    auction.info.model_dump_json(),
                    message_id,
                    None,
                    _now(),
                ),
            )

    @_locked
    def update_auction(self, post_id: str, **fields) -> None:
        fields["updated_at"] = _now()
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.conn:
            self.conn.execute(f"UPDATE auctions SET {cols} WHERE post_id = ?", (*fields.values(), post_id))

    @_locked
    def get_auction(self, post_id: str) -> Auction | None:
        row = self.conn.execute(
            "SELECT a.*, p.group_id, p.created_at, p.text, p.url, p.images FROM auctions a JOIN posts p USING (post_id) "
            "WHERE a.post_id = ?",
            (post_id,),
        ).fetchone()
        if row is None:
            return None
        post = Post(
            post_id=row["post_id"],
            group_id=row["group_id"],
            created_at=datetime.fromisoformat(row["created_at"]),
            text=row["text"] or "",
            url=row["url"],
            image_urls=json.loads(row["images"]) if row["images"] else [],
        )
        end_dt = datetime.fromisoformat(row["end_time"]) if row["end_time"] else None
        return Auction(post=post, info=AuctionInfo.model_validate(json.loads(row["info_json"])), end_dt=end_dt)

    @_locked
    def auction_status(self, post_id: str) -> str | None:
        row = self.conn.execute("SELECT status FROM auctions WHERE post_id = ?", (post_id,)).fetchone()
        return row["status"] if row else None

    @_locked
    def auction_ids(self, status: str) -> list[str]:
        rows = self.conn.execute(
            "SELECT a.post_id FROM auctions a JOIN posts p USING (post_id) WHERE a.status = ? ORDER BY p.created_at",
            (status,),
        ).fetchall()
        return [r["post_id"] for r in rows]

    @_locked
    def count_by_status(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) AS n FROM auctions GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    # ---- 行事曆失敗時的 Telegram 提醒（存在資料庫，程式重開也不會不見） ----
    @_locked
    def add_reminder(self, post_id: str, when: datetime, text: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO reminders (post_id, remind_at, text) VALUES (?, ?, ?)", (post_id, when.isoformat(), text)
            )

    @_locked
    def due_reminders(self, now: datetime) -> list[tuple[int, str]]:
        rows = self.conn.execute(
            "SELECT id, text FROM reminders WHERE sent = 0 AND remind_at <= ? ORDER BY remind_at", (now.isoformat(),)
        ).fetchall()
        return [(r["id"], r["text"]) for r in rows]

    @_locked
    def pending_reminders(self) -> list[datetime]:
        rows = self.conn.execute("SELECT remind_at FROM reminders WHERE sent = 0 ORDER BY remind_at").fetchall()
        return [datetime.fromisoformat(r["remind_at"]) for r in rows]

    @_locked
    def mark_reminder_sent(self, reminder_id: int) -> None:
        with self.conn:
            self.conn.execute("UPDATE reminders SET sent = 1 WHERE id = ?", (reminder_id,))

    # ---- 等使用者輸入結標時間 ----
    @_locked
    def set_waiting_time(self, post_id: str | None) -> None:
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO kv VALUES ('waiting_time', ?)", (post_id,))

    @_locked
    def get_waiting_time(self) -> str | None:
        row = self.conn.execute("SELECT value FROM kv WHERE key = 'waiting_time'").fetchone()
        return row["value"] if row and row["value"] else None
