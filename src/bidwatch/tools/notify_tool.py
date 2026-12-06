"""Tool 2：send_notification —— 用 Telegram 傳競標通知（附照片和按鈕）。

- TelegramNotifier：正式版，呼叫 Telegram Bot API。
- ConsoleNotifier：測試模式，把通知印在終端機。
"""

from __future__ import annotations

import json
import time

import httpx

from ..models import Auction

WEEKDAYS = "一二三四五六日"
API = "https://api.telegram.org/bot{token}/{method}"


class NotifyError(Exception):
    pass


def fmt_dt(dt) -> str:
    return f"{dt.month}/{dt.day}（{WEEKDAYS[dt.weekday()]}）{dt:%H:%M}"


def format_auction_message(a: Auction) -> str:
    """通知內容：直購放第一行，接著是結標時間（最重要），最後附連結。"""
    info = a.info
    lines = []
    if info.has_buy_now:
        if info.buy_now_price:
            lines.append(f"⚡ 有直購：${info.buy_now_price:,}")
        else:
            lines.append(f"⚡ 有直購價（{info.buy_now_note or '金額請看貼文'}）")
    lines.append(f"🔔 新競標：{info.item_summary or '見圖片'}")
    if a.end_dt:
        lines.append(f"⏰ 結標：{fmt_dt(a.end_dt)}")
    else:
        lines.append("⚠️ 結標時間不明確，按「關注」後可以自己輸入")
    prices = []
    if info.start_price:
        prices.append(f"起標 {info.start_price}")
    if info.increment:
        prices.append(f"每標 {info.increment}")
    if prices:
        lines.append("・".join(prices))
    if info.extension_rule:
        lines.append("🔁 有防尾刀，結標時間可能延長")
    if info.may_end_early:
        lines.append("⚠️ 賣家說可能提早結束")
    lines.append(a.post.url)
    return "\n".join(lines)


def follow_buttons(post_id: str) -> list[list[dict]]:
    return [[{"text": "⭐ 關注", "callback_data": f"follow:{post_id}"}, {"text": "略過", "callback_data": f"skip:{post_id}"}]]


class TelegramNotifier:
    name = "send_notification"

    def __init__(self, token: str, chat_id: str, client: httpx.Client | None = None, max_photos: int = 10):
        self.token = token
        self.chat_id = chat_id
        self.http = client or httpx.Client(timeout=40)
        self.max_photos = max_photos  # Telegram 一次最多傳 10 張

    def _call(self, method: str, retries: int = 3, **kwargs) -> dict:
        last = ""
        for attempt in range(retries):
            try:
                r = self.http.post(API.format(token=self.token, method=method), **kwargs)
                data = r.json()
                if data.get("ok"):
                    return data["result"]
                last = data.get("description", f"HTTP {r.status_code}")
                if r.status_code == 429:  # 傳太快，照 Telegram 說的時間等一下
                    time.sleep(data.get("parameters", {}).get("retry_after", 3))
                    continue
                if 400 <= r.status_code < 500:
                    break  # 參數錯誤，重試也沒用
            except (httpx.HTTPError, ValueError) as e:
                last = f"{type(e).__name__}: {e}"
            time.sleep(2 * (attempt + 1))
        raise NotifyError(f"{method} 失敗：{last}")

    def send_text(self, text: str, buttons: list | None = None) -> int:
        payload: dict = {"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        return self._call("sendMessage", json=payload)["message_id"]

    def send_photos(self, urls: list[str]) -> None:
        """先把照片下載下來再上傳（FB 的照片網址有時效）。"""
        files, media = {}, []
        for i, url in enumerate(urls[: self.max_photos]):
            try:
                r = self.http.get(url, timeout=20)
                r.raise_for_status()
            except httpx.HTTPError:
                continue
            files[f"p{i}"] = (f"p{i}.jpg", r.content, "image/jpeg")
            media.append({"type": "photo", "media": f"attach://p{i}"})
        if not media:
            raise NotifyError("照片都下載失敗")
        if len(media) == 1:
            name, content, mime = next(iter(files.values()))
            self._call("sendPhoto", data={"chat_id": self.chat_id}, files={"photo": (name, content, mime)})
        else:
            self._call("sendMediaGroup", data={"chat_id": self.chat_id, "media": json.dumps(media)}, files=files)

    def send_auction(self, a: Auction) -> int:
        note = ""
        if a.post.image_urls:
            try:
                self.send_photos(a.post.image_urls)
            except NotifyError:
                note = "\n（照片傳送失敗，請點連結看）"
            if len(a.post.image_urls) > self.max_photos:
                note += f"\n（共 {len(a.post.image_urls)} 張照片，這裡只附前 {self.max_photos} 張）"
        return self.send_text(format_auction_message(a) + note, follow_buttons(a.post.post_id))

    def remove_buttons(self, message_id: int) -> None:
        try:
            self._call("editMessageReplyMarkup", retries=1, json={"chat_id": self.chat_id, "message_id": message_id})
        except NotifyError:
            pass  # 拿不掉按鈕不影響功能

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self._call("answerCallbackQuery", retries=1, json={"callback_query_id": callback_id, "text": text})
        except NotifyError:
            pass

    def get_updates(self, offset: int | None, timeout: int = 30) -> list[dict]:
        payload = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        r = self.http.post(API.format(token=self.token, method="getUpdates"), json=payload, timeout=timeout + 10)
        data = r.json()
        if not data.get("ok"):
            raise NotifyError(data.get("description", "getUpdates 失敗"))
        return data["result"]


class ConsoleNotifier:
    """測試模式：把通知印在終端機。"""

    name = "send_notification（測試模式）"

    def __init__(self):
        self.sent: list[str] = []

    def _box(self, text: str, footer: str = "") -> None:
        print("  ┌─ Telegram 通知（測試模式）")
        for line in text.splitlines():
            print(f"  │ {line}")
        if footer:
            print(f"  │ {footer}")
        print("  └─────────────", flush=True)

    def send_auction(self, a: Auction) -> int:
        text = format_auction_message(a)
        photos = f"[附 {min(len(a.post.image_urls), 10)} 張照片] " if a.post.image_urls else ""
        self._box(text, f"{photos}[⭐ 關注] [略過]")
        self.sent.append(text)
        return len(self.sent)

    def send_text(self, text: str, buttons: list | None = None) -> int:
        self._box(text)
        self.sent.append(text)
        return len(self.sent)

    def remove_buttons(self, message_id: int) -> None:
        pass
