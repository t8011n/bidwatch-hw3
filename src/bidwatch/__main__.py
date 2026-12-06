"""指令入口：python -m bidwatch <指令>

  run          正式模式：定時檢查社團 + 接收 Telegram 按鈕
  once         正式模式只檢查一次（除錯用）
  test         測試模式：讀本機測試貼文，通知和行事曆印在畫面上
  eval         用測試集計算正確率
  check-llm    檢查連不連得到 Ollama、模型有沒有下載好
  login-fb     第一次使用：登入 Facebook（會開瀏覽器，在自己電腦執行）
  auth-google  第一次使用：授權 Google 行事曆（會開瀏覽器，在自己電腦執行）
  telegram-id  查詢自己的 TELEGRAM_CHAT_ID
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path

from .config import load_config


def _require(cfg, *names: str) -> None:
    missing = [n for n in names if not getattr(cfg, n.lower(), None)]
    if missing:
        sys.exit(f"缺少設定：{', '.join(missing)}（請參考 .env.example）")


def make_extractor(cfg, cache):
    """cache 可以是快取檔的路徑（或 None），也可以是已經開好的 LLMCache（幾個 extractor 共用）。"""
    from .extractor import LLMCache, LLMExtractor
    from .llm_client import LocalLLM

    if not isinstance(cache, LLMCache):
        cache = LLMCache(cache)
    return LLMExtractor(LocalLLM(cfg.llm_base_url, cfg.llm_api_key), cfg.llm_model, cache)


def make_reflector(extractor, mode: str):
    from .reflection import MODES, Reflector

    if mode not in MODES:
        sys.exit(f"REFLECTION 設定錯誤：{mode}（只能是 {'、'.join(MODES)}）")
    return Reflector(extractor, mode)


def warn_if_llm_down(cfg) -> str | None:
    from .llm_client import LocalLLM, check_llm

    problem = check_llm(LocalLLM(cfg.llm_base_url, cfg.llm_api_key), cfg.llm_model)
    if problem:
        print(f"⚠️ {problem}", flush=True)
    return problem


def build_live_agent(cfg):
    from .agent import BidWatchAgent
    from .store import Store
    from .tools.calendar_tool import GoogleCalendarTool
    from .tools.fetch_posts_tool import FacebookFetcher
    from .tools.notify_tool import TelegramNotifier
    from .trace import Trace

    _require(cfg, "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "FB_GROUP_IDS")
    warn_if_llm_down(cfg)  # 只提醒不中斷：Ollama 晚一點打開也可以，連不上的貼文會請使用者自己看
    notifier = TelegramNotifier(cfg.telegram_bot_token, cfg.telegram_chat_id)
    extractor = make_extractor(cfg, cfg.llm_cache_path)
    agent = BidWatchAgent(
        cfg=cfg,
        fetcher=FacebookFetcher(cfg.fb_state_path, cfg.headless, cfg.max_scrolls, debug_dir=cfg.log_dir / "debug"),
        extractor=extractor,
        notifier=notifier,
        calendar=GoogleCalendarTool(cfg.google_token_path, cfg.google_calendar_id),
        store=Store(cfg.db_path),
        trace=Trace(cfg.log_dir),
        reflector=make_reflector(extractor, cfg.reflection),
    )
    return agent, notifier


def cmd_run(cfg) -> None:
    from .scheduler import build_scheduler
    from .telegram_bot import TelegramBot

    agent, notifier = build_live_agent(cfg)
    stop = threading.Event()
    bot = TelegramBot(notifier, agent, cfg.telegram_chat_id)
    threading.Thread(target=bot.run_forever, args=(stop,), daemon=True).start()
    sched = build_scheduler(cfg, agent)
    print(
        f"BidWatch 啟動：晚上 {cfg.peak_hours} 點每 {cfg.peak_interval_min} 分鐘、"
        f"其他時間每 {cfg.normal_interval_min} 分鐘檢查一次（Ctrl+C 結束）\n"
        f"LLM：{cfg.llm_model}（{cfg.llm_base_url}），結標時間自我檢查：{cfg.reflection}",
        flush=True,
    )
    try:
        sched.start()
    except (KeyboardInterrupt, SystemExit):
        stop.set()


def cmd_test(cfg, args) -> None:
    from .agent import BidWatchAgent
    from .evaluate import LabelExtractor
    from .store import Store
    from .tools.calendar_tool import ConsoleCalendar
    from .tools.fetch_posts_tool import JsonFileFetcher
    from .tools.notify_tool import ConsoleNotifier
    from .trace import Trace

    fetcher = JsonFileFetcher(Path(args.data))
    cfg.fb_group_ids = fetcher.group_ids
    cfg.first_run_hours = 24 * 365  # 測試資料全部都要處理
    mode = args.reflection or cfg.reflection
    if args.fake_llm:
        labels = json.loads(Path(args.labels).read_text(encoding="utf-8"))
        extractor, reflector = LabelExtractor(labels), None
        print("※ 使用模擬 LLM：直接用測試集的標準答案，只用來展示流程（不做自我檢查）。\n")
    else:
        extractor = make_extractor(cfg, Path(args.cache) if args.cache else cfg.llm_cache_path)
        reflector = make_reflector(extractor, mode)
        if not extractor.cache.data and warn_if_llm_down(cfg):  # 用快取重跑時不用連模型
            sys.exit("測試模式需要 Ollama（或用 --cache 指定存好的 LLM 回應，或加 --fake-llm 只看流程）")

    trace = Trace(cfg.log_dir)
    notifier = ConsoleNotifier()
    agent = BidWatchAgent(
        cfg=cfg,
        fetcher=fetcher,
        extractor=extractor,
        notifier=notifier,
        calendar=ConsoleCalendar(fail=args.calendar_fail),
        store=Store(":memory:"),
        trace=trace,
        now_fn=lambda: fetcher.reference_now,
        reflector=reflector,
    )

    print("=== 第 1 次檢查 ===")
    agent.run_cycle()

    print("\n=== 模擬使用者在 Telegram 按「關注」 ===")
    for post_id in agent.store.auction_ids("notified"):
        notifier.send_text(agent.handle_follow(post_id))
        simulated = fetcher.extra.get(post_id, {}).get("simulated_user_reply")
        if agent.store.get_waiting_time() and simulated:
            print(f"  （模擬使用者回覆：{simulated}）")
            notifier.send_text(agent.handle_text(simulated) or "")
    for when in agent.store.pending_reminders():
        print(f"  ⏰ 已排定 Telegram 提醒：{when:%m/%d %H:%M}")

    print("\n=== 第 2 次檢查（同樣的貼文不應該再通知） ===")
    agent.run_cycle()

    if args.trace_md:
        command = "python -m bidwatch test" + (
            " --fake-llm（模擬 LLM，只展示流程）" if args.fake_llm else f"（自我檢查：{mode}）"
        )
        Path(args.trace_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.trace_md).write_text(trace.to_markdown(command=command), encoding="utf-8")
        print(f"\n執行追蹤已存到 {args.trace_md}")


def cmd_eval(cfg, args) -> None:
    from .evaluate import run_compare, run_eval
    from .extractor import LLMCache

    cache = LLMCache(Path(args.cache) if args.cache else cfg.llm_cache_path, fresh=args.fresh)
    if (args.fresh or not cache.data) and warn_if_llm_down(cfg):  # 用快取重算時不用連模型
        sys.exit("eval 需要 Ollama（或用 --cache 指定存好的 LLM 回應）")
    data, labels, out = Path(args.data), Path(args.labels), Path(args.out) if args.out else None
    if args.compare:
        # 三種設定共用同一份快取：第一次擷取的問題一樣（temperature=0），只問一次；
        # 用快取的呼叫，時間算當初實際呼叫花的時間，所以三種設定的時間還是公平的
        run_compare(data, labels, lambda mode: make_reflector(make_extractor(cfg, cache), mode), out)
    else:
        extractor = make_extractor(cfg, cache)
        run_eval(data, labels, extractor, out, make_reflector(extractor, args.reflection or cfg.reflection))


def cmd_check_llm(cfg) -> None:
    import time
    from datetime import datetime

    from .config import TZ
    from .extractor import ExtractionError
    from .models import Post

    print(f"LLM server：{cfg.llm_base_url}\n模型：{cfg.llm_model}")
    if warn_if_llm_down(cfg):
        sys.exit(1)
    post = Post("check", "g", datetime(2026, 10, 20, 21, 0, tzinfo=TZ), "#競標\n10/24 22:00 結標", "")
    start = time.perf_counter()
    try:
        info = make_extractor(cfg, None).extract(post)
    except ExtractionError as e:
        sys.exit(f"⚠️ 模型有回應，但測試失敗：{e}")
    print(f"✅ 模型可以用：測試貼文的結標時間 = {info.end_time}（{time.perf_counter() - start:.1f} 秒）")


def cmd_telegram_id(cfg) -> None:
    from .tools.notify_tool import TelegramNotifier

    _require(cfg, "TELEGRAM_BOT_TOKEN")
    updates = TelegramNotifier(cfg.telegram_bot_token, "").get_updates(None, timeout=0)
    chats = {u["message"]["chat"]["id"]: u["message"]["chat"].get("first_name", "") for u in updates if "message" in u}
    if not chats:
        print("還沒有收到訊息：請先在 Telegram 對你的 Bot 傳一句話（例如 /start），再執行一次。")
    for chat_id, name in chats.items():
        print(f"TELEGRAM_CHAT_ID={chat_id}  （{name}）")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m bidwatch", description="BidWatch：FB 社團競標監控與提醒 Agent")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="正式模式：定時檢查社團 + 接收 Telegram 按鈕")
    sub.add_parser("once", help="正式模式只檢查一次（除錯用）")
    t = sub.add_parser("test", help="測試模式：讀本機測試貼文，通知和行事曆印在畫面上")
    t.add_argument("--data", default="tests/data/test_posts.json")
    t.add_argument("--labels", default="tests/data/labels.json")
    t.add_argument("--fake-llm", action="store_true", help="不呼叫 LLM，用標準答案當 LLM 回應（只看流程）")
    t.add_argument("--cache", default=None, help="LLM 回應快取檔（預設 state/llm_cache.json）")
    t.add_argument("--calendar-fail", action="store_true", help="模擬行事曆連線失敗")
    t.add_argument("--reflection", choices=["off", "risky", "always"], help="結標時間自我檢查（預設看 REFLECTION）")
    t.add_argument("--trace-md", default=None, help="把執行追蹤存成 Markdown，例如 documents/執行追蹤.md")
    e = sub.add_parser("eval", help="用測試集計算正確率")
    e.add_argument("--data", default="tests/data/test_posts.json")
    e.add_argument("--labels", default="tests/data/labels.json")
    e.add_argument("--cache", default=None, help="LLM 回應快取檔（預設 state/llm_cache.json）")
    e.add_argument("--fresh", action="store_true", help="不用快取，每篇都重新問模型（結果還是會存進快取）")
    e.add_argument("--reflection", choices=["off", "risky", "always"], help="結標時間自我檢查（預設看 REFLECTION）")
    e.add_argument("--compare", action="store_true", help="作業 3：比較 off／risky／always 三種設定（改進前後）")
    e.add_argument("--out", default=None, help="把結果存成 Markdown，例如 documents/測試結果.md")
    sub.add_parser("check-llm", help="檢查連不連得到 Ollama、模型有沒有下載好")
    sub.add_parser("login-fb", help="第一次使用：登入 Facebook（會開瀏覽器）")
    sub.add_parser("auth-google", help="第一次使用：授權 Google 行事曆（會開瀏覽器）")
    sub.add_parser("telegram-id", help="查詢自己的 TELEGRAM_CHAT_ID")
    args = parser.parse_args(argv)

    cfg = load_config()
    if args.cmd == "run":
        cmd_run(cfg)
    elif args.cmd == "once":
        agent, _ = build_live_agent(cfg)
        agent.run_cycle()
    elif args.cmd == "test":
        cmd_test(cfg, args)
    elif args.cmd == "eval":
        cmd_eval(cfg, args)
    elif args.cmd == "check-llm":
        cmd_check_llm(cfg)
    elif args.cmd == "login-fb":
        from .tools.fetch_posts_tool import login_interactive

        login_interactive(cfg.fb_state_path)
    elif args.cmd == "auth-google":
        from .tools.calendar_tool import authorize_google

        authorize_google(cfg.google_client_secret_path, cfg.google_token_path)
    elif args.cmd == "telegram-id":
        cmd_telegram_id(cfg)


if __name__ == "__main__":
    main()
