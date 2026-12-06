"""解析 Facebook 載入社團時傳回來的資料。

FB 網頁畫面上的時間文字被故意打亂，很難直接抓；但載入貼文時，背後傳回來的 JSON
裡就有每篇貼文的 ID、發文時間、內文和照片網址。這個檔案負責從這些 JSON 找出貼文。

實測（2026/10/20，偶像學園交換買賣社）看到的位置：
- 貼文物件：__typename == "Story"，有 post_id
- 發文時間：story.creation_time（Unix 秒數）
- 內文：story.comet_sections.content.story.message.text
- 貼文網址：story.comet_sections.context_layout.story.comet_sections.metadata[].story.url
- 多張照片：attachments[].styles.attachment.all_subattachments.nodes[].media.viewer_image.uri
- 單張照片：attachments[].styles.attachment.media.photo_image.uri
FB 改版時位置可能會變，所以找不到固定位置時，會改成在整個物件裡搜尋。
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any, Iterable, Iterator

from .config import TZ
from .models import Post

_GROUP_IN_URL = re.compile(r"/groups/(\d+)/")


def iter_json_objects(text: str) -> Iterator[Any]:
    """FB 一次回傳好幾行 JSON，每行一個物件。逐行解析，壞掉的行跳過。"""
    if not text:
        return
    text = text.removeprefix("for (;;);")
    try:  # 整段就是一個 JSON（網頁裡的 <script> 資料）
        yield json.loads(text)
        return
    except json.JSONDecodeError:
        pass
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


def _find_stories(obj: Any, depth: int = 0) -> Iterator[dict]:
    if depth > 120 or not isinstance(obj, (dict, list)):
        return
    if isinstance(obj, dict):
        post_id = obj.get("post_id")
        if obj.get("__typename") == "Story" and isinstance(post_id, str) and post_id.isdigit():
            yield obj
        children = obj.values()
    else:
        children = obj
    for child in children:
        yield from _find_stories(child, depth + 1)


def _dig(obj: Any, *path: str | int) -> Any:
    for key in path:
        if isinstance(key, int):
            if not isinstance(obj, list) or len(obj) <= key:
                return None
        elif not isinstance(obj, dict):
            return None
        obj = obj[key] if isinstance(key, int) else obj.get(key)
    return obj


def _find_key(obj: Any, key: str, depth: int = 0) -> Any:
    """在整個物件裡找第一個叫 key 的欄位（備用方法）。"""
    if depth > 120:
        return None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        children = obj.values()
    elif isinstance(obj, list):
        children = obj
    else:
        return None
    for child in children:
        found = _find_key(child, key, depth + 1)
        if found is not None:
            return found
    return None


def _story_text(story: dict) -> str:
    text = _dig(story, "comet_sections", "content", "story", "message", "text")
    if isinstance(text, str):
        return text
    message = _dig(story, "message")
    if isinstance(message, dict) and isinstance(message.get("text"), str):
        return message["text"]
    message = _find_key(story, "message")
    if isinstance(message, dict) and isinstance(message.get("text"), str):
        return message["text"]
    return ""


def _story_url(story: dict) -> str | None:
    metadata = _dig(story, "comet_sections", "context_layout", "story", "comet_sections", "metadata")
    if isinstance(metadata, list):
        for item in metadata:
            url = _dig(item, "story", "url")
            if isinstance(url, str) and "/posts/" in url:
                return url
    url = _dig(story, "comet_sections", "content", "story", "comet_sections", "message", "story", "url")
    if isinstance(url, str):
        return url
    url = story.get("url")
    return url if isinstance(url, str) else None


def _image_from_media(media: Any) -> str | None:
    if not isinstance(media, dict):
        return None
    for key in ("viewer_image", "photo_image", "image"):
        uri = _dig(media, key, "uri")
        if isinstance(uri, str):
            return uri
    return None


def _story_images(story: dict) -> list[str]:
    """只拿貼文附的照片，不拿頭像。"""
    attachments = story.get("attachments")
    if not isinstance(attachments, list):
        attachments = _dig(story, "comet_sections", "content", "story", "attachments") or []
    urls: list[str] = []
    for att in attachments:
        attachment = _dig(att, "styles", "attachment")
        if not isinstance(attachment, dict):
            continue
        nodes = _dig(attachment, "all_subattachments", "nodes")
        if isinstance(nodes, list):
            for node in nodes:
                uri = _image_from_media(_dig(node, "media"))
                if uri:
                    urls.append(uri)
        uri = _image_from_media(attachment.get("media"))
        if uri:
            urls.append(uri)
    return list(dict.fromkeys(urls))  # 去掉重複，保留順序


def story_to_post(story: dict, default_group_id: str) -> Post | None:
    created = story.get("creation_time")
    if not isinstance(created, int):
        created = _find_key(story, "creation_time")
    if not isinstance(created, int):
        return None
    post_id = story["post_id"]
    url = _story_url(story)
    match = _GROUP_IN_URL.search(url or "")
    group_id = match.group(1) if match else default_group_id
    if not url:
        url = f"https://www.facebook.com/groups/{group_id}/posts/{post_id}/"
    return Post(
        post_id=post_id,
        group_id=group_id,
        created_at=datetime.fromtimestamp(created, TZ),
        text=_story_text(story),
        url=url.split("?")[0],
        image_urls=_story_images(story),
    )


def parse_payloads(texts: Iterable[str], default_group_id: str) -> dict[str, Post]:
    """把所有回傳資料裡的貼文找出來。同一篇出現好幾次時，留資料最完整的那份。"""
    posts: dict[str, Post] = {}
    for text in texts:
        for obj in iter_json_objects(text):
            for story in _find_stories(obj):
                post = story_to_post(story, default_group_id)
                if post is None:
                    continue
                old = posts.get(post.post_id)
                if old is None or (len(post.text), len(post.image_urls)) > (len(old.text), len(old.image_urls)):
                    posts[post.post_id] = post
    return posts
