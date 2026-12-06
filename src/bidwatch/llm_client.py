"""連到自己電腦上的開源模型（Ollama）。

Ollama 提供和 OpenAI 一樣格式的 API（/v1/chat/completions），
所以這裡直接用 httpx 送 HTTP 請求，不需要雲端服務，也不需要金鑰。
預設模型是 qwen3:4b-instruct（Qwen3-4B-Instruct-2507，Apache 2.0 授權，可以從網路下載）。
"""

from __future__ import annotations

import httpx


class LocalLLM:
    def __init__(self, base_url: str, api_key: str = "ollama", timeout_s: float = 300):
        self.base_url = base_url.rstrip("/")
        self.http = httpx.Client(
            timeout=httpx.Timeout(timeout_s, connect=5),
            headers={"Authorization": f"Bearer {api_key}"},  # Ollama 不檢查，但格式上要有
        )

    def chat(self, model: str, messages: list[dict], temperature: float = 0.0, seed: int = 42) -> str:
        """送出對話，回傳模型的文字。要求輸出 JSON；temperature=0 讓同樣的輸入盡量得到同樣的答案。"""
        resp = self.http.post(
            f"{self.base_url}/chat/completions",
            json={
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "seed": seed,
                "response_format": {"type": "json_object"},
            },
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"] or ""

    def models(self) -> list[str]:
        """列出 server 上已經下載好的模型；連不上會丟出 httpx 的錯誤。"""
        resp = self.http.get(f"{self.base_url}/models", timeout=5)
        resp.raise_for_status()
        return [m["id"] for m in resp.json().get("data", [])]


def check_llm(llm: LocalLLM, model: str) -> str | None:
    """檢查 LLM server 能不能用。可以用就回傳 None，不行就回傳要給使用者看的說明。"""
    try:
        names = llm.models()
    except httpx.HTTPError as e:
        return f"連不到 LLM server（{llm.base_url}）：{type(e).__name__}。請先打開 Ollama。"
    if not any(n == model or n.split(":latest")[0] == model for n in names):
        return f"LLM server 上還沒有模型 {model}，請先執行：ollama pull {model}"
    return None
