"""Resolve a self-referencing TOC on a page with one structured article."""

import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from app.crawler.base import RemoteChapter


@dataclass(frozen=True)
class Article:
    title: str
    author: str
    lines: list[str]


_BYLINE = re.compile(r"(?:作\s*者|著者|原著|author)\s*[:：]\s*(.{1,60})$", re.I)
_PART = re.compile(r"\s*([（(]\s*\d{1,4}\s*/\s*\d{1,4}\s*[）)])\s*$")
_NUMBER = r"[零〇一二三四五六七八九十百千两兩\d]{1,7}"
_HEADING = re.compile(
    rf"^(?:[（(【]?\s*第\s*{_NUMBER}\s*[章节節回話话](?![说說])[）)】]?|[（(]{_NUMBER}[）)])"
    r"(?:[\s:：、.．\-—]*[^，。！？,!?；;]{0,32})$"
)


def use_article_body(rules: object) -> bool:
    """Only replace missing rules or JavaScript slicing the entire document."""
    if not rules:
        return True
    if not isinstance(rules, dict) or any(
        rules.get(k) for k in ("nextContentUrl", "sourceRegex", "replaceRegex")
    ):
        return False
    content = str(rules.get("content") or "").strip()
    if not content:
        return True
    return (
        content.startswith(("@js:", "<js>"))
        and ".search(" in content and ".substring(" in content
        and not re.search(r"\.(?:select|querySelector|getElementById|getString|getElements)\s*\(", content)
    )


def read_article(soup: BeautifulSoup, raw_name: str, url: str) -> Article | None:
    # Only trust a unique, matching article. Multi-post archive pages, and
    # rules addressing other fields, keep the source's ordinary behaviour.
    entries = soup.select(".post > .entry, .post > .entry-content, article > .entry-content")
    if len(entries) != 1:
        return None
    entry = entries[0]
    heading = entry.parent.find(["h1", "h2"], recursive=False)
    if not heading:
        return None

    def compact(text: str) -> str:
        return re.sub(r"\s+", " ", text).strip()

    heading_text = compact(heading.get_text())
    if not heading_text or not raw_name or heading_text != compact(raw_name.splitlines()[0]):
        return None
    title = heading_text
    author = ""
    byline = _BYLINE.search(title)
    if byline and byline.start():
        author = byline[1].strip()
        title = title[:byline.start()].rstrip(" -_|")
        part = _PART.search(author)
        if part:
            title += " " + part[1]
            author = author[:part.start()].strip()
    # A trailing instalment marker means stripping 《》 at the outer edges
    # would leave a dangling closing bracket.
    title = re.sub(r"^《([^》]+)》(?=\s*[（(]|\s*$)", r"\1", title)

    for node in entry.select(
        "script, style, iframe, noscript, ins, nav, aside, footer, .navigation, "
        ".postmetadata, .post-meta, .entry-footer, .advertisement, .ads, .ad, .related-posts"
    ):
        node.decompose()
    for image in entry.select("img"):
        src = (image.get("data-src") or image.get("data-original") or image.get("src") or "").strip()
        try:
            absolute = urljoin(url, src)
            valid = src and urlsplit(absolute).scheme in ("http", "https")
        except ValueError:
            valid = False
        if not valid:
            image.decompose()
            continue
        alt = compact(image.get("alt") or "").replace("]", "")
        image.replace_with(f"\n![{alt}]({absolute})\n")
    # Preserve inline emphasis, paragraph boundaries and explicit line breaks.
    for node in entry.select("br"):
        node.replace_with("\n")
    for node in entry.select("p, div, h1, h2, h3, h4, pre, li"):
        node.insert_before("\n")
        node.insert_after("\n")
    lines = [s.strip() for s in entry.get_text().splitlines() if s.strip()]
    if lines and compact(lines[0]) in (title, heading_text):
        lines.pop(0)
    for index, line in enumerate(lines[:6]):
        if len(line) > 100:
            break
        labelled = _BYLINE.fullmatch(line)
        if labelled and (not author or author == _PART.sub("", labelled[1]).strip()):
            author = _PART.sub("", labelled[1]).strip()
            lines.pop(index)
            break
    return Article(title, author, lines)


def article_chapters(article: Article, url: str, book_title: str) -> list[RemoteChapter]:
    """Use explicit standalone headings only. Never follow previous/next post links."""
    lines = article.lines
    if not lines:
        raise ValueError("文章正文为空，请检查书源的正文规则")
    heads = [i for i, line in enumerate(lines) if len(line) <= 48 and _HEADING.fullmatch(line)]
    # A lone reference in the middle of a story or a list of chapter names
    # without bodies is not a TOC. Keep all introductory paragraphs.
    if (not heads or heads[0] > 5 or (len(heads) == 1 and heads[0] != 0)
            or any(b <= a + 1 for a, b in zip(heads, [*heads[1:], len(lines)]))):
        return [RemoteChapter(url, book_title, url, 1, inline_content="\n".join(lines))]
    chapters = []
    for number, (start, end) in enumerate(zip(heads, [*heads[1:], len(lines)]), 1):
        title = re.sub(r"\s+", " ", lines[start])
        body = lines[start + 1:end]
        if number == 1:
            body = lines[:start] + body
        # Keep the old first chapter ID. The fragment is an internal identifier,
        # never a URL to refetch once per chapter.
        key = url if number == 1 else f"{url}#section-{number}"
        chapters.append(RemoteChapter(key, title, url, number, inline_content="\n".join(body)))
    return chapters
