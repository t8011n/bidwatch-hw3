"""讀取設定。所有設定都放在環境變數或 .env 檔，程式碼裡不寫任何金鑰。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Taipei")


def _int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value else default


def _list(name: str, default: str = "") -> list[str]:
    raw = os.getenv(name, default)
    return [x.strip() for x in raw.split(",") if x.strip()]


DEFAULT_LLM_URL = "http://localhost:11434/v1"  # 本機的 Ollama
DEFAULT_LLM_MODEL = "qwen3:4b-instruct"  # 開源模型 Qwen3-4B-Instruct-2507


@dataclass
class Config:
    # LLM：用 Ollama 在自己電腦跑開源模型
    llm_base_url: str = DEFAULT_LLM_URL
    llm_model: str = DEFAULT_LLM_MODEL
    llm_api_key: str = "ollama"  # Ollama 不需要金鑰，隨便填都可以
    # 作業 3：結標時間自我檢查。off＝不檢查、risky＝時間寫法容易出錯才檢查、always＝每篇都檢查
    reflection: str = "risky"

    # Telegram
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None

    # Facebook
    fb_group_ids: list[str] = field(default_factory=list)
    max_scrolls: int = 6
    headless: bool = True
    first_run_hours: int = 6  # 第一次執行時，只處理最近幾小時的貼文，避免一次通知太多

    # Google 行事曆
    google_calendar_id: str = "primary"
    reminder_minutes: list[int] = field(default_factory=lambda: [30, 5])

    # 排程：晚上尖峰時段看得比較勤（直購常常很快被搶）
    peak_hours: str = "19-23"
    peak_interval_min: int = 5
    normal_interval_min: int = 15

    # 檔案位置（資料庫、登入狀態、授權都放在 state/，用 Podman volume 保存）
    state_dir: Path = Path("state")

    @property
    def db_path(self) -> Path:
        return self.state_dir / "bidwatch.db"

    @property
    def fb_state_path(self) -> Path:
        return self.state_dir / "fb_state.json"

    @property
    def google_token_path(self) -> Path:
        return self.state_dir / "google_token.json"

    @property
    def google_client_secret_path(self) -> Path:
        return self.state_dir / "google_client_secret.json"

    @property
    def llm_cache_path(self) -> Path:
        return self.state_dir / "llm_cache.json"

    @property
    def log_dir(self) -> Path:
        return self.state_dir / "logs"


def load_config(env_file: str | None = ".env") -> Config:
    """從 .env 和環境變數讀設定。"""
    if env_file and Path(env_file).exists():
        from dotenv import load_dotenv

        load_dotenv(env_file, override=False)

    reminders = [int(x) for x in _list("REMINDER_MINUTES", "30,5")]
    return Config(
        llm_base_url=os.getenv("LLM_BASE_URL") or DEFAULT_LLM_URL,
        llm_model=os.getenv("LLM_MODEL") or DEFAULT_LLM_MODEL,
        llm_api_key=os.getenv("LLM_API_KEY") or "ollama",
        reflection=(os.getenv("REFLECTION") or "risky").strip().lower(),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN") or None,
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID") or None,
        fb_group_ids=_list("FB_GROUP_IDS"),
        max_scrolls=_int("MAX_SCROLLS", 6),
        headless=os.getenv("HEADLESS", "1") != "0",
        first_run_hours=_int("FIRST_RUN_HOURS", 6),
        google_calendar_id=os.getenv("GOOGLE_CALENDAR_ID", "primary"),
        reminder_minutes=reminders,
        peak_hours=os.getenv("PEAK_HOURS", "19-23"),
        peak_interval_min=_int("PEAK_INTERVAL_MIN", 5),
        normal_interval_min=_int("NORMAL_INTERVAL_MIN", 15),
        state_dir=Path(os.getenv("STATE_DIR", "state")),
    )
