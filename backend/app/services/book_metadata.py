"""Normalize source metadata before filtering, saving or reusing old source tags."""

import re
from collections.abc import Iterable
from html import unescape
from typing import Any

from app.services.book_title import is_identity_tag, normalize_title


# A whole detail card can be the result of a single Legado field rule. Keep
# field boundaries so that removing "作者：" never turns the name into a tag.
AUTHOR_LABEL = r"(?:作\s*者|著\s*者|原著|[笔筆]名|author)"
TAG_LABEL = r"(?:分\s*[类類]|[类類]\s*[别別型]|[标標]\s*[签籤]|[关關][键鍵][词詞]|tags?|genres?|category)"
METADATA_FIELD = re.compile(
    rf"(?:(?P<author>{AUTHOR_LABEL})|(?P<tag>{TAG_LABEL})|"
    r"(?:[书書]\s*名|作品名|字\s*[数數]|[状狀]\s*[态態]|(?:最后|最後|最近)?更新(?:[时時][间間])?|"
    r"最新(?:章[节節])?|(?:作品|[内內]容)?[简簡]介|[点點][击擊]|收藏|人[气氣]|[评評]分|"
    r"阅读量|[发發]布[时時][间間]|[发發]帖人|上传者|status|title))\s*[:：]", re.I,
)
_PLACEHOLDERS = {
    "unknown", "null", "undefined", "none", "n/a", "nan", "未知", "未知作者", "作者未知",
    "暂无", "暫無", "暂无作者", "暫無作者", "无", "無", "不详", "不詳", "更多", "首页", "首頁",
    "最新章节", "最新章節", "目录", "目錄", "开始阅读", "開始閱讀", "加入书架", "加入書架",
    "连载", "連載", "连载中", "連載中", "更新中", "完结", "完結", "已完结", "已完結", "完本", "全本",
    "著", "作者", "作 者", "著者", "书名", "書名", "字数", "字數", "状态", "狀態", "简介", "簡介",
    "分类", "分類", "类别", "類別", "类型", "類型", "标签", "標籤",
}
_TAG_NOISE = _PLACEHOLDERS | {
    "tags", "tag", "书库", "書庫", "论坛", "论坛帖子", "帖子", "书源", "书籍",
    "最新章节列表", "全文阅读", "免费阅读", "阅读更多", "书友正在看", "大家都在看", "上一章", "下一章",
    "返回目录", "小说", "小說", "本站", "免费小说", "在线阅读", "全文免费阅读", "手机阅读",
    "全文閱讀", "免費閱讀", "在線閱讀", "全文免費閱讀", "全文", "作品", "全部", "全部小说", "推荐", "最新更新",
}
_COUNTER = re.compile(
    r"(?:[\d,.]+\s*[万萬千亿億kw]?\s*(?:字|章|次|人|[点點][击擊])?"
    r"|\d{2,4}[-./年]\d{1,2}[-./月]\d{1,2}日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?"
    r"|\d{1,2}:\d{2}(?::\d{2})?|第\s*[\d一二三四五六七八九十百千]+\s*[章回节節].*)", re.I,
)
_GARBAGE = re.compile(r"(?:https?://|www\.|javascript:|[<>{}]|\[object Object\]|\ufffd)", re.I)
_STATS_TAIL = re.compile(
    r"(?:\s+|[（(])(?:共?\s*[\d,.]+\s*[万萬千亿億kw]?\s*(?:字|章)|[连連][载載]中?|已?完[结結]|完本)"
    r"(?:[）)]|\s|$).*$", re.I,
)


def _values(raw: Any, keys: tuple[str, ...]) -> Iterable[str]:
    """Read strings or named JSON objects without serializing objects as labels."""
    if isinstance(raw, (list, tuple)):
        for item in raw:
            yield from _values(item, keys)
    elif isinstance(raw, dict):
        for key in keys:
            if raw.get(key):
                yield from _values(raw[key], keys)
                break
    elif isinstance(raw, str):
        yield unescape(raw).replace("\u200b", "").replace("\ufeff", "").strip()


