"""測試：從 FB 回傳資料找出貼文（資料結構仿照 2026/10/20 實測看到的格式，內容是假的）。"""

import json

from bidwatch.fb_parser import iter_json_objects, parse_payloads

GROUP = "577859725936305"


def story(post_id, ts, text, photos=(), single=None):
    s = {
        "__typename": "Story",
        "post_id": post_id,
        "creation_time": ts,
        "comet_sections": {
            "content": {
                "story": {
                    "message": {"text": text},
                    "actors": [{"name": "某賣家", "profile_picture": {"uri": "https://scontent.example/profile.jpg"}}],
                }
            },
            "context_layout": {
                "story": {
                    "comet_sections": {
                        "metadata": [
                            {"story": {"creation_time": ts, "url": f"https://www.facebook.com/groups/{GROUP}/posts/{post_id}/?__cft__=abc"}}
                        ]
                    }
                }
            },
        },
        "attachments": [],
    }
    if photos:
        nodes = [{"media": {"viewer_image": {"uri": u, "width": 960}, "image": {"uri": u + "?small"}}} for u in photos]
        s["attachments"].append({"styles": {"attachment": {"all_subattachments": {"count": len(nodes), "nodes": nodes}}}})
    if single:
        s["attachments"].append({"styles": {"attachment": {"media": {"photo_image": {"uri": single, "width": 720}}}}})
    return s


def graphql_payload(*stories):
    lines = [json.dumps({"data": {"node": {"group_feed": {"edges": [{"node": stories[0]}]}}}})]
    lines += [json.dumps({"label": "GroupFeed$stream", "data": {"node": s}}) for s in stories[1:]]
    lines.append("這行不是 JSON")
    return "\n".join(lines)


def test_parse_posts_time_text_url_and_photos():
    payload = graphql_payload(
        story("111", 1761000000, "#競標\n10/24 21:00 結標", photos=["https://scontent.example/a.jpg", "https://scontent.example/b.jpg"]),
        story("222", 1761003600, "#售 一張 100", single="https://scontent.example/c.jpg"),
    )
    posts = parse_payloads([payload], GROUP)
    assert set(posts) == {"111", "222"}
    p = posts["111"]
    assert p.text.startswith("#競標")
    assert p.created_at.isoformat() == "2025-10-21T06:40:00+08:00"  # Unix 秒數轉成台灣時間
    assert p.url == f"https://www.facebook.com/groups/{GROUP}/posts/111/"  # 去掉追蹤參數
    assert p.image_urls == ["https://scontent.example/a.jpg", "https://scontent.example/b.jpg"]  # 不含頭像
    assert posts["222"].image_urls == ["https://scontent.example/c.jpg"]
    assert p.group_id == GROUP


def test_same_post_twice_keeps_the_complete_one():
    short = story("333", 1761000000, "#競標")
    full = story("333", 1761000000, "#競標\n起標 100\n10/25 22:00 結標", photos=["https://scontent.example/x.jpg"])
    posts = parse_payloads([graphql_payload(short), graphql_payload(full)], GROUP)
    assert posts["333"].text.endswith("結標")
    assert posts["333"].image_urls == ["https://scontent.example/x.jpg"]


def test_story_without_time_is_skipped():
    s = story("444", 1761000000, "沒有時間的貼文")
    del s["creation_time"]
    del s["comet_sections"]["context_layout"]
    assert parse_payloads([graphql_payload(s)], GROUP) == {}


def test_iter_json_objects_handles_prefix_and_whole_json():
    assert list(iter_json_objects('for (;;);{"a": 1}')) == [{"a": 1}]
    assert list(iter_json_objects('{"a": 1}\n{"b": 2}')) == [{"a": 1}, {"b": 2}]
    assert list(iter_json_objects("")) == []
