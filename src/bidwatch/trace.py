"""執行追蹤：把 Agent 每一步的「決策 → 工具呼叫 → 觀察 → 結果」記下來。

畫面上會印出來，也會存到 state/logs/trace-日期.log，
作業要交的「Agent 執行追蹤」直接從這裡複製（或用 --trace-md 自動產生）。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from .config import TZ

KINDS = ("輸入", "決策", "工具呼叫", "觀察", "結果", "錯誤")


class Trace:
    def __init__(self, log_dir: Path | None = None, echo: bool = True):
        self.log_dir = log_dir
        self.echo = echo
        self.lines: list[str] = []
        if log_dir:
            log_dir.mkdir(parents=True, exist_ok=True)

    def step(self, kind: str, message: str) -> None:
        assert kind in KINDS, kind
        now = datetime.now(TZ)
        line = f"{now:%H:%M:%S} [{kind}] {message}"
        self.lines.append(line)
        if self.echo:
            print(line, flush=True)
        if self.log_dir:
            with open(self.log_dir / f"trace-{now:%Y%m%d}.log", "a", encoding="utf-8") as f:
                f.write(f"{now:%Y-%m-%d} {line}\n")

    def to_markdown(self, title: str = "Agent 執行追蹤", command: str = "python -m bidwatch test") -> str:
        body = "\n".join(self.lines)
        return f"# {title}\n\n以下由 `{command}` 自動產生。\n\n```text\n{body}\n```\n"
