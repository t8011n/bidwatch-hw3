"""資料結構：貼文、LLM 抓出來的競標資訊、整理好的競標。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from pydantic import BaseModel, Field, model_validator


@dataclass
class Post:
    """從社團抓到的一篇貼文。"""

    post_id: str
    group_id: str
    created_at: datetime  # 發文時間（台灣時間）
    text: str
    url: str
    image_urls: list[str] = field(default_factory=list)


class AuctionInfo(BaseModel):
    """LLM 從貼文抓出來的資訊。LLM 必須照這個格式回傳 JSON。"""

    is_auction: bool = Field(description="這篇是不是競標貼文")
    is_active: bool = Field(description="競標是不是還在進行（寫了已結標、流標就是 false）")
    end_time: str | None = Field(default=None, description="結標時間，格式 YYYY-MM-DD HH:MM；文字裡沒寫就 null")
    end_time_certain: bool = Field(default=False, description="結標時間是不是清楚寫在文字裡")
    item_summary: str | None = Field(default=None, description="商品名稱；貼文沒寫就 null")
    start_price: int | None = None
    increment: int | None = None
    has_buy_now: bool | None = Field(default=None, description="有沒有直購價；貼文沒提到就 null")
    buy_now_price: int | None = None
    buy_now_note: str | None = Field(default=None, description="例如「直購價在留言區」")
    extension_rule: bool = Field(default=False, description="有沒有防尾刀／延長規則")
    may_end_early: bool = Field(default=False, description="賣家有沒有說可能提早結束")

    @model_validator(mode="before")
    @classmethod
    def _fill_nulls(cls, data):
        # 實測：開源小模型不確定時，常在 true/false 欄位填 null（例如心得文的 is_active）
        if isinstance(data, dict):
            data = dict(data)
            for key in ("end_time_certain", "extension_rule", "may_end_early"):
                if data.get(key) is None:
                    data[key] = False  # 沒寫就當作沒有
            if data.get("is_active") is None and data.get("is_auction") is not None:
                data["is_active"] = bool(data["is_auction"])  # 不是競標 → false；是競標又沒寫結束 → 還在進行
        return data


@dataclass
class Auction:
    """通過規則檢查、要通知使用者的競標。"""

    post: Post
    info: AuctionInfo
    end_dt: datetime | None  # 檢查過的結標時間；不確定就是 None
    warnings: list[str] = field(default_factory=list)
