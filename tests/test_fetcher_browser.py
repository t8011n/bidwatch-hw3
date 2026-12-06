"""測試：用真的瀏覽器（Playwright）打開一個本機假社團網頁，確認抓貼文 Tool 整條流程可以跑。

假網頁模仿 FB 的行為：一開始的貼文放在 <script type="application/json">，往下捲時用
/api/graphql/ 載入更多貼文。容器裡有裝 Chromium 就會執行；沒有瀏覽器的環境會自動略過。
"""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bidwatch.tools.fetch_posts_tool import FacebookFetcher, LoginRequiredError

GROUP = "577859725936305"
BASE_TS = 1792540800  # 2026-10-21 08:00（台灣時間）


def story(i):
    pid = f"8{i:015d}"
    return {
        "__typename": "Story",
        "post_id": pid,
        "creation_time": BASE_TS - i * 600,
        "comet_sections": {
            "content": {"story": {"message": {"text": f"#競標 測試貼文 {i}"}}},
            "context_layout": {
                "story": {"comet_sections": {"metadata": [{"story": {"url": f"https://www.facebook.com/groups/{GROUP}/posts/{pid}/?x=1"}}]}}
            },
        },
        "attachments": [{"styles": {"attachment": {"media": {"photo_image": {"uri": f"https://scontent.example/{i}.jpg"}}}}}],
    }


def make_server(logged_in=True, empty=False):
    state = {"page": 0}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, body: bytes, content_type: str):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            state["user_agent"] = self.headers.get("User-Agent", "")
            if not logged_in:
                html = '<html><body><form><input name="email"><input name="pass" type="password"></form></body></html>'
                return self._send(html.encode(), "text/html; charset=utf-8")
            first = json.dumps({"require": [[{"__bbox": {"result": {"data": {"node": {} if empty else story(0)}}}}]]})
            html = f"""<!doctype html><html><head><meta charset="utf-8"></head><body style="height:30000px">
<script type="application/json">{first}</script>
<script>
let loading = false;
window.addEventListener('scroll', async () => {{
  if (loading) return; loading = true;
  await fetch('/api/graphql/', {{method: 'POST', body: 'q'}});
  document.body.style.height = (parseInt(document.body.style.height) + 20000) + 'px';
  loading = false;
}});
</script></body></html>"""
            self._send(html.encode(), "text/html; charset=utf-8")

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            state["page"] += 1
            start = 1 + (state["page"] - 1) * 3
            edges = [] if empty else [{"node": story(i)} for i in range(start, start + 3)]
            body = json.dumps({"data": {"node": {"group_feed": {"edges": edges}}}}) + "\n" + json.dumps({"label": "x"})
            self._send(body.encode(), "application/json")

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port, state


@pytest.fixture
def fetcher_factory(tmp_path):
    pytest.importorskip("playwright")
    servers = []

    def make(logged_in=True, max_scrolls=4, saved_user_agent=None, empty=False):
        server, port, state = make_server(logged_in, empty)
        servers.append(server)
        state_file = tmp_path / "fb_state.json"
        state_file.write_text('{"cookies": [], "origins": []}')
        if saved_user_agent:
            (tmp_path / "fb_user_agent.txt").write_text(saved_user_agent)
        fetcher = FacebookFetcher(
            state_file,
            max_scrolls=max_scrolls,
            scroll_wait_ms=700,
            group_url=f"http://127.0.0.1:{port}/groups/{{group_id}}/",
            debug_dir=tmp_path / "debug",
            load_timeout_s=3,
        )
        return fetcher, state

    yield make
    for server in servers:
        server.shutdown()


def _fetch_or_skip(fetcher, known):
    try:
        return fetcher.fetch(GROUP, known)
    except Exception as e:  # 沒有安裝瀏覽器的環境
        if "Executable doesn't exist" in str(e) or "Headless mode has been removed" in str(e):
            pytest.skip("這個環境沒有可用的 Chromium")
        raise


def test_browser_fetch_reads_embedded_and_scrolled_posts(fetcher_factory):
    fetcher, state = fetcher_factory()
    posts = _fetch_or_skip(fetcher, set())
    assert len(posts) == 1 + 4 * 3 and state["page"] == 4  # 第一篇在網頁裡，其他是捲動載入的
    assert posts[0].post_id == "8000000000000000"
    assert posts[0].url == f"https://www.facebook.com/groups/{GROUP}/posts/8000000000000000/"
    assert posts[0].image_urls == ["https://scontent.example/0.jpg"]
    assert all(a.created_at > b.created_at for a, b in zip(posts, posts[1:]))  # 新的在前面
    assert "HeadlessChrome" not in state["user_agent"]  # 不要讓 FB 一看就知道是自動程式


def test_browser_uses_user_agent_saved_at_login(fetcher_factory):
    mac_ua = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/99.0.0.0 Safari/537.36"
    fetcher, state = fetcher_factory(max_scrolls=0, saved_user_agent=mac_ua)
    _fetch_or_skip(fetcher, set())
    # 沿用登入時的 User-Agent，只有版本號換成容器裡瀏覽器的版本
    assert state["user_agent"].startswith("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)")
    assert "Chrome/99.0.0.0" not in state["user_agent"] and state["user_agent"].endswith(".0.0.0 Safari/537.36")


def test_browser_fetch_stops_at_known_posts(fetcher_factory):
    fetcher, state = fetcher_factory(max_scrolls=6)
    known = {f"8{i:015d}" for i in range(4, 10)}
    _fetch_or_skip(fetcher, known)
    assert state["page"] == 2  # 看到 3 篇看過的貼文就停，不會捲滿 6 次


def test_browser_detects_login_page(fetcher_factory):
    fetcher, _ = fetcher_factory(logged_in=False)
    with pytest.raises(LoginRequiredError):
        _fetch_or_skip(fetcher, set())
    assert sorted(p.suffix for p in fetcher.debug_dir.iterdir()) == [".html", ".png"]  # 存下截圖方便除錯


def test_browser_saves_screenshot_when_no_posts(fetcher_factory):
    fetcher, _ = fetcher_factory(max_scrolls=1, empty=True)
    assert _fetch_or_skip(fetcher, set()) == []
    saved = sorted(p.name for p in fetcher.debug_dir.iterdir())
    assert len(saved) == 2 and saved[0].endswith("-empty.html") and saved[1].endswith("-empty.png")
