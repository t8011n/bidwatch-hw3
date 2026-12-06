"""LLM 擷取模組：把一篇貼文的文字交給 LLM，請它回傳固定格式的 JSON。

為什麼要用 LLM：賣家寫時間的方式五花八門（「10/24早上8:00結標」「明晚十點」
「週日晚上截止」），還有「無直購價」這種否定句，用關鍵字比對很容易判斷錯。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from .models import AuctionInfo, Post

WEEKDAYS = "一二三四五六日"

SYSTEM_PROMPT = (
    "你是幫忙看 Facebook 交易社團競標貼文的小幫手。"
    "只能根據貼文的文字回答，文字裡沒寫的資訊不要自己猜。只輸出一個 JSON 物件，不要有其他文字。"
)

USER_TEMPLATE = """發文時間：{posted}（星期{weekday}），台灣時間。

貼文內容：
\"\"\"
{text}
\"\"\"

請判斷並輸出 JSON，欄位如下：
- is_auction：這篇是不是賣家開的競標。心得文、推文、徵求文、只是提到「競標」兩個字，都是 false。
- is_active：競標是不是還在進行。寫了「已結標」「流標」「競標結束」就是 false。
- end_time：結標時間，格式 "YYYY-MM-DD HH:MM"。沒寫年份就用發文的年份；「明晚」「週日」這種要從發文時間推算；文字裡完全沒寫結標時間就填 null。
- end_time_certain：能確定結標的日期和時間就填 true（「明晚十點」「週日晚上九點」這種能從發文時間推算的也算）；只寫「週末」「近期」或文字裡沒寫時間就填 false。
- item_summary：商品名稱（簡短）。如果只寫「圖一」「圖二」或沒寫名稱，就填 null。
- start_price：起標價（數字），沒寫就 null。
- increment：每標加價（數字），沒寫就 null。
- has_buy_now：有直購價就 true；寫「無直購價」「沒有直購」就 false；完全沒提到就 null。
- buy_now_price：直購價（數字），沒寫金額就 null。
- buy_now_note：直購的補充說明，例如「直購價在留言區」，沒有就 null。
- extension_rule：有沒有防尾刀或「有人出價就延長」的規則（true 或 false）。
- may_end_early：賣家有沒有說可能提早結束（true 或 false）。

規則：
- 一篇有好幾個結標時間時，填最早的那個。
- 「晚上 8 點」要換成 20:00。

