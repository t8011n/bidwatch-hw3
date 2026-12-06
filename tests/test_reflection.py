"""測試：作業 3 的結標時間自我檢查（Self-Reflection），用假的 LLM，不需要 Ollama。"""

import json
from datetime import datetime

from bidwatch.agent import BidWatchAgent
from bidwatch.config import TZ, Config
from bidwatch.evaluate import compare_markdown, run_compare
from bidwatch.extractor import LLMCache, LLMExtractor
from bidwatch.models import AuctionInfo, Post
from bidwatch.reflection import REFLECT_SYSTEM, Reflector, build_reflect_prompt, risk_reasons
from bidwatch.store import Store
from bidwatch.tools.calendar_tool import ConsoleCalendar
from bidwatch.tools.notify_tool import ConsoleNotifier
from bidwatch.trace import Trace

POSTED = datetime(2026, 10, 20, 21, 45, tzinfo=TZ)  # 星期二


def post(text: str, post_id: str = "1") -> Post:
    return Post(post_id, "g", POSTED, text, "https://example.com/1")


def info(end_time="2026-10-21 20:00", certain=True, **kw) -> AuctionInfo:
    return AuctionInfo(is_auction=True, is_active=True, end_time=end_time, end_time_certain=certain, **kw)


class ScriptedLLM:
    """假的 LLM：第一次擷取和自我檢查分開，依照貼文內容回傳準備好的答案。"""

    def __init__(self, extract: dict[str, dict], reflect: dict[str, object] | None = None):
        self.extract, self.reflect = extract, reflect or {}
        self.calls = []

    def chat(self, model, messages, temperature=0.0, seed=42):
        system, prompt = messages[0]["content"], messages[1]["content"]
        kind = "reflect" if system == REFLECT_SYSTEM else "extract"
        self.calls.append(kind)
        answers = self.reflect if kind == "reflect" else self.extract
        post_text = prompt.split('"""')[1]  # 只看貼文內容（提示詞的說明裡也有「明晚十點」）
        for key, answer in answers.items():
            if key in post_text:
                return answer if isinstance(answer, str) else json.dumps(answer, ensure_ascii=False)
        raise AssertionError(f"沒有準備這篇的答案：{prompt[:80]}")


def test_risk_rules_find_tricky_time_words():
    blank = info(None, False)
    assert "用了相對日期" in risk_reasons(post("#競標 明晚十點結標"), blank)
    assert "時間用中文數字" in risk_reasons(post("#競標 明晚十點結標"), blank)
    assert "晚上／下午的時間要換成 24 小時制" in risk_reasons(post("#競標 10/25 晚上 10 點結標"), blank)
    assert "有跨日的寫法" in risk_reasons(post("#競標 10/21 24:00 結標"), blank)
    assert "結標時間有改過" in risk_reasons(post("#競標 原本 10/22，改到 10/25 22:00"), blank)
    assert "一篇有好幾個日期或時間" in risk_reasons(post("#競標 圖一 10/23 22:00 圖二 10/25 21:00"), blank)
    # 寫法單純、答案也正常 → 不用檢查
    assert risk_reasons(post("#競標 10/26 15:00 結標"), info("2026-10-26 15:00")) == []
    assert risk_reasons(post("#競標 10/23 晚上 20:00 結標"), info("2026-10-23 20:00")) == []
    # 「2500/1套」不是日期；「22：00」和「22:00」是同一個時間
    assert risk_reasons(post("#競標 直購價2500/1套 10/22 22:00 結標"), info("2026-10-22 22:00")) == []
    assert risk_reasons(post("#競標 10/23 22：00結標，有人喊就從22:00延長"), info("2026-10-23 22:00")) == []


def test_risk_rules_check_the_first_answer():
    # 原文沒有幾點，答案卻說確定 → 可能是猜的
    assert "原文找不到幾點，答案卻說時間確定" in risk_reasons(post("#競標 結標時間寫在圖片上"), info("2026-10-27 21:00"))
    # 星期對不上：10/22 是星期四，答案卻是 10/23
    reasons = risk_reasons(post("#競標 10/22（四）22:00 結標"), info("2026-10-23 22:00"))
    assert reasons == []  # 答案的日期不是原文寫的那天，星期規則不適用
    assert "答案的星期和原文對不上" in risk_reasons(post("#競標 10/23（四）22:00 結標"), info("2026-10-23 22:00"))
    assert "答案的時間不合理" in risk_reasons(post("#競標 10/20 21:00 結標"), info("2026-10-20 21:00"))
    assert "答案的時間格式不對" in risk_reasons(post("#競標 10/21 24:00 結標"), info("2026-10-21 24:00"))


