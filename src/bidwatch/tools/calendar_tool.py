"""Tool 3：create_calendar_event —— 把結標時間加進 Google 行事曆，並設定提醒。

- GoogleCalendarTool：正式版，呼叫 Google Calendar API。
- ConsoleCalendar：測試模式，把要建立的事件印在終端機。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]


class CalendarError(Exception):
    pass


def event_body(title: str, start: datetime, url: str, reminder_minutes: list[int]) -> dict:
    """事件從結標時間開始，提醒是「事件開始前 N 分鐘」，也就是結標前 N 分鐘。"""
    return {
        "summary": title,
        "description": f"貼文連結：{url}\n（BidWatch 自動建立）",
        "start": {"dateTime": start.isoformat(), "timeZone": "Asia/Taipei"},
        "end": {"dateTime": (start + timedelta(minutes=15)).isoformat(), "timeZone": "Asia/Taipei"},
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": m} for m in reminder_minutes]},
        "source": {"title": "Facebook 貼文", "url": url},
    }


class GoogleCalendarTool:
    name = "create_calendar_event"

    def __init__(self, token_path: Path, calendar_id: str = "primary"):
        self.token_path = Path(token_path)
        self.calendar_id = calendar_id

    def _service(self):
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        if not self.token_path.exists():
            raise CalendarError("找不到 Google 授權，請先執行 auth-google")
        try:
            creds = Credentials.from_authorized_user_file(str(self.token_path), SCOPES)
        except Exception as e:  # 授權檔壞掉
            raise CalendarError(f"Google 授權檔讀不到，請重新執行 auth-google（{type(e).__name__}）") from e
        if not creds.valid:
            if not (creds.expired and creds.refresh_token):
                raise CalendarError("Google 授權無效，請重新執行 auth-google")
            try:
                creds.refresh(Request())
            except Exception as e:
                raise CalendarError(f"Google 授權過期，請重新執行 auth-google（{type(e).__name__}）") from e
            self.token_path.write_text(creds.to_json(), encoding="utf-8")
        try:
            return build("calendar", "v3", credentials=creds, cache_discovery=False)
        except Exception as e:
            raise CalendarError(f"Google 行事曆連線失敗：{type(e).__name__}") from e

    def create_event(self, title: str, start: datetime, url: str, reminder_minutes: list[int]) -> str:
        service = self._service()
        try:
            event = (
                service.events()
                .insert(calendarId=self.calendar_id, body=event_body(title, start, url, reminder_minutes))
                .execute()
            )
        except Exception as e:  # HttpError、網路錯誤
            raise CalendarError(f"建立事件失敗：{type(e).__name__}") from e
        return event["id"]


def authorize_google(client_secret_path: Path, token_path: Path) -> None:
    """第一次使用：開瀏覽器授權 Google 行事曆，存下 token（在自己的電腦執行）。"""
    from google_auth_oauthlib.flow import InstalledAppFlow

    if not client_secret_path.exists():
        raise SystemExit(f"找不到 {client_secret_path}，請先從 Google Cloud 下載 OAuth 用戶端 JSON 放到這裡")
    flow = InstalledAppFlow.from_client_secrets_file(str(client_secret_path), SCOPES)
    creds = flow.run_local_server(port=0)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    print(f"已存下 Google 授權：{token_path}")


class ConsoleCalendar:
    """測試模式：把要建立的事件印出來。fail=True 可以模擬行事曆壞掉。"""

    name = "create_calendar_event（測試模式）"

    def __init__(self, fail: bool = False):
        self.fail = fail
        self.events: list[dict] = []

    def create_event(self, title: str, start: datetime, url: str, reminder_minutes: list[int]) -> str:
        if self.fail:
            raise CalendarError("（測試）模擬行事曆連線失敗")
        body = event_body(title, start, url, reminder_minutes)
        self.events.append(body)
        reminders = "、".join(f"{m} 分鐘" for m in reminder_minutes)
        print(f"  📅 行事曆（測試模式）：{title}｜{start:%Y-%m-%d %H:%M}｜提醒：結標前 {reminders}", flush=True)
        return f"test-event-{len(self.events)}"