def clean_source_author(raw: Any, *, markers: Iterable[str] = (), title: str = "") -> str:
    """Keep the first credible credit in document order, including short pen names."""
    for text in _values(raw, ("name", "authorName")):
        byline = next((m for m in METADATA_FIELD.finditer(text) if m.lastgroup == "author"), None)
        if byline:
            text = text[byline.end():].lstrip()
            end = METADATA_FIELD.search(text)
            if end:
                text = text[:end.start()]
        for line in text.splitlines():
            field = METADATA_FIELD.search(line)
            if field:
                line = line[:field.start()]
            if len(line) > 240 or _GARBAGE.search(line):
                continue
            line = _STATS_TAIL.sub("", line)
            line = re.sub(r"\s+", " ", line).strip(" -_|/／，,；;·")
            line = re.sub(r"^(?:作\s*者|著者)\s+", "", line)
            line = re.split(
                r"\s+(?:字[数數]|[状狀][态態]|分[类類]|[类類][别別]|更新|最新章[节節])\s*", line, maxsplit=1,
            )[0]
            for marker in markers:
                if marker:
                    line = re.sub(rf"(?:^|\s*[-_|]\s*|\s+){re.escape(marker)}.*$", "", line, flags=re.I)
            line = re.sub(r"(?:\s+(?:著|所著|编著|著作)|[（(]著[）)])$", "", line).strip()
            if (not line or len(line) > 100 or line.lower() in _PLACEHOLDERS
                    or not any(ch.isalpha() for ch in line) or _COUNTER.fullmatch(line)
                    or re.search(r"[:：。！？]|最新章[节節]|(?:全文|免费|免費|在线|在線)[阅閱][读讀]", line)
                    or (title and normalize_title(line) == normalize_title(title))):
                continue
            return line
    return ""


def split_kind_text(raw: Any) -> list[str]:
    """Keep only unlabelled values and the category/tag fields on a detail card."""
    parts = []
    for text in _values(raw, ("name", "tagName", "categoryName")):
        start = 0
        keep = True
        for match in METADATA_FIELD.finditer(text):
            if keep:
                parts.append(text[start:match.start()])
            keep = match.lastgroup == "tag"
            start = match.end()
        if keep:
            parts.append(text[start:])

    tags = []
    for part in parts:
        for value in re.split(r"[,，、;；\r\n|｜]+", part):
            value = value.strip()
            if _GARBAGE.search(value) or value.lower() in _PLACEHOLDERS or _COUNTER.fullmatch(value):
                continue
            for token in re.split(
                r"[#＃]+|(?<![a-zA-Z])[/／]|[/／](?![a-zA-Z])|(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fffA-Za-z])",
                value,
            ):
                tag = _STATS_TAIL.sub("", token.strip()).strip("【】[]").strip()
                if tag and tag.lower() not in _TAG_NOISE and not _COUNTER.fullmatch(tag):
                    tags.append(tag)
    return tags


def clean_source_tags(
    tags: Iterable[str], title: str, author: str, *, markers: Iterable[str] = (), extra_noise: Iterable[str] = (),
) -> list[str]:
    """Apply the same checks to fresh, discovery and retained source labels."""
    noise = {normalize_title(v) for v in extra_noise if v}
    seen: set[str] = set()
    result = []
    for raw in tags:
        for tag in split_kind_text(raw):
            key = tag.lower()
            if (key in seen or len(tag) > 20 or normalize_title(tag) in noise
                    or (tag != "18+" and not any(c.isalpha() for c in tag))
                    or is_identity_tag(tag, title, author)
                    or re.search(r"[:：。！？]|排行(?:榜)?$|(?:月|周|日|总|總|推荐|人氣|人气)榜$", tag)
                    or any(marker and marker.lower() in key for marker in markers)):
                continue
            result.append(tag)
            seen.add(key)
    return result
