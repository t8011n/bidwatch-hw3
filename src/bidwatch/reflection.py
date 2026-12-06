"""作業 3 加入：結標時間自我檢查（Self-Reflection）。

作業 2 換成開源模型（qwen3:4b-instruct）之後，發現它最常錯在結標時間：
「明晚十點」算成 20:00、「24:00」不會換成隔天、改期的貼文抓到舊的時間……
時間錯了，行事曆提醒就會錯，所以加一個「請 LLM 對照原文再檢查一次」的步驟：

1. 先用規則找出「時間寫法容易出錯」的貼文（相對日期、中文數字、晚上幾點、好幾個時間、改期……），
   以及第一次答案看起來怪怪的（星期對不上、原文沒有幾點卻說確定）
2. 只把這些貼文交給 LLM 再檢查一次：給它原文、第一次的答案、程式算好的日曆和換算規則，
   請它先照抄原文寫時間的那一句、再推算，最後才給結標時間（先寫推算過程，答案比較不會亂跳）
3. 程式比對：重新推算的時間和第一次不一樣、而且格式正確 → 改用新的；一樣或格式不對 → 保留第一次的答案
4. 每篇最多只檢查一次，不會一直重來

REFLECTION 設定：off（不檢查，等於作業 2）、risky（有風險才檢查，預設）、always（每篇都檢查）
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from pydantic import BaseModel

from .extractor import WEEKDAYS, ExtractionError, LLMExtractor
from .guardrails import MAX_DAYS, parse_end_time
from .models import AuctionInfo, Post

MODES = ("off", "risky", "always")

# 規則一：貼文的寫法本身就容易算錯
TEXT_RISKS = [
    ("用了相對日期", re.compile(r"今[天日晚夜]|明[天日晚早]|後天|[週周][一二三四五六日天末]|星期[一二三四五六日天]|禮拜[一二三四五六日天]")),
    ("時間用中文數字", re.compile(r"[一二三四五六七八九十]+\s*點")),
    ("晚上／下午的時間要換成 24 小時制", re.compile(r"(下午|傍晚|晚上|晚間)\s*([1-9]|1[01])(?!\d)\s*[點:：]")),
    ("有跨日的寫法", re.compile(r"24\s*[:：]\s*00|凌晨|半夜|午夜")),
    ("結標時間有改過", re.compile(r"改到|改成|改為|延到|延後|延期|延至|順延|更改|提前")),
]
DATE = re.compile(r"(?<!\d)(1[0-2]|0?[1-9])\s*[/月]\s*(3[01]|[12]\d|0?[1-9])(?!\d)")  # 10/24、10月24
CLOCK = re.compile(r"(?<!\d)([01]?\d|2[0-4])\s*[:：]\s*([0-5]\d)(?!\d)")  # 22:00、22：00
HOUR_WORD = re.compile(r"[0-9一二三四五六七八九十]+\s*點")
DATE_WITH_WEEKDAY = re.compile(r"(\d{1,2})\s*/\s*(\d{1,2})\s*[（(]\s*([一二三四五六日])\s*[）)]")


def risk_reasons(post: Post, info: AuctionInfo) -> list[str]:
    """回傳這篇需要再檢查的原因；空的代表時間寫法單純、第一次的答案也沒有怪怪的。"""
    text = post.text
    reasons = [name for name, pattern in TEXT_RISKS if pattern.search(text)]
    dates = {(int(m), int(d)) for m, d in DATE.findall(text)}
    clocks = {(int(h), int(m)) for h, m in CLOCK.findall(text)}
    if len(dates) >= 2 or len(clocks) >= 2:
        reasons.append("一篇有好幾個日期或時間")

    # 規則二：第一次的答案看起來怪怪的
    end = parse_end_time(info.end_time)
    if info.end_time_certain:
        if not (CLOCK.search(text) or HOUR_WORD.search(text)):
            reasons.append("原文找不到幾點，答案卻說時間確定")
        if end is None:
            reasons.append("答案的時間格式不對")
        elif not (post.created_at < end <= post.created_at + timedelta(days=MAX_DAYS)):
            reasons.append("答案的時間不合理")
    if end is not None:
        for month, day, weekday in DATE_WITH_WEEKDAY.findall(text):
            if (int(month), int(day)) == (end.month, end.day) and WEEKDAYS[end.weekday()] != weekday:
                reasons.append("答案的星期和原文對不上")
    return reasons


REFLECT_SYSTEM = (
    "你是細心的檢查員，負責檢查另一個小幫手從競標貼文抓出來的結標時間。"
    "只能根據貼文的文字判斷，文字裡沒寫的不要自己猜。只輸出一個 JSON 物件，不要有其他文字。"
)

REFLECT_TEMPLATE = """發文時間：{posted}（星期{weekday}），台灣時間。

從發文當天開始的日曆（推算「明天」「週六」這種日期時直接對照）：
{calendar}

貼文內容：
\"\"\"
{text}
\"\"\"

第一次抓到的結標時間：end_time = {end_time}，end_time_certain = {certain}
{focus}
請照順序重新確認結標時間，填這幾個欄位：
1. quote：從原文照抄寫結標時間的那一句；原文沒寫結標時間（例如寫在圖片上）就填 null。
2. reasoning：用一兩句話推算。日期：「今天、明天、後天、週幾」直接對照上面的日曆，找出是哪一天；時間：換成 24 小時制。
3. end_time：推算出來的結標時間，格式 "YYYY-MM-DD HH:MM"；只寫「週末」或只寫「某天晚上」、沒寫幾點，就填 null。
4. end_time_certain：日期和幾點都確定就 true，否則 false。

