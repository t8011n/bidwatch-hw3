"""測試：Telegram Tool 送出的請求格式、錯誤重試，以及按鈕的處理（用假的 HTTP，不連網路）。"""

import json
from datetime import datetime

import httpx
import pytest

from bidwatch.config import TZ
from bidwatch.models import Auction, AuctionInfo, Post
from bidwatch.telegram_bot import TelegramBot
from bidwatch.tools import notify_tool
from bidwatch.tools.notify_tool import NotifyError, TelegramNotifier


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(notify_tool.time, "sleep", lambda s: None)


def make_notifier(handler):
    return TelegramNotifier("TOKEN", "123", client=httpx.Client(transport=httpx.MockTransport(handler)))


def auction(images):
    post = Post("555", "g", datetime(2026, 10, 20, 21, 0, tzinfo=TZ), "#競標", "https://fb.example/posts/555/", images)
    info = AuctionInfo(is_auction=True, is_active=True, end_time="2026-10-25 22:00", end_time_certain=True,
                       has_buy_now=True, buy_now_price=150)
    return Auction(post, info, datetime(2026, 10, 25, 22, 0, tzinfo=TZ))


def test_send_auction_uploads_photos_then_message_with_buttons():
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        if request.url.host == "scontent.example":
            return httpx.Response(200, content=b"jpg-bytes")
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    images = [f"https://scontent.example/{i}.jpg" for i in range(12)]
    message_id = make_notifier(handler).send_auction(auction(images))
    assert message_id == 42
    api_calls = [c for c in calls if c.url.host == "api.telegram.org"]
    assert [c.url.path.rsplit("/", 1)[-1] for c in api_calls] == ["sendMediaGroup", "sendMessage"]
    assert sum(1 for c in calls if c.url.host == "scontent.example") == 10  # 最多 10 張
    body = json.loads(api_calls[1].content)
    assert body["text"].startswith("⚡ 有直購：$150")
    assert "共 12 張照片" in body["text"]
    assert body["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "follow:555"


def test_photo_download_failure_still_sends_message():
    def handler(request: httpx.Request):
        if request.url.host == "scontent.example":
            return httpx.Response(403)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}})

    calls_text = []
    notifier = make_notifier(handler)
    original = notifier.send_text
    notifier.send_text = lambda text, buttons=None: calls_text.append(text) or original(text, buttons)
    assert notifier.send_auction(auction(["https://scontent.example/a.jpg"])) == 7
    assert "照片傳送失敗" in calls_text[0]


def test_retry_after_429_then_success():
    responses = [
        httpx.Response(429, json={"ok": False, "description": "Too Many Requests", "parameters": {"retry_after": 1}}),
        httpx.Response(200, json={"ok": True, "result": {"message_id": 9}}),
    ]
    notifier = make_notifier(lambda request: responses.pop(0))
    assert notifier.send_text("hi") == 9


def test_bad_request_is_not_retried():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})

    with pytest.raises(NotifyError, match="chat not found"):
        make_notifier(handler).send_text("hi")
    assert len(calls) == 1


class FakeAgent:
    def __init__(self):
        self.calls = []

    def handle_follow(self, pid):
        self.calls.append(("follow", pid))
        return "✅ 已加入行事曆"

    def handle_skip(self, pid):
        self.calls.append(("skip", pid))
        return "好的，這篇略過"

    def handle_text(self, text):
        self.calls.append(("text", text))
        return None

    def status_text(self):
        return "BidWatch 運作中"


class FakeNotifier:
    def __init__(self):
        self.sent = []

    def answer_callback(self, cid, text=""):
        pass

    def remove_buttons(self, mid):
        self.sent.append(("remove", mid))

    def send_text(self, text, buttons=None):
        self.sent.append(("text", text))


def test_bot_routes_buttons_and_ignores_other_chats():
    agent, notifier = FakeAgent(), FakeNotifier()
    bot = TelegramBot(notifier, agent, "123")
    bot.handle({"callback_query": {"id": "c1", "data": "follow:555", "message": {"message_id": 42, "chat": {"id": 123}}}})
    bot.handle({"callback_query": {"id": "c2", "data": "skip:556", "message": {"message_id": 43, "chat": {"id": 999}}}})
    bot.handle({"message": {"chat": {"id": 123}, "text": "/status"}})
    bot.handle({"message": {"chat": {"id": 123}, "text": "隨便說說"}})
    assert agent.calls == [("follow", "555"), ("text", "隨便說說")]  # 999 是別人的聊天室，不理
    assert ("remove", 42) in notifier.sent
    assert ("text", "BidWatch 運作中") in notifier.sent
