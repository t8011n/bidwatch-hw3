"""接收 Telegram 的按鈕和訊息（long polling，不需要對外公開的網址）。"""

from __future__ import annotations

import threading
import time

from .tools.notify_tool import TelegramNotifier

HELP = "我是 BidWatch 🐝\n看到新的競標會通知你，按「⭐ 關注」就會幫你加進行事曆。\n/status 看目前狀態"


class TelegramBot:
    def __init__(self, notifier: TelegramNotifier, agent, chat_id: str):
        self.notifier = notifier
        self.agent = agent
        self.chat_id = str(chat_id)

    def run_forever(self, stop: threading.Event) -> None:
        offset = None
        while not stop.is_set():
            try:
                updates = self.notifier.get_updates(offset)
            except Exception as e:  # 網路斷掉就等一下再試
                print(f"[Telegram] 收訊息失敗：{e}，5 秒後重試", flush=True)
                time.sleep(5)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    self.handle(update)
                except Exception as e:  # 一則訊息出錯不影響其他訊息
                    print(f"[Telegram] 處理訊息失敗：{e}", flush=True)

    def handle(self, update: dict) -> None:
        if "callback_query" in update:
            cq = update["callback_query"]
            message = cq.get("message", {})
            if str(message.get("chat", {}).get("id")) != self.chat_id:
                return  # 只回應自己設定的聊天室
            action, _, post_id = cq.get("data", "").partition(":")
            self.notifier.answer_callback(cq["id"], "收到")
            if action == "follow":
                reply = self.agent.handle_follow(post_id)
            elif action == "skip":
                reply = self.agent.handle_skip(post_id)
            else:
                return
            self.notifier.remove_buttons(message.get("message_id"))  # 避免重複按
            self.notifier.send_text(reply)
        elif "message" in update:
            msg = update["message"]
            if str(msg.get("chat", {}).get("id")) != self.chat_id:
                return
            text = (msg.get("text") or "").strip()
            if text.startswith("/status"):
                self.notifier.send_text(self.agent.status_text())
            elif text.startswith("/"):
                self.notifier.send_text(HELP)
            else:
                self.notifier.send_text(self.agent.handle_text(text) or HELP)