def test_reflect_prompt_has_calendar_and_first_answer():
    prompt = build_reflect_prompt(post("#競標 明晚十點結標"), info(), ["用了相對日期"])
    assert "10/20（二）＝今天（發文當天）" in prompt and "10/21（三）＝明天" in prompt and "10/24（六）" in prompt
    assert 'end_time = "2026-10-21 20:00"，end_time_certain = true' in prompt
    assert "這篇要特別注意：用了相對日期" in prompt


def make_reflector(llm, mode="risky"):
    return Reflector(LLMExtractor(llm, "m"), mode)


def test_reflection_fixes_wrong_time():
    llm = ScriptedLLM({}, {"明晚十點": {"quote": "明晚十點結標", "reasoning": "明晚是 10/21，晚上十點是 22:00", "end_time": "2026-10-21 22:00", "end_time_certain": True}})
    fixed, review = make_reflector(llm).review(post("#競標 明晚十點結標"), info())
    assert fixed.end_time == "2026-10-21 22:00" and review.changed and review.ok is False
    assert review.describe() == "自我檢查（明晚是 10/21，晚上十點是 22:00） → 結標時間 2026-10-21 20:00 改成 2026-10-21 22:00"
    assert llm.calls == ["reflect"]


def test_reflection_can_mark_time_as_unclear():
    llm = ScriptedLLM({}, {"週五晚上": {"quote": "週五晚上結標，時間再公告", "reasoning": "沒寫幾點", "end_time": None, "end_time_certain": False}})
    fixed, review = make_reflector(llm).review(post("#競標 週五晚上結標，時間再公告"), info("2026-10-23 20:00"))
    assert fixed.end_time is None and not fixed.end_time_certain and review.changed


def test_reflection_ok_keeps_answer():
    llm = ScriptedLLM({}, {"明晚十點": {"quote": "明晚十點結標", "reasoning": "明晚是 10/21，晚上十點是 22:00", "end_time": "2026-10-21 22:00", "end_time_certain": True}})
    first = info("2026-10-21 22:00")
    fixed, review = make_reflector(llm).review(post("#競標 明晚十點結標"), first)
    assert fixed == first and not review.changed and review.ok  # 重新推算的時間一樣 → 不改


def test_bad_reflection_keeps_first_answer():
    """自我檢查回傳的格式一直不對 → 保留第一次的答案（不會因為檢查失敗就漏掉通知）。"""
    llm = ScriptedLLM({}, {"明晚十點": "不是 JSON"})
    first = info()
    fixed, review = make_reflector(llm).review(post("#競標 明晚十點結標"), first)
    assert fixed == first and review.error and llm.calls == ["reflect", "reflect"]  # 格式錯最多重問一次
    llm = ScriptedLLM({}, {"明晚十點": {"reasoning": "明天晚上", "end_time": "明天晚上", "end_time_certain": True}})
    fixed, review = make_reflector(llm).review(post("#競標 明晚十點結標"), first)
    assert fixed == first and not review.changed and "看不懂" in review.problem


def test_modes_decide_when_to_check():
    simple, tricky = post("#競標 10/26 15:00 結標"), post("#競標 明晚十點結標")
    llm = ScriptedLLM({}, {"": {"end_time": "2026-10-26 15:00", "end_time_certain": True}})
    assert not make_reflector(llm, "off").review(tricky, info())[1].checked
    assert not make_reflector(llm, "risky").review(simple, info("2026-10-26 15:00"))[1].checked
    assert make_reflector(llm, "risky").review(tricky, info())[1].checked
    assert make_reflector(llm, "always").review(simple, info("2026-10-26 15:00"))[1].checked
    ended = AuctionInfo(is_auction=True, is_active=False, end_time="2026-10-21 20:00", end_time_certain=True)
    assert make_reflector(llm, "always").review(tricky, ended)[1].skip_reason.startswith("不是進行中的競標")
    assert llm.calls == ["reflect", "reflect"]


