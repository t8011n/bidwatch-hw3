"""用測試集評估 Agent：每篇貼文的預期結果 vs 實際結果。

- run_eval：一種設定跑一次，產生「Test ID / 預期輸出 / 實際輸出 / 結果」表格
- run_compare：作業 3 的實驗，比較自我檢查 off／risky／always 三種設定（改進前後）
"""

from __future__ import annotations

import json
from pathlib import Path

from . import guardrails
from .agent import BID_TAG
from .extractor import ExtractionError
from .models import AuctionInfo
from .tools.fetch_posts_tool import JsonFileFetcher

MODE_NAMES = {
    "off": "Before（不檢查，作業二）",
    "risky": "After（有風險才檢查）",
    "always": "每篇都檢查",
}


class LabelExtractor:
    """模擬 LLM：直接回傳測試集的標準答案。只用來展示流程，不能拿來算正確率。"""

    model = "模擬 LLM（標準答案）"

    def __init__(self, labels: dict):
        self.labels = labels
        self.records = []

    def extract(self, post):
        answer = self.labels.get(post.post_id, {}).get("llm")
        if answer is None:
            raise ExtractionError("測試集裡沒有這篇的標準答案")
        return AuctionInfo.model_validate(answer)


def _show(value) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _predict(post, info: AuctionInfo, now) -> tuple[dict, str]:
    result = guardrails.check(post, info.model_copy(), now)
    pred = {
        "notify": result.should_notify,
        "end_time": result.end_dt.strftime("%Y-%m-%d %H:%M") if result.end_dt else None,
        "has_buy_now": info.has_buy_now,
    }
    return pred, result.reason


def _checks(pred: dict, label: dict) -> dict:
    checks = {"notify": pred["notify"] == label["notify"]}
    if label["notify"]:  # 要通知的競標，才檢查時間和直購
        checks["end_time"] = pred["end_time"] == label["end_time"]
        checks["has_buy_now"] = pred["has_buy_now"] == label["has_buy_now"]
    return checks


def run_eval(
    data_path: Path, labels_path: Path, extractor, out_md: Path | None = None, reflector=None, show: bool = True
) -> dict:
    fetcher = JsonFileFetcher(data_path)
    labels = json.loads(Path(labels_path).read_text(encoding="utf-8"))
    now = fetcher.reference_now
    rows = []

    for i, post in enumerate(sorted(fetcher.posts, key=lambda p: p.created_at), start=1):
        label = labels[post.post_id]
        empty = {"notify": False, "end_time": None, "has_buy_now": None}
        first = pred = empty
        note, review, calls = "", None, []
        if not BID_TAG.search(post.text):
            note = "沒有競標標籤，不送 LLM"
        else:
            done = len(extractor.records)
            try:
                info = extractor.extract(post)
                first, note = _predict(post, info, now)
                if reflector is not None:
                    info, review = reflector.review(post, info)
                pred, note = _predict(post, info, now)
            except ExtractionError as e:
                note = f"LLM 失敗：{e}"
            calls = extractor.records[done:]

        checks = _checks(pred, label)
        rows.append(
            {
                "id": f"T{i:02d}",
                "post_id": post.post_id,
                "case": label.get("case", ""),
                "expected": label,
                "first": first,  # 自我檢查之前
                "actual": pred,
                "checks": checks,
                "first_passed": all(_checks(first, label).values()),
                "passed": all(checks.values()),
                "note": note,
                "review": review,
                "sent_to_llm": bool(calls),
                "seconds": sum(r.seconds for r in calls),  # 用快取時，算當初實際呼叫花的時間
                "requests": sum(r.requests for r in calls),
                "calls": len(calls),
                "first_try_ok": sum(1 for r in calls if r.ok and r.requests == 1),
            }
        )

    summary = _summary(rows, extractor, reflector)
    md = _to_markdown(rows, summary)
    if show:
        print(md)
    if out_md:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md, encoding="utf-8")
    return {"rows": rows, "summary": summary}


def _summary(rows: list[dict], extractor, reflector) -> dict:
    def rate(key: str) -> tuple[int, int]:
        relevant = [r for r in rows if key in r["checks"]]
        return sum(r["checks"][key] for r in relevant), len(relevant)

    # 完整度：標準答案有的資訊（結標時間、有沒有直購），Agent 有沒有給出來（不管對不對）
    filled = total = 0
    for r in rows:
        if r["expected"]["notify"]:
            for key in ("end_time", "has_buy_now"):
                if r["expected"][key] is not None:
                    total += 1
                    filled += r["actual"][key] is not None
    sent = [r for r in rows if r["sent_to_llm"]]
    reviews = [r["review"] for r in rows if r["review"] is not None and r["review"].checked]
    return {
        "mode": reflector.mode if reflector is not None else "off",
        "model": extractor.model,
        "cases": len(rows),
        "passed": sum(r["passed"] for r in rows),
        "notify": rate("notify"),
        "end_time": rate("end_time"),
        "has_buy_now": rate("has_buy_now"),
        "completeness": (filled, total),
        "sent": len(sent),
        "llm_calls": sum(r["requests"] for r in rows),
        "cache_hits": sum(1 for rec in extractor.records if rec.cached),
        "first_try_ok": (sum(r["first_try_ok"] for r in rows), sum(r["calls"] for r in rows)),
        "total_seconds": round(sum(r["seconds"] for r in rows), 1),
        "avg_seconds": round(sum(r["seconds"] for r in sent) / len(sent), 1) if sent else 0,
        "reflected": len(reviews),
        "changed": sum(1 for rv in reviews if rv.changed),
        "helpful": sum(1 for r in rows if r["passed"] and not r["first_passed"]),
        "harmful": sum(1 for r in rows if r["first_passed"] and not r["passed"]),
    }


