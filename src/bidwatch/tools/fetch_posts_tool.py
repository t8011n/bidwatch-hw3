"""Tool 1：fetch_group_posts —— 抓社團最新貼文。

- FacebookFetcher：用 Playwright 開社團（照發文時間排序），讀 FB 載入的貼文資料。
- JsonFileFetcher：測試模式，從本機 JSON 檔讀貼文，不用 FB 帳號。
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path

from ..fb_parser import parse_payloads
from ..models import Post

# sorting_setting=CHRONOLOGICAL：照「發文時間」排序。
# FB 預設的「最新動態」是照留言時間排，競標文一有人出價就會被頂上來。
GROUP_URL = "https://www.facebook.com/groups/{group_id}/?sorting_setting=CHRONOLOGICAL"

# 登入時瀏覽器的識別字串（User-Agent），抓貼文時用一樣的，FB 比較不會要求重新驗證
USER_AGENT_FILE = "fb_user_agent.txt"


class LoginRequiredError(Exception):
    """FB 登入失效，或被要求安全驗證。"""


class FetchError(Exception):
    """網路錯誤、頁面載入失敗等。"""


class FacebookFetcher:
    name = "fetch_group_posts"

    def __init__(
        self,
        state_path: Path,
        headless: bool = True,
        max_scrolls: int = 6,
        scroll_wait_ms: int = 2500,
        group_url: str = GROUP_URL,
        debug_dir: Path | None = None,
        load_timeout_s: int = 30,
    ):
        self.state_path = Path(state_path)
        self.headless = headless
        self.max_scrolls = max_scrolls
        self.scroll_wait_ms = scroll_wait_ms
        self.group_url = group_url  # 測試時可以換成本機的假網頁
        self.executable_path = os.getenv("CHROMIUM_PATH") or None  # 想用自己電腦的 Chrome 時才需要設定
        self.user_agent_path = self.state_path.with_name(USER_AGENT_FILE)
        self.debug_dir = Path(debug_dir) if debug_dir else None
        self.load_timeout_s = load_timeout_s  # 打開社團後最多等幾秒讓貼文出現

    def _save_debug(self, page, reason: str, keep: int = 10) -> None:
        """抓不到貼文或被導到登入頁時，存下截圖和網頁原始碼方便除錯（只留最近幾份，存在自己電腦）。"""
        if not self.debug_dir:
            return
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            page.screenshot(path=str(self.debug_dir / f"{stamp}-{reason}.png"))
            (self.debug_dir / f"{stamp}-{reason}.html").write_text(page.content(), encoding="utf-8")
            for old in sorted(self.debug_dir.glob("*-*.*"))[: -keep * 2]:
                old.unlink()
        except Exception:
            pass  # 除錯資料存不下來，也不影響主要流程

    def _user_agent(self, browser) -> str:
        """沿用登入時存下的 User-Agent，FB 比較不會要求重新驗證。

        版本號換成容器裡瀏覽器的版本；沒有存過的話，至少把 HeadlessChrome 改成 Chrome。
        """
        user_agent = ""
        if self.user_agent_path.exists():
            user_agent = self.user_agent_path.read_text(encoding="utf-8").strip()
        if not user_agent:
            page = browser.new_page()
            user_agent = page.evaluate("navigator.userAgent")
            page.close()
        major = browser.version.split(".")[0]
        return re.sub(r"(Headless)?Chrome/[\d.]+", f"Chrome/{major}.0.0.0", user_agent)

    def fetch(self, group_id: str, known_ids: set[str]) -> list[Post]:
        """往下捲到看到 3 篇以前看過的貼文為止（最多捲 max_scrolls 次）。"""
        if not self.state_path.exists():
            raise LoginRequiredError("找不到 FB 登入狀態，請先執行 python -m bidwatch login-fb")

        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright

        responses: list = []
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=self.headless,
                    # 用完整版 Chromium 的新版 headless 模式：實測舊的 headless shell 在容器裡
                    # 打開 FB 社團會一直卡在開場畫面（2026/10/24 診斷：新版 14 秒讀到 22 篇）
                    channel=None if self.executable_path else "chromium",
                    executable_path=self.executable_path,
                    # --disable-quic：固定用一般的 HTTPS；--disable-dev-shm-usage：容器的共享記憶體很小
                    args=["--disable-blink-features=AutomationControlled", "--disable-quic", "--disable-dev-shm-usage"],
                )
                try:
                    context = browser.new_context(
                        storage_state=str(self.state_path),
                        user_agent=self._user_agent(browser),
                        locale="zh-TW",
                        timezone_id="Asia/Taipei",
                        viewport={"width": 1280, "height": 900},
                    )
                    page = context.new_page()
                    # FB 捲動時會用 /api/graphql/ 載入更多貼文，把這些回應收起來
                    page.on("response", lambda r: responses.append(r) if "/api/graphql" in r.url else None)
                    try:
                        posts = self._load_posts(page, group_id, known_ids, responses)
                    except PlaywrightError:
                        self._save_debug(page, "error")
                        raise
                    context.storage_state(path=str(self.state_path))  # 順便更新登入狀態
                finally:
                    browser.close()
        except PlaywrightError as e:
            raise FetchError(f"Playwright 錯誤：{str(e).splitlines()[0]}") from e

        group_posts = [p for p in posts.values() if p.group_id == group_id]
        return sorted(group_posts, key=lambda p: p.created_at, reverse=True)

    def _load_posts(self, page, group_id: str, known_ids: set[str], responses: list) -> dict[str, Post]:
        # 只等到「開始收到網頁」：FB 的網頁很大，會一邊下載一邊顯示，不用等整頁載完
        page.goto(self.group_url.format(group_id=group_id), wait_until="commit", timeout=60_000)
        graphql: list[str] = []
        deadline = time.monotonic() + self.load_timeout_s
        while True:
            page.wait_for_timeout(1000)
            if _looks_logged_out(page):
                self._save_debug(page, "login")
                raise LoginRequiredError("FB 登入失效（被導到登入頁或安全驗證頁）")
            # 一開始的幾篇貼文放在網頁裡的 <script type="application/json">
            embedded = _embedded_json(page)
            graphql.extend(_drain(responses))
            posts = parse_payloads(embedded + graphql, group_id)
            if posts or time.monotonic() > deadline:
                break
        for _ in range(self.max_scrolls):
            if sum(1 for pid in posts if pid in known_ids) >= 3:
                break
            _scroll_down(page)
            page.wait_for_timeout(self.scroll_wait_ms)
            graphql.extend(_drain(responses))
            posts = parse_payloads(embedded + graphql, group_id)
        if not posts:
            self._save_debug(page, "empty")
        return posts


def _scroll_down(page) -> None:
    """把滑鼠移到動態消息中間往下捲；畫面沒動的話，就直接跳到目前的最下面。"""
    before = page.evaluate("window.scrollY")
    page.mouse.move(640, 500)
    page.mouse.wheel(0, 5000)
    page.wait_for_timeout(300)
    if page.evaluate("window.scrollY") == before:
        page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")


def _embedded_json(page) -> list[str]:
    try:
        return page.locator('script[type="application/json"]').all_text_contents()
    except Exception:  # 網頁正在跳轉
        return []


def _drain(responses: list) -> list[str]:
    texts = []
    for r in responses:
        try:
            texts.append(r.text())
        except Exception:
            continue
    responses.clear()
    return texts


def _looks_logged_out(page) -> bool:
    url = page.url
    if any(key in url for key in ("/login", "checkpoint", "two_step_verification", "/recover")):
        return True
    try:
        return page.locator('input[name="pass"]').count() > 0
    except Exception:  # 網頁正在跳轉
        return False


def login_interactive(state_path: Path, timeout_min: int = 10) -> None:
    """第一次使用：開一個看得到的瀏覽器，讓使用者自己登入 FB，存下登入狀態（不存密碼）。

    偵測到登入成功（有 c_user cookie，而且不在登入或驗證頁）就自動存檔、關閉瀏覽器。
    """
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright

    state_path.parent.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(locale="zh-TW", timezone_id="Asia/Taipei")
        page = context.new_page()
        page.goto("https://www.facebook.com/", wait_until="domcontentloaded", timeout=60_000)
        print("請在打開的瀏覽器登入 Facebook，登入成功後會自動存檔並關閉。", flush=True)
        deadline = time.monotonic() + timeout_min * 60
        try:
            while not _logged_in(context, page):
                if time.monotonic() > deadline:
                    raise SystemExit(f"等了 {timeout_min} 分鐘還沒登入完成，請再執行一次 login-fb")
                page.wait_for_timeout(2000)
            page.wait_for_timeout(3000)  # 等 FB 把其他 cookie 寫完
            context.storage_state(path=str(state_path))
            user_agent = page.evaluate("navigator.userAgent")
        except PlaywrightError:
            raise SystemExit("瀏覽器被關掉了，登入沒有完成，請再執行一次 login-fb")
        state_path.with_name(USER_AGENT_FILE).write_text(user_agent, encoding="utf-8")
        browser.close()
    print(f"已存下登入狀態：{state_path}")


def _logged_in(context, page) -> bool:
    from playwright.sync_api import Error as PlaywrightError

    try:
        if not any(c["name"] == "c_user" for c in context.cookies("https://www.facebook.com")):
            return False
        return not _looks_logged_out(page)
    except PlaywrightError:  # 頁面正在跳轉
        return False


class JsonFileFetcher:
    """測試模式：從 JSON 檔讀貼文。"""

    name = "fetch_group_posts（測試模式）"

    def __init__(self, path: Path):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.reference_now = datetime.fromisoformat(data["reference_now"])
        self.posts = [
            Post(
                post_id=p["post_id"],
                group_id=p["group_id"],
                created_at=datetime.fromisoformat(p["created_at"]),
                text=p["text"],
                url=p.get("url") or f"https://www.facebook.com/groups/{p['group_id']}/posts/{p['post_id']}/",
                image_urls=p.get("image_urls", []),
            )
            for p in data["posts"]
        ]
        self.extra = {p["post_id"]: p for p in data["posts"]}  # 測試用的附加欄位（例如模擬使用者輸入）

    @property
    def group_ids(self) -> list[str]:
        return sorted({p.group_id for p in self.posts})

    def fetch(self, group_id: str, known_ids: set[str]) -> list[Post]:
        posts = [p for p in self.posts if p.group_id == group_id]
        return sorted(posts, key=lambda p: p.created_at, reverse=True)
