"""測試：LLM 擷取模組（用假的 LLM，不需要裝 Ollama）。"""

import json
from datetime import datetime

import httpx
import pytest

from bidwatch import extractor as extractor_module
from bidwatch.config import TZ
from bidwatch.extractor import ExtractionError, LLMCache, LLMExtractor, build_prompt, parse_json_object
from bidwatch.llm_client import LocalLLM, check_llm
from bidwatch.models import Post

POST = Post("1", "g", datetime(2026, 10, 20, 21, 8, tzinfo=TZ), "#競標\n10/24早上8:00結標", "https://example.com/1")
GOOD = json.dumps({"is_auction": True, "is_active": True, "end_time": "2026-10-24 08:00", "end_time_certain": True})


class FakeClient:
    """假的 LLM：依序回傳準備好的答案（字串）或丟出錯誤（Exception）。"""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def chat(self, model, messages, temperature=0.0, seed=42):
        self.calls.append({"model": model, "messages": list(messages), "temperature": temperature, "seed": seed})
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(extractor_module.time, "sleep", lambda s: None)


def test_prompt_has_post_time_and_weekday():
    prompt = build_prompt(POST)
    assert "2026-10-20 21:08（星期二）" in prompt and "10/24早上8:00結標" in prompt


def test_extract_and_cache(tmp_path):
    client = FakeClient(GOOD)
    ex = LLMExtractor(client, "test-model", LLMCache(tmp_path / "cache.json"))
    info = ex.extract(POST)
    assert info.end_time == "2026-10-24 08:00" and ex.llm_calls == 1
    assert client.calls[0]["temperature"] == 0 and client.calls[0]["seed"] == 42  # 固定輸出，實驗才能重現
    # 同一篇第二次直接用快取，不再呼叫 LLM；換一個沒有連 LLM 的 extractor 也讀得到
    assert LLMExtractor(None, "test-model", LLMCache(tmp_path / "cache.json")).extract(POST) == info
    assert ex.extract(POST) == info and ex.llm_calls == 1 and ex.cache_hits == 1
    saved = next(iter(json.loads((tmp_path / "cache.json").read_text(encoding="utf-8")).values()))
    assert saved["requests"] == 1 and "seconds" in saved  # 快取也記下花了多久


def test_fresh_ignores_old_answers_but_reuses_new_ones(tmp_path):
    LLMExtractor(FakeClient(GOOD), "m", LLMCache(tmp_path / "cache.json")).extract(POST)
    client = FakeClient(GOOD)
    ex = LLMExtractor(client, "m", LLMCache(tmp_path / "cache.json", fresh=True))
    ex.extract(POST)  # 檔案裡雖然有，fresh 還是重新問
    ex.extract(POST)  # 這次執行剛問過的就直接用
    assert len(client.calls) == 1 and ex.cache_hits == 1


def test_old_cache_format_still_works(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text(json.dumps({LLMCache.key("m", build_prompt(POST)): GOOD}), encoding="utf-8")
    assert LLMExtractor(None, "m", LLMCache(path)).extract(POST).end_time == "2026-10-24 08:00"


def test_bad_json_then_retry_succeeds():
    client = FakeClient("這不是 JSON", GOOD)
    ex = LLMExtractor(client, "m")
    info = ex.extract(POST)
    assert info.is_auction and len(client.calls) == 2 and ex.llm_calls == 2
    assert "格式不對" in client.calls[1]["messages"][-1]["content"]  # 有把錯誤告訴 LLM


def test_json_with_extra_text_is_accepted():
    """小模型有時會包 ```json 或多講一句話，取出裡面的 JSON 就好。"""
    assert parse_json_object(f"好的，結果如下：\n```json\n{GOOD}\n```")["end_time"] == "2026-10-24 08:00"
    assert parse_json_object(f"<think>想一下</think>{GOOD}")["is_auction"] is True
    with pytest.raises(ValueError):
        parse_json_object("沒有 JSON")


def test_api_error_twice_raises():
    client = FakeClient(httpx.ConnectError("connection refused"), httpx.ConnectError("connection refused"))
    with pytest.raises(ExtractionError, match="ConnectError"):
        LLMExtractor(client, "m").extract(POST)


def test_no_llm_and_no_cache_raises():
    with pytest.raises(ExtractionError, match="沒有連到 LLM"):
        LLMExtractor(None, "m").extract(POST)


def test_local_llm_request_format():
    """送給 Ollama 的請求：OpenAI 相容格式、要求 JSON、temperature 0、固定 seed。"""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "qwen3:4b-instruct"}]})
        seen.update(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": GOOD}}]})

    llm = LocalLLM("http://ollama.test/v1")
    llm.http = httpx.Client(transport=httpx.MockTransport(handler))
    assert llm.chat("qwen3:4b-instruct", [{"role": "user", "content": "hi"}]) == GOOD
    assert seen["response_format"] == {"type": "json_object"} and seen["temperature"] == 0 and seen["seed"] == 42
    assert check_llm(llm, "qwen3:4b-instruct") is None
    assert "ollama pull" in check_llm(llm, "llama3")


def test_check_llm_when_server_is_down():
    def handler(request):
        raise httpx.ConnectError("connection refused")

    llm = LocalLLM("http://ollama.test/v1")
    llm.http = httpx.Client(transport=httpx.MockTransport(handler))
    assert "請先打開 Ollama" in check_llm(llm, "qwen3:4b-instruct")


def test_null_true_false_fields_are_filled():
    """實測：小模型不確定時會在 true/false 欄位填 null（例如心得文的 is_active），不要因為這樣就格式錯誤。"""
    client = FakeClient(json.dumps({"is_auction": False, "is_active": None, "extension_rule": None}))
    info = LLMExtractor(client, "m").extract(POST)
    assert info.is_active is False and info.extension_rule is False and len(client.calls) == 1
    client = FakeClient(json.dumps({"is_auction": True, "is_active": None, "end_time": "2026-10-24 08:00"}))
    assert LLMExtractor(client, "m").extract(POST).is_active is True  # 是競標又沒寫結束 → 還在進行