範例：發文時間 2026-10-20 21:08（星期二），內容「#競標 圖一起標500 每標100 圖一沒有直購價 10/24早上8:00結標 最後5分鐘有人喊就延長5分鐘」
輸出：{{"is_auction": true, "is_active": true, "end_time": "2026-10-24 08:00", "end_time_certain": true, "item_summary": null, "start_price": 500, "increment": 100, "has_buy_now": false, "buy_now_price": null, "buy_now_note": null, "extension_rule": true, "may_end_early": false}}
"""

RETRY_MESSAGE = "剛剛的 JSON 格式不對，請照欄位說明重新只輸出 JSON。"


class ExtractionError(Exception):
    """LLM 連不上，或回傳的格式一直不對。"""


def build_prompt(post: Post) -> str:
    return USER_TEMPLATE.format(
        posted=post.created_at.strftime("%Y-%m-%d %H:%M"),
        weekday=WEEKDAYS[post.created_at.weekday()],
        text=post.text.strip(),
    )


_THINK = re.compile(r"<think>.*?</think>", re.S)


def parse_json_object(text: str) -> dict:
    """從模型的回應取出第一個 JSON 物件。小模型有時會多包 ```json，或在前後多講一句話。"""
    text = _THINK.sub("", text or "")
    start = text.find("{")
    if start < 0:
        raise ValueError("回應裡沒有 JSON")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    if not isinstance(obj, dict):
        raise ValueError("回應的 JSON 不是物件")
    return obj


@dataclass
class CallRecord:
    """一次 LLM 呼叫的紀錄，用來算呼叫次數和花的時間。"""

    kind: str  # extract（第一次擷取）或 reflect（作業 3 的自我檢查）
    seconds: float  # 花的時間；用快取時是當初實際呼叫花的時間
    requests: int  # 送了幾次請求（格式錯誤重問一次就是 2）
    cached: bool
    ok: bool = True


class LLMCache:
    """把 LLM 的回應和花的時間存起來。
    同一篇貼文不用重複問；沒有裝模型的人（例如助教）也能用存好的回應重跑測試。
    fresh=True：檔案裡原本存的回應都不用，每個問題重新問一次模型（新的結果還是會存進去）。"""

    def __init__(self, path: Path | None, fresh: bool = False):
        self.path = path
        self.fresh = fresh
        self.new_keys: set[str] = set()  # 這次執行才問到的
        self.data: dict[str, Any] = {}
        if path and path.exists():
            self.data = json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def key(model: str, prompt: str, system: str = SYSTEM_PROMPT) -> str:
        return hashlib.sha256(f"{model}\n{system}\n{prompt}".encode()).hexdigest()

    def get(self, key: str) -> dict | None:
        if self.fresh and key not in self.new_keys:
            return None
        value = self.data.get(key)
        if isinstance(value, str):  # 舊格式只有答案
            return {"answer": json.loads(value), "seconds": 0.0, "requests": 1}
        return value

    def put(self, key: str, answer: dict, seconds: float, requests: int) -> None:
        self.data[key] = {"answer": answer, "seconds": round(seconds, 2), "requests": requests}
        self.new_keys.add(key)
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")


class LLMExtractor:
    def __init__(
        self,
        client: Any | None,
        model: str,
        cache: LLMCache | None = None,
        retries: int = 1,
        temperature: float = 0.0,
        seed: int = 42,
    ):
        self.client = client  # LocalLLM；測試時可以換成假的
        self.model = model
        self.cache = cache or LLMCache(None)
        self.retries = retries
        self.temperature = temperature
        self.seed = seed
        self.records: list[CallRecord] = []

    @property
    def llm_calls(self) -> int:
        """真的送到模型的請求數（用快取的不算）。"""
        return sum(r.requests for r in self.records if not r.cached)

    @property
    def cache_hits(self) -> int:
        return sum(1 for r in self.records if r.cached)

    def extract(self, post: Post) -> AuctionInfo:
        return self.ask(SYSTEM_PROMPT, build_prompt(post), AuctionInfo, kind="extract")

    def ask(self, system: str, prompt: str, schema: type[BaseModel], kind: str = "extract") -> Any:
        """問 LLM 一次，回傳檢查過格式的結果。先查快取；格式錯就請它重寫，網路錯就等一下再試。"""
        key = LLMCache.key(self.model, prompt, system)
        cached = self.cache.get(key)
        if cached is not None:
            self.records.append(CallRecord(kind, cached["seconds"], cached["requests"], cached=True))
            return schema.model_validate(cached["answer"])
        if self.client is None:
            raise ExtractionError("沒有連到 LLM，而且快取裡沒有這篇的結果")

        messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
        last_error = ""
        start = time.perf_counter()
        for attempt in range(1, self.retries + 2):
            content = ""
            try:
                content = self.client.chat(self.model, messages, temperature=self.temperature, seed=self.seed)
                result = schema.model_validate(parse_json_object(content))
            except ValueError as e:
                # 格式不對（不是 JSON 或欄位不對）：把錯誤告訴 LLM，請它重新輸出一次
                last_error = (
                    f"格式錯誤：{e.errors()[0]['loc']}" if isinstance(e, ValidationError) else f"格式錯誤：{e}"
                )
                messages += [{"role": "assistant", "content": content}, {"role": "user", "content": RETRY_MESSAGE}]
                continue
            except Exception as e:  # 連不上 server、逾時
                last_error = f"{type(e).__name__}: {e}"
                time.sleep(2 * attempt)
                continue
            seconds = time.perf_counter() - start
            self.records.append(CallRecord(kind, seconds, attempt, cached=False))
            self.cache.put(key, result.model_dump(), seconds, attempt)
            return result
        self.records.append(CallRecord(kind, time.perf_counter() - start, self.retries + 1, cached=False, ok=False))
        raise ExtractionError(last_error)