換算規則：
- 中文數字：一＝1、二＝2、三＝3、四＝4、五＝5、六＝6、七＝7、八＝8、九＝9、十＝10、十一＝11、十二＝12；「點半」是 30 分。
- 下午、晚上的 1～11 點要加 12：1 點＝13:00、2 點＝14:00、3 點＝15:00、4 點＝16:00、5 點＝17:00、6 點＝18:00、7 點＝19:00、8 點＝20:00、9 點＝21:00、10 點＝22:00、11 點＝23:00。
- 「24:00」或「晚上 12 點」是隔天的 00:00。
- 有好幾個時間：賣家改期或延後，用改過的時間；不同商品不同時間，用最早的；防尾刀延長的時間不算。

只輸出 JSON：{{"quote": "原文那一句" 或 null, "reasoning": "推算過程", "end_time": "YYYY-MM-DD HH:MM" 或 null, "end_time_certain": true 或 false}}
"""


def build_calendar(start: datetime, days: int = 14) -> str:
    names = {0: "今天（發文當天）", 1: "明天", 2: "後天"}
    lines = []
    for i in range(days):
        d = start + timedelta(days=i)
        lines.append(f"{d:%m/%d}（{WEEKDAYS[d.weekday()]}）" + (f"＝{names[i]}" if i in names else ""))
    return "\n".join(lines)


def build_reflect_prompt(post: Post, info: AuctionInfo, reasons: list[str]) -> str:
    focus = f"\n這篇要特別注意：{'、'.join(reasons)}\n" if reasons else ""
    return REFLECT_TEMPLATE.format(
        posted=post.created_at.strftime("%Y-%m-%d %H:%M"),
        weekday=WEEKDAYS[post.created_at.weekday()],
        calendar=build_calendar(post.created_at),
        text=post.text.strip(),
        end_time=f'"{info.end_time}"' if info.end_time else "null",
        certain="true" if info.end_time_certain else "false",
        focus=focus,
    )


class ReflectionAnswer(BaseModel):
    """LLM 自我檢查的回答：先抄原文、再推算，最後才是結標時間。"""

    quote: str | None = None
    reasoning: str | None = None
    end_time: str | None = None
    end_time_certain: bool | None = False


def _show_time(end_time: str | None, certain: bool) -> str:
    if not end_time:
        return "沒寫"
    return end_time + ("" if certain else "（不明確）")


@dataclass
class Review:
    """一篇貼文自我檢查的結果（給執行追蹤和實驗報告用）。"""

    reasons: list[str] = field(default_factory=list)  # 為什麼要檢查
    checked: bool = False  # 有沒有真的請 LLM 檢查
    skip_reason: str = ""  # 沒檢查的原因
    ok: bool | None = None  # 重新推算的時間和第一次一不一樣
    reasoning: str | None = None  # LLM 的推算過程
    problem: str | None = None  # 檢查結果不能用的原因
    changed: bool = False  # 有沒有改掉第一次的答案
    before: str = ""
    after: str = ""
    error: str = ""  # 檢查失敗（連不上、格式錯）→ 保留第一次的答案

    def describe(self) -> str:
        if self.error:
            return f"自我檢查失敗（{self.error}）→ 保留第一次的答案"
        why = f"（{self.reasoning}）" if self.reasoning else ""
        if self.changed:
            return f"自我檢查{why} → 結標時間 {self.before} 改成 {self.after}"
        if self.problem:
            return f"自我檢查的結果不能用：{self.problem} → 保留第一次的答案"
        return f"自我檢查{why} → 結標時間 {self.before} 沒問題"


class Reflector:
    def __init__(self, extractor: LLMExtractor, mode: str = "risky"):
        if mode not in MODES:
            raise ValueError(f"REFLECTION 只能是 {'、'.join(MODES)}")
        self.extractor = extractor  # 共用同一個 LLM、快取和呼叫紀錄
        self.mode = mode

    def plan(self, post: Post, info: AuctionInfo) -> Review:
        """決定要不要檢查（不會呼叫 LLM）。"""
        if self.mode == "off":
            return Review(skip_reason="沒有開自我檢查")
        if not (info.is_auction and info.is_active):
            return Review(skip_reason="不是進行中的競標，不需要結標時間")
        reasons = risk_reasons(post, info)
        if self.mode == "risky" and not reasons:
            return Review(skip_reason="時間寫法單純")
        return Review(reasons=reasons, checked=True)

    def check(self, post: Post, info: AuctionInfo, review: Review) -> tuple[AuctionInfo, Review]:
        """請 LLM 對照原文檢查一次；只改結標時間，其他欄位不動。"""
        review.before = _show_time(info.end_time, info.end_time_certain)
        prompt = build_reflect_prompt(post, info, review.reasons)
        try:
            answer = self.extractor.ask(REFLECT_SYSTEM, prompt, ReflectionAnswer, kind="reflect")
        except ExtractionError as e:
            review.error = str(e)
            return info, review
        review.reasoning = answer.reasoning
        certain = bool(answer.end_time_certain)
        new_dt = parse_end_time(answer.end_time) if certain else None
        if certain and new_dt is None:  # 推算出來的時間看不懂 → 不採用
            review.problem = f"時間格式看不懂：{answer.end_time}"
            return info, review
        old_dt = parse_end_time(info.end_time) if info.end_time_certain else None
        review.ok = new_dt == old_dt
        if review.ok:
            return info, review
        new_time = new_dt.strftime("%Y-%m-%d %H:%M") if new_dt else None
        fixed = info.model_copy(update={"end_time": new_time, "end_time_certain": new_dt is not None})
        review.changed = True
        review.after = _show_time(fixed.end_time, fixed.end_time_certain)
        return fixed, review

    def review(self, post: Post, info: AuctionInfo) -> tuple[AuctionInfo, Review]:
        review = self.plan(post, info)
        if not review.checked:
            return info, review
        return self.check(post, info, review)