class OnePostFetcher:
    state_path = None

    def __init__(self, posts):
        self.posts = posts

    def fetch(self, group_id, known_ids):
        return self.posts


def test_agent_trace_shows_self_check():
    llm = ScriptedLLM(
        {"明晚十點": info().model_dump()},
        {"明晚十點": {"quote": "明晚十點結標", "reasoning": "明晚是 10/21，晚上十點是 22:00", "end_time": "2026-10-21 22:00", "end_time_certain": True}},
    )
    extractor = LLMExtractor(llm, "m")
    trace = Trace(echo=False)
    agent = BidWatchAgent(
        cfg=Config(fb_group_ids=["g"], first_run_hours=24),
        fetcher=OnePostFetcher([post("#競標\n小卡\n明晚十點結標")]),
        extractor=extractor,
        notifier=ConsoleNotifier(),
        calendar=ConsoleCalendar(),
        store=Store(":memory:"),
        trace=trace,
        now_fn=lambda: datetime(2026, 10, 20, 23, 50, tzinfo=TZ),
        reflector=Reflector(extractor, "risky"),
    )
    stats = agent.run_cycle()
    assert stats["reflected"] == 1 and stats["corrected"] == 1 and stats["notified"] == 1
    text = "\n".join(trace.lines)
    assert "請 LLM 對照原文再檢查一次結標時間" in text and "[工具呼叫] llm_reflect(post=1)" in text
    assert agent.store.get_auction("1").end_dt == datetime(2026, 10, 21, 22, 0, tzinfo=TZ)


def test_compare_counts_calls_for_each_mode(tmp_path):
    data = {
        "reference_now": "2026-10-20T23:50:00+08:00",
        "posts": [
            {"post_id": "1", "group_id": "g", "created_at": POSTED.isoformat(), "text": "#競標\n明晚十點結標"},
            {"post_id": "2", "group_id": "g", "created_at": POSTED.isoformat(), "text": "#競標\n10/26 15:00 結標"},
            {"post_id": "3", "group_id": "g", "created_at": POSTED.isoformat(), "text": "#售 小卡"},
        ],
    }
    labels = {
        "1": {"case": "明晚十點", "notify": True, "end_time": "2026-10-21 22:00", "has_buy_now": None},
        "2": {"case": "單純", "notify": True, "end_time": "2026-10-26 15:00", "has_buy_now": None},
        "3": {"case": "販售", "notify": False, "end_time": None, "has_buy_now": None},
    }
    (tmp_path / "posts.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "labels.json").write_text(json.dumps(labels, ensure_ascii=False), encoding="utf-8")
    llm = ScriptedLLM(
        {"明晚十點": info().model_dump(), "10/26 15:00": info("2026-10-26 15:00").model_dump()},
        {
            "明晚十點": {"quote": "明晚十點結標", "reasoning": "明晚是 10/21，晚上十點是 22:00", "end_time": "2026-10-21 22:00", "end_time_certain": True},
            "10/26 15:00": {"quote": "10/26 15:00 結標", "end_time": "2026-10-26 15:00", "end_time_certain": True},
        },
    )
    cache = LLMCache(None)
    results = run_compare(
        tmp_path / "posts.json",
        tmp_path / "labels.json",
        lambda mode: Reflector(LLMExtractor(llm, "m", cache), mode),
        tmp_path / "compare.md",
    )
    s = {mode: r["summary"] for mode, r in results.items()}
    assert [s[m]["llm_calls"] for m in ("off", "risky", "always")] == [2, 3, 4]  # 快取的也算進呼叫次數
    assert s["off"]["end_time"] == (1, 2) and s["risky"]["end_time"] == (2, 2)
    assert s["risky"]["helpful"] == 1 and s["risky"]["harmful"] == 0
    assert llm.calls.count("extract") == 2  # 三種設定共用快取，第一次擷取只真的問一次
    md = (tmp_path / "compare.md").read_text(encoding="utf-8")
    assert "| 準確性（Accuracy）：結標時間正確 | 1/2（50%） | 2/2（100%） | 2/2（100%） |" in md
    assert "| T01 | 明晚十點 |" in md and "改對" in md and md == compare_markdown(results)