def _pct(pair: tuple[int, int]) -> str:
    ok, total = pair
    return f"{ok}/{total}（{ok / total:.0%}）" if total else "—"


def _triple(p: dict) -> str:
    return f"{_show(p['notify'])}／{_show(p['end_time'])}／{_show(p['has_buy_now'])}"


def _to_markdown(rows: list[dict], s: dict) -> str:
    lines = [
        "| Test ID | 情境 | 預期（通知／結標／直購） | 實際（通知／結標／直購） | 結果 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in rows:
        lines.append(
            f"| {r['id']} | {r['case']} | {_triple(r['expected'])} | {_triple(r['actual'])} "
            f"| {'Pass' if r['passed'] else 'Fail'} |"
        )
    lines += [
        "",
        f"- 模型：{s['model']}；結標時間自我檢查：{s['mode']}",
        f"- 全部通過：{s['passed']}/{s['cases']}",
        f"- 要不要通知判斷正確：{_pct(s['notify'])}",
        f"- 結標時間正確（要通知的競標）：{_pct(s['end_time'])}",
        f"- 直購判斷正確（要通知的競標）：{_pct(s['has_buy_now'])}",
        f"- LLM 呼叫：{s['llm_calls']} 次（其中 {s['cache_hits']} 次直接用快取裡存好的回應）",
    ]
    if s["reflected"]:
        lines.append(f"- 自我檢查：{s['reflected']} 篇，改了 {s['changed']} 篇（改對 {s['helpful']}、改錯 {s['harmful']}）")
    if s["avg_seconds"]:
        lines.append(f"- 每篇送給 LLM 的貼文平均 {s['avg_seconds']} 秒（用快取時，算當初實際呼叫花的時間）")
    return "\n".join(lines) + "\n"


def run_compare(data_path: Path, labels_path: Path, make_reflector, out_md: Path | None = None) -> dict:
    """作業 3 實驗：同一份測試資料，比較三種自我檢查設定。make_reflector(mode) 回傳 Reflector。"""
    results = {}
    for mode in MODE_NAMES:
        reflector = make_reflector(mode)
        print(f"跑 {MODE_NAMES[mode]} ……", flush=True)
        results[mode] = run_eval(data_path, labels_path, reflector.extractor, None, reflector, show=False)
    md = compare_markdown(results)
    print(md)
    if out_md:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md, encoding="utf-8")
    return results


def compare_markdown(results: dict) -> str:
    s = {mode: r["summary"] for mode, r in results.items()}
    base = s["off"]
    lines = [
        f"# 作業 3 實驗結果（模型 {base['model']}）",
        "",
        f"測試資料：{base['cases']} 篇貼文，其中 {base['sent']} 篇有競標標籤、會送給 LLM；"
        f"要通知的競標 {base['end_time'][1]} 篇。",
        "",
        "## 改進前後比較",
        "",
        "| 指標 | " + " | ".join(MODE_NAMES[m] for m in s) + " |",
        "| --- | " + " | ".join("---" for _ in s) + " |",
    ]

    def row(name: str, fn) -> None:
        lines.append(f"| {name} | " + " | ".join(fn(v) for v in s.values()) + " |")

    row("準確性（Accuracy）：結標時間正確", lambda v: _pct(v["end_time"]))
    row("成功率（Success Rate）：通知、結標時間、直購都對", lambda v: _pct((v["passed"], v["cases"])))
    row("完整性（Completeness）：結標時間和直購有給出來", lambda v: _pct(v["completeness"]))
    row("要不要通知判斷正確", lambda v: _pct(v["notify"]))
    row("直購判斷正確", lambda v: _pct(v["has_buy_now"]))
    row("延遲（Latency）：每篇平均", lambda v: f"{v['avg_seconds']} 秒")
    row("延遲（Latency）：全部加起來", lambda v: f"{v['total_seconds']} 秒")
    row("LLM Calls", lambda v: f"{v['llm_calls']} 次")
    row("Tool 成功率（Success Rate）：LLM 一次就回傳正確格式", lambda v: _pct(v["first_try_ok"]))
    row("自我檢查篇數", lambda v: f"{v['reflected']} 篇")
    row("改對／改錯", lambda v: f"{v['helpful']}／{v['harmful']}" if v["reflected"] else "—")

    after = results["risky"]["rows"]
    lines += [
        "",
        "## 每篇結果",
        "",
        "| Test ID | 情境 | 標準答案（通知／結標／直購） | Before | After | 結果 |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in after:
        mark = {(False, True): "改對", (True, False): "改錯"}.get((r["first_passed"], r["passed"]))
        result = mark or ("Pass" if r["passed"] else "Fail")
        lines.append(
            f"| {r['id']} | {r['case']} | {_triple(r['expected'])} | {_triple(r['first'])} "
            f"| {_triple(r['actual'])} | {result} |"
        )

    lines += ["", "## 自我檢查紀錄（After）", ""]
    for r in after:
        rv = r["review"]
        if rv is None or not rv.checked:
            continue
        why = "、".join(rv.reasons)
        lines.append(f"- {r['id']}（{r['case']}）：{why} → {rv.describe()}")
    skipped = [r["id"] for r in after if r["review"] is not None and r["review"].skip_reason == "時間寫法單純"]
    if skipped:
        lines.append(f"- 時間寫法單純、沒有檢查：{'、'.join(skipped)}")
    return "\n".join(lines) + "\n"
