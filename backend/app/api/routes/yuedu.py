"""YueDu book source import API.

Endpoints:
- POST /api/yuedu/import   Import yuedu sources from URL or raw JSON
- POST /api/yuedu/preview  Preview what sources a URL would import
"""

import asyncio
import hashlib
import html
import json
import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, unquote, urljoin, urlsplit
from uuid import uuid4

from bs4 import BeautifulSoup

import httpx
from fastapi import APIRouter, Depends, HTTPException
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import naive_now
from app.core.database import get_db
from app.models import Cookie, CrawlTask, Source, SourceChange, User
from app.services.auth import get_current_user
from app.services.cookie_crypto import encrypt_cookie
from app.services.proxy_config import ProxyConfigError
from app.services.source_repository import (
    YCKCEO_LISTING_PATH,
    fetch_source_response as _fetch_response,
)

router = APIRouter(prefix="/yuedu", tags=["yuedu"])


_YCKCEO_HOSTS = ("yckceo.com", "yckceo.vip")
_MAX_IMPORT_LINKS = 512
_YCKCEO_CONTENT_ID_RE = re.compile(
    r"/yuedu/shuyuan/content/id/(\d+)\.html",
    re.IGNORECASE,
)


def _import_target(raw_url: str) -> tuple[str, bool]:
    """Unwrap one-click links without unescaping the target's own parameters."""
    url = raw_url.strip()
    no_ua = url.endswith("#requestWithoutUA")
    if url.lower().startswith(("yuedu://", "legado://")):
        params = parse_qs(urlsplit(url).query)
        url = (params.get("src") or [""])[0].strip()
        if not url:
            raise ValueError("一键导入链接缺少 src 参数。")
        # parse_qs already decoded one layer. Some older wrappers encode
        # the entire URL twice. Only those still have an escaped scheme.
        if url.lower().startswith(("https%3a", "http%3a")):
            url = unquote(url)
        no_ua = no_ua or url.endswith("#requestWithoutUA")
    url = url.split("#", 1)[0]
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("请填写 HTTP、HTTPS 或阅读的一键导入链接。")
    return url, no_ua


def _normalize_import_url(raw_url: str) -> str:
    return _import_target(raw_url)[0]


def _is_yckceo_host(host: str | None) -> bool:
    lowered = (host or "").lower()
    return any(
        lowered == item or lowered.endswith("." + item)
        for item in _YCKCEO_HOSTS
    )


def _source_last_update(config: Any) -> int:
    if not isinstance(config, dict):
        return 0
    try:
        return int(config.get("lastUpdateTime", 0))
    except (TypeError, ValueError):
        return 0


def _dedupe_sources(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Retain first-seen order and prefer a newer rule for the same source."""
    result: dict[str, dict[str, Any]] = {}
    for src in sources:
        if not isinstance(src, dict):
            continue
        src = _normalize_source_config(src)
        url = str(src.get("bookSourceUrl", "") or "").strip()
        if url and (url not in result or _source_last_update(src) > _source_last_update(result[url])):
            result[url] = src
    return list(result.values())


def _normalize_source_config(src: dict[str, Any]) -> dict[str, Any]:
    """Convert legacy yckceo/Legado source shapes to the current rule model."""
    if "searchList" in src:
        result = _convert_very_old_source(src)
    elif any(
        key in src
        for key in (
            "ruleSearchUrl",
            "ruleFindUrl",
            "ruleSearchList",
            "ruleFindList",
            "ruleBookName",
            "ruleBookContent",
            "ruleChapterList",
            "ruleContentUrl",
        )
    ):
        result = _convert_rule_flat_source(src)
    else:
        result = _rename_legacy_v3_source(src)
    return _normalize_rule_objects(result)


def _normalize_rule_objects(src: dict[str, Any]) -> dict[str, Any]:
    """Empty rule arrays from yckceo exports become empty dicts for the engine."""
    for key in (
        "ruleSearch",
        "ruleExplore",
        "ruleBookInfo",
        "ruleToc",
        "ruleContent",
    ):
        value = src.get(key)
        if isinstance(value, dict):
            continue
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict):
                src[key] = parsed
                continue
        src[key] = {}

    book_info = src.get("ruleBookInfo")
    if isinstance(book_info, dict):
        if "cover" in book_info and "coverUrl" not in book_info:
            book_info["coverUrl"] = book_info.pop("cover")
        if "catalogUrl" in book_info and "tocUrl" not in book_info:
            book_info["tocUrl"] = book_info.pop("catalogUrl")

    content_rules = src.get("ruleContent")
    if isinstance(content_rules, dict):
        if "nextContent" in content_rules and "nextContentUrl" not in content_rules:
            content_rules["nextContentUrl"] = content_rules.pop("nextContent")
        if "filter" in content_rules and "replaceRegex" not in content_rules:
            content_rules["replaceRegex"] = content_rules.pop("filter")
    return src


def _rename_legacy_v3_source(src: dict[str, Any]) -> dict[str, Any]:
    """Map the old v3 field names used by some yckceo exports to current ones."""
    if not any(
        key in src
        for key in (
            "searchRule",
            "exploreRule",
            "bookInfoRule",
            "tocRule",
            "contentRule",
            "bookListRule",
            "loginHeader",
        )
    ) and "enable" not in src:
        return src

    out = dict(src)
    renames = {
        "searchRule": "ruleSearch",
        "exploreRule": "ruleExplore",
        "bookInfoRule": "ruleBookInfo",
        "tocRule": "ruleToc",
        "contentRule": "ruleContent",
    }
    for old, new in renames.items():
        if old in out and new not in out:
            out[new] = out.pop(old)
    if "bookListRule" in out:
        book_list_rule = out.pop("bookListRule")
        if isinstance(book_list_rule, dict):
            if "ruleSearch" not in out:
                out["ruleSearch"] = book_list_rule
            elif "ruleExplore" not in out:
                out["ruleExplore"] = book_list_rule
    if "loginHeader" in out and not out.get("header"):
        out["header"] = out.pop("loginHeader")
    if "enable" in out and "enabled" not in out:
        out["enabled"] = out.pop("enable")
    return out


_LEGACY_RULE_KEYS = {
    "ruleSearchUrl",
    "ruleFindUrl",
    "ruleSearchList",
    "ruleSearchName",
    "ruleSearchAuthor",
    "ruleSearchIntroduce",
    "ruleSearchKind",
    "ruleSearchNoteUrl",
    "ruleSearchCoverUrl",
    "ruleSearchLastChapter",
    "ruleFindList",
    "ruleFindName",
    "ruleFindAuthor",
    "ruleFindIntroduce",
    "ruleFindKind",
    "ruleFindNoteUrl",
    "ruleFindCoverUrl",
    "ruleFindLastChapter",
    "ruleBookInfoInit",
    "ruleBookName",
    "ruleBookAuthor",
    "ruleIntroduce",
    "ruleBookKind",
    "ruleCoverUrl",
    "ruleBookLastChapter",
    "ruleChapterUrl",
    "ruleChapterList",
    "ruleChapterName",
    "ruleContentUrl",
    "ruleChapterUrlNext",
    "ruleBookContent",
    "ruleBookContentReplace",
    "ruleContentUrlNext",
    "ruleBookUrlPattern",
    "httpUserAgent",
    "serialNumber",
}


def _rule_dict(**kwargs: Any) -> dict[str, Any]:
    return {key: value for key, value in kwargs.items() if value is not None}


def _to_new_rule(old_rule: Any) -> str | None:
    """Ported from ImportOldData.toNewRule in the yuedu codebase."""
    if old_rule is None:
        return None
    old_rule = str(old_rule).strip()
    if not old_rule:
        return None

    new_rule = old_rule
    reverse = False
    allinone = False
    if new_rule.startswith("-"):
        reverse = True
        new_rule = new_rule[1:]
    if new_rule.startswith("+"):
        allinone = True
        new_rule = new_rule[1:]

    lowered = new_rule.lower()
    needs_adaptation = not (
        lowered.startswith("@css:")
        or lowered.startswith("@xpath:")
        or new_rule.startswith("//")
        or new_rule.startswith("##")
        or new_rule.startswith(":")
        or "@js:" in lowered
        or "<js>" in lowered
    )
    if needs_adaptation:
        if "#" in new_rule and "##" not in new_rule:
            new_rule = new_rule.replace("#", "##")
        if "|" in new_rule and "||" not in new_rule:
            if "##" in new_rule:
                parts = new_rule.split("##")
                if "|" in parts[0]:
                    new_rule = parts[0].replace("|", "||")
                    for item in parts[1:]:
                        new_rule += "##" + item
            else:
                new_rule = new_rule.replace("|", "||")
        if (
            "&" in new_rule
            and "&&" not in new_rule
            and "http" not in lowered
            and not new_rule.startswith("/")
        ):
            new_rule = new_rule.replace("&", "&&")

    if allinone:
        new_rule = "+" + new_rule
    if reverse:
        new_rule = "-" + new_rule
    return new_rule


_HEADER_PATTERN = re.compile(r"@Header:\{.+?\}", re.IGNORECASE)
_JS_PATTERN = re.compile(r"\{\{.+?\}\}", re.IGNORECASE)


def _to_new_url(old_url: Any) -> str | None:
    """Ported from ImportOldData.toNewUrl in the yuedu codebase."""
    if old_url is None:
        return None
    url = str(old_url).strip()
    if not url:
        return None
    if url.lower().startswith("<js>"):
        return (
            url.replace("=searchKey", "={{key}}")
            .replace("=searchPage", "={{page}}")
        )

    placeholders = {
        "{{key}}": "\x00key\x00",
        "{{page}}": "\x00page\x00",
        "{{page+1}}": "\x00page+1\x00",
        "{{page-1}}": "\x00page-1\x00",
    }
    for old, sentinel in placeholders.items():
        url = url.replace(old, sentinel)

    options: dict[str, Any] = {}
    header_match = _HEADER_PATTERN.search(url)
    if header_match:
        header = header_match.group()
        url = url.replace(header, "", 1)
        options["headers"] = header[len("@Header:") :]

    url_parts = url.split("|")
    url = url_parts[0]
    if len(url_parts) > 1 and "=" in url_parts[1]:
        options["charset"] = url_parts[1].split("=", 1)[1]

    js_list: list[str] = []
    for js_match in _JS_PATTERN.finditer(url):
        js_list.append(js_match.group())
        url = url.replace(js_list[-1], "${%d}" % (len(js_list) - 1), 1)

    url = url.replace("{", "<").replace("}", ">")
    url = url.replace("searchKey", "{{key}}")
    url = re.sub(r"<searchPage([-+]1)>", r"{{page\1}}", url)
    url = re.sub(r"searchPage([-+]1)", r"{{page\1}}", url)
    url = url.replace("searchPage", "{{page}}")
    for index, item in enumerate(js_list):
        url = url.replace(
            "${%d}" % index,
            item.replace("searchKey", "key").replace("searchPage", "page"),
        )

    url_parts = url.split("@")
    url = url_parts[0]
    if len(url_parts) > 1:
        options["method"] = "POST"
        options["body"] = "@".join(url_parts[1:])
    if options:
        url += "," + json.dumps(options, ensure_ascii=False, separators=(",", ":"))
    for old, sentinel in placeholders.items():
        url = url.replace(sentinel, old)
    return url


def _to_new_urls(old_urls: Any) -> str | None:
    """Ported from ImportOldData.toNewUrls in the yuedu codebase."""
    if old_urls is None:
        return None
    urls_text = str(old_urls).strip()
    if not urls_text:
        return None
    if urls_text.startswith("@js:") or urls_text.startswith("<js>"):
        return urls_text
    if "\n" not in urls_text and "&&" not in urls_text:
        return _to_new_url(urls_text)

    converted: list[str] = []
    for item in re.split(r"(?:&&|\r?\n)+", urls_text):
        new_url = _to_new_url(item)
        if new_url:
            converted.append(re.sub(r"\n\s*", "", new_url))
    return "\n".join(converted) if converted else None


def _ua_to_header(user_agent: Any) -> str | None:
    if not user_agent:
        return None
    return json.dumps(
        {"User-Agent": str(user_agent)},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _convert_rule_flat_source(src: dict[str, Any]) -> dict[str, Any]:
    """Ported from ImportOldData.fromOldBookSource in the yuedu codebase."""
    out = {
        key: value
        for key, value in src.items()
        if key not in _LEGACY_RULE_KEYS
    }
    out["bookSourceUrl"] = str(src.get("bookSourceUrl", "") or "")
    out["bookSourceName"] = str(src.get("bookSourceName", "") or "")
    for key in (
        "bookSourceGroup",
        "loginUrl",
        "loginUi",
        "loginCheckJs",
        "coverDecodeJs",
        "bookSourceComment",
    ):
        if src.get(key) is not None:
            out[key] = src[key]
    if src.get("ruleBookUrlPattern"):
        out["bookUrlPattern"] = src["ruleBookUrlPattern"]
    if src.get("serialNumber") is not None:
        out["customOrder"] = src["serialNumber"]
    header = _ua_to_header(src.get("httpUserAgent"))
    if header:
        out["header"] = header
    search_url = _to_new_url(src.get("ruleSearchUrl"))
    if search_url:
        out["searchUrl"] = search_url
    explore_url = _to_new_urls(src.get("ruleFindUrl"))
    if explore_url:
        out["exploreUrl"] = explore_url
    out["bookSourceType"] = (
        1 if str(src.get("bookSourceType", "")).upper() == "AUDIO" else 0
    )
    out["enabled"] = src.get("enable", True)
    out["enabledExplore"] = bool(explore_url)
    out.pop("enable", None)
    out["ruleSearch"] = _rule_dict(
        bookList=_to_new_rule(src.get("ruleSearchList")),
        name=_to_new_rule(src.get("ruleSearchName")),
        author=_to_new_rule(src.get("ruleSearchAuthor")),
        intro=_to_new_rule(src.get("ruleSearchIntroduce")),
        kind=_to_new_rule(src.get("ruleSearchKind")),
        bookUrl=_to_new_rule(src.get("ruleSearchNoteUrl")),
        coverUrl=_to_new_rule(src.get("ruleSearchCoverUrl")),
        lastChapter=_to_new_rule(src.get("ruleSearchLastChapter")),
    )
    out["ruleExplore"] = _rule_dict(
        bookList=_to_new_rule(src.get("ruleFindList")),
        name=_to_new_rule(src.get("ruleFindName")),
        author=_to_new_rule(src.get("ruleFindAuthor")),
        intro=_to_new_rule(src.get("ruleFindIntroduce")),
        kind=_to_new_rule(src.get("ruleFindKind")),
        bookUrl=_to_new_rule(src.get("ruleFindNoteUrl")),
        coverUrl=_to_new_rule(src.get("ruleFindCoverUrl")),
        lastChapter=_to_new_rule(src.get("ruleFindLastChapter")),
    )
    out["ruleBookInfo"] = _rule_dict(
        init=_to_new_rule(src.get("ruleBookInfoInit")),
        name=_to_new_rule(src.get("ruleBookName")),
        author=_to_new_rule(src.get("ruleBookAuthor")),
        intro=_to_new_rule(src.get("ruleIntroduce")),
        kind=_to_new_rule(src.get("ruleBookKind")),
        coverUrl=_to_new_rule(src.get("ruleCoverUrl")),
        lastChapter=_to_new_rule(src.get("ruleBookLastChapter")),
        tocUrl=_to_new_rule(src.get("ruleChapterUrl")),
    )
    out["ruleToc"] = _rule_dict(
        chapterList=_to_new_rule(src.get("ruleChapterList")),
        chapterName=_to_new_rule(src.get("ruleChapterName")),
        chapterUrl=_to_new_rule(src.get("ruleContentUrl")),
        nextTocUrl=_to_new_rule(src.get("ruleChapterUrlNext")),
    )
    content = _to_new_rule(src.get("ruleBookContent")) or ""
    if content.startswith("$") and not content.startswith("$."):
        content = content[1:]
    out["ruleContent"] = _rule_dict(
        content=content or None,
        replaceRegex=_to_new_rule(src.get("ruleBookContentReplace")),
        nextContentUrl=_to_new_rule(src.get("ruleContentUrlNext")),
    )
    return out


def _convert_very_old_source(src: dict[str, Any]) -> dict[str, Any]:
    """Best-effort conversion for old 2.x sources exported by yckceo."""
    out = dict(src)
    if "enable" in out and "enabled" not in out:
        out["enabled"] = out.pop("enable")
    if "headers" in out and isinstance(out["headers"], dict) and not out.get("header"):
        out["header"] = json.dumps(
            out.pop("headers"),
            ensure_ascii=False,
            separators=(",", ":"),
        )

    search_url = _to_new_url(out.get("searchUrl"))
    if search_url:
        out["searchUrl"] = search_url
    out["ruleSearch"] = _rule_dict(
        bookList=_to_new_rule(out.get("searchList")),
        name=_to_new_rule(out.get("searchName")),
        author=_to_new_rule(out.get("searchAuthor")),
        intro=_to_new_rule(out.get("searchIntro")),
        coverUrl=_to_new_rule(out.get("searchCover")),
        kind=_to_new_rule(out.get("searchKind")),
        bookUrl=_to_new_rule(out.get("searchDetailUrl")),
    )

    book_info = out.get("bookInfoRule")
    if isinstance(book_info, dict):
        toc_url = _to_new_rule(book_info.get("catalogUrl")) or _to_new_rule(
            out.get("bookDetailUrl")
        )
        out["ruleBookInfo"] = _rule_dict(
            init=_to_new_rule(book_info.get("init")),
            name=_to_new_rule(book_info.get("name")),
            author=_to_new_rule(book_info.get("author")),
            intro=_to_new_rule(book_info.get("intro")),
            coverUrl=_to_new_rule(book_info.get("cover")),
            lastChapter=_to_new_rule(book_info.get("lastChapter")),
            tocUrl=toc_url,
        )
    elif out.get("bookDetailUrl"):
        out["ruleBookInfo"] = _rule_dict(
            tocUrl=_to_new_rule(out.get("bookDetailUrl")),
        )

    catalog = out.get("catalogRule")
    if isinstance(catalog, dict):
        out["ruleToc"] = _rule_dict(
            chapterList=_to_new_rule(catalog.get("chapterList")),
            chapterName=_to_new_rule(catalog.get("chapterName")),
            chapterUrl=_to_new_rule(catalog.get("chapterUrl")),
        )

    content = out.get("contentRule")
    if isinstance(content, dict):
        raw_content = _to_new_rule(content.get("content"))
        if raw_content and raw_content.startswith("$") and not raw_content.startswith("$."):
            raw_content = raw_content[1:]
        out["ruleContent"] = _rule_dict(
            content=raw_content,
            nextContentUrl=_to_new_rule(content.get("nextContent")),
            replaceRegex=content.get("filter") or out.get("contentReplace"),
        )

    for key in (
        "searchList",
        "searchName",
        "searchAuthor",
        "searchCover",
        "searchIntro",
        "searchKind",
        "searchDetailUrl",
        "bookDetailUrl",
        "searchUrlNext",
        "contentReplace",
        "bookInfoRule",
        "catalogRule",
        "contentRule",
    ):
        out.pop(key, None)
    return out


def _parse_yckceo_listing_ids(soup: BeautifulSoup) -> list[str]:
    ids = [(node.get("value") or "").strip() for node in soup.select('input[name="ids[]"]')]
    return list(dict.fromkeys(value for value in ids if re.fullmatch(r"[0-9]+", value)))


def _parse_yckceo_content_ids(soup: BeautifulSoup) -> list[str]:
    ids = []
    for node in soup.select('a[href*="/yuedu/shuyuan/content/id/"]'):
        match = _YCKCEO_CONTENT_ID_RE.search(node.get("href", ""))
        if match:
            ids.append(match.group(1))
    return list(dict.fromkeys(ids))


def _collect_import_urls(soup: BeautifulSoup, page_url: str) -> list[str]:
    urls: list[str] = []
    json_input = soup.select_one("#jsonurl")
    if json_input:
        value = (json_input.get("value") or "").strip()
        if value:
            urls.append(urljoin(page_url, value))
    for node in soup.select("a[href]"):
        href = (node.get("href") or "").strip()
        lowered = href.lower()
        if lowered.startswith(("yuedu://", "legado://")):
            urls.append(href)
        elif any(marker in lowered for marker in (".json", "/json/", "jsons")):
            urls.append(urljoin(page_url, href))

    result = []
    for url in urls:
        try:
            _normalize_import_url(url)
        except ValueError:
            continue
        result.append(url)
    return result


def _source_links(parsed: Any, page_url: str) -> list[str]:
    if not isinstance(parsed, dict) or not isinstance(parsed.get("sourceUrls"), list):
        return []
    return [
        urljoin(page_url, child.strip())
        for child in parsed["sourceUrls"]
        if isinstance(child, str) and child.strip()
    ]


def _load_sources_from_html(
    text: str, page_url: str,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract inline rules or links for the caller's shared work list."""
    soup = BeautifulSoup(text, "lxml")
    parts = urlsplit(page_url)
    if _is_yckceo_host(parts.hostname) and parts.path.lower() == YCKCEO_LISTING_PATH:
        # Each row can also link to a single JSON file. Prefer one batch
        # per 100 IDs before inspecting any individual download links.
        ids = _parse_yckceo_listing_ids(soup) or _parse_yckceo_content_ids(soup)
        if ids:
            return [], [
                urljoin(page_url, "/yuedu/shuyuan/jsons?id=" + "-".join(ids[i:i + 100]))
                for i in range(0, len(ids), 100)
            ]

    # Detail pages embed the whole BookSource inside a <pre id="jsonpre">.
    for node in soup.select("#jsonpre, pre, textarea"):
        inner = (node.get_text() or "").strip().lstrip("\ufeff")
        if not inner:
            continue
        try:
            parsed = json.loads(inner)
        except json.JSONDecodeError:
            continue
        links = _source_links(parsed, page_url)
        if links:
            return [], links
        sources = _extract_sources(parsed)
        if sources:
            return sources, []
    return [], _collect_import_urls(soup, page_url)


def _parse_import_document(
    text: str, page_url: str = "",
) -> tuple[list[dict[str, Any]], list[str]]:
    stripped = text.strip().lstrip("\ufeff")
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        try:
            parsed = json.loads(html.unescape(stripped))
        except json.JSONDecodeError:
            parts = urlsplit(page_url)
            if _is_yckceo_host(parts.hostname) and parts.path == "/yuedu/shuyuan/jsons":
                raise ValueError("书源仓库的批量接口未返回有效 JSON，请检查仓库访问状态。") from None
            if "<" not in stripped:
                return [], []
            return _load_sources_from_html(stripped, page_url)
    links = _source_links(parsed, page_url)
    return ([], links) if links else (_extract_sources(parsed), [])


async def _fetch_import_links(urls: list[str]) -> list[dict[str, Any]]:
    """Walk nested repositories once in their original depth-first order."""
    pending = list(reversed(urls))
    seen: set[tuple[httpx.URL, bool]] = set()
    sources = []
    requests = 0
    while pending:
        url, no_ua = _import_target(pending.pop())
        key = (httpx.URL(url), no_ua)
        if key in seen:
            continue
        seen.add(key)
        # Even URLs with a fresh query on every cycle must terminate.
        requests += 1
        if requests > _MAX_IMPORT_LINKS:
            raise ValueError(f"导入链接超过 {_MAX_IMPORT_LINKS} 个，请检查循环引用或分批导入。")
        response = await _fetch_response(url, headers={"User-Agent": "null"} if no_ua else None)
        for hop in [*response.history, response]:
            seen.add((hop.url.copy_with(fragment=None), no_ua))
        items, children = _parse_import_document(response.text, str(response.url))
        sources.extend(items)
        pending.extend(reversed(children))
    return _dedupe_sources(sources)


async def _load_sources_from_text(text: str) -> list[dict[str, Any]]:
    stripped = text.strip().lstrip("\ufeff").strip()
    if stripped.lower().startswith(("http://", "https://", "yuedu://", "legado://")):
        return await _fetch_sources_from_url(stripped)
    sources, links = _parse_import_document(stripped)
    return await _fetch_import_links(links) if links else sources


async def _fetch_sources_from_url(url: str) -> list[dict[str, Any]]:
    return await _fetch_import_links([url])


class YueduImportRequest(BaseModel):
    url: str | None = None
    json_text: str | None = None
    is_r18: bool = False
    cookie: str | None = None
    scope: str = "personal"
    show_contributor: bool = True


class YueduImportResult(BaseModel):
    total: int
    imported: int
    skipped: int
    updated: int = 0
    sources: list[dict[str, Any]]
    status: str = "imported"
    approval_ids: list[str] = []


async def _load_import_sources(payload: YueduImportRequest) -> list[dict[str, Any]]:
    """Load sources from json_text, falling back to url when the text is not source data."""
    try:
        if payload.json_text:
            sources = await _load_sources_from_text(payload.json_text)
            if sources or not payload.url:
                return sources
            logger.warning("No sources in json_text, falling back to the supplied URL")
        if payload.url:
            return await _fetch_sources_from_url(payload.url)
    except ProxyConfigError as exc:
        raise HTTPException(503, str(exc)) from exc
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"书源仓库返回 HTTP {exc.response.status_code}，请检查链接或访问限制。") from exc
    except httpx.TimeoutException as exc:
        raise HTTPException(502, "请求书源仓库超时，请检查网络和代理设置。") from exc
    except httpx.TooManyRedirects as exc:
        raise HTTPException(502, "书源链接重定向次数过多，请检查仓库地址。") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, f"无法获取书源，请检查网络和代理设置（{type(exc).__name__}）。") from exc
    except httpx.InvalidURL as exc:
        raise HTTPException(400, "书源链接格式错误。") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    raise HTTPException(400, "请提供书源链接或书源 JSON。")


def _source_batches(
    sources: list[dict[str, Any]], owner_id: str | None,
) -> Iterator[dict[str, dict[str, Any]]]:
    """Bound SQL IN parameters and keep the repository order in the results."""
    for offset in range(0, len(sources), 500):
        yield {
            _make_source_id(src.get("bookSourceName", "Unknown"), src["bookSourceUrl"], owner_id): src
            for src in sources[offset:offset + 500]
        }


async def _submit_global_approvals(
    user: User,
    db: AsyncSession,
    sources_json: list[dict[str, Any]],
    is_r18: bool,
    show_contributor: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Create pending SourceChange rows for a non-admin global source submit."""
    results: list[dict[str, Any]] = []
    approval_ids: list[str] = []
    for batch in _source_batches(sources_json, None):
        source_ids = list(batch)
        existing = set(await db.scalars(select(Source.id).where(Source.id.in_(source_ids))))
        pending = await db.execute(
            select(SourceChange.source_id, SourceChange.id).where(
                SourceChange.source_id.in_(source_ids), SourceChange.status == "pending",
            )
        )
        pending_by_source = dict(pending.all())
        for source_id, src in batch.items():
            name = src.get("bookSourceName", "Unknown")
            base_url = src["bookSourceUrl"]
            if source_id in existing:
                results.append({"id": source_id, "name": name, "status": "skipped"})
                continue
            existing_change = pending_by_source.get(source_id)
            if existing_change:
                results.append({
                    "id": source_id,
                    "name": name,
                    "status": "pending",
                    "approval_id": existing_change,
                })
                approval_ids.append(existing_change)
                continue
            change = SourceChange(
                id=str(uuid4()),
                user_id=user.id,
                action="create",
                source_id=source_id,
                source_data={
                    "id": source_id,
                    "name": name,
                    "url": base_url,
                    "plugin_name": "yuedu",
                    "enabled": True,
                    "is_r18": is_r18,
                    "config": src,
                    "owner_id": None,
                    "submitter_id": user.id,
                    "show_contributor": show_contributor,
                },
                status="pending",
            )
            db.add(change)
            results.append({
                "id": source_id,
                "name": name,
                "status": "pending",
                "approval_id": change.id,
            })
            approval_ids.append(change.id)
    await db.commit()

    return results, approval_ids


@router.post("/import", response_model=YueduImportResult)
async def import_yuedu_sources(
    payload: YueduImportRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Import YueDu book sources from a URL or raw JSON text."""
    scope = payload.scope or "personal"
    is_admin = user.role in ("admin", "super_admin")
    owner_id = None if scope == "global" else user.id
    sources_json = await _load_import_sources(payload)

    if not sources_json:
        raise HTTPException(status_code=400, detail="No valid book sources found in the input")

    total = len(sources_json)
    if scope == "global" and not is_admin:
        results, approval_ids = await _submit_global_approvals(
            user,
            db,
            sources_json,
            payload.is_r18,
            payload.show_contributor,
        )
        return YueduImportResult(
            total=total,
            imported=len(approval_ids),
            skipped=sum(1 for item in results if item["status"] == "skipped"),
            updated=0,
            sources=results,
            status="pending_approval",
            approval_ids=approval_ids,
        )

    imported = 0
    updated = 0
    skipped = 0
    results: list[dict[str, Any]] = []

    cookie = (payload.cookie or "").strip()
    encrypted_cookie = encrypt_cookie(cookie) if cookie else None
    imported_at = naive_now()
    for batch in _source_batches(sources_json, owner_id):
        source_ids = list(batch)
        rows = await db.scalars(select(Source).where(Source.id.in_(source_ids)))
        existing_sources = {row.id: row for row in rows}
        cookies = {}
        if encrypted_cookie:
            stored = await db.scalars(select(Cookie).where(Cookie.source.in_(source_ids)))
            cookies = {row.source: row for row in stored}

        for source_id, src in batch.items():
            name = src.get("bookSourceName", "Unknown")
            base_url = src["bookSourceUrl"]
            # A re-import may refresh just the Cookie, even for an unchanged
            # rule. Commit both together so a failed write leaves neither half.
            if encrypted_cookie:
                if source_id in cookies:
                    stored_cookie = cookies[source_id]
                    stored_cookie.cookie_data = encrypted_cookie
                    if stored_cookie.expired_at and stored_cookie.expired_at <= imported_at:
                        stored_cookie.expired_at = None
                else:
                    db.add(Cookie(id=str(uuid4()), source=source_id, cookie_data=encrypted_cookie))
            existing = existing_sources.get(source_id)
            if existing:
                remote_ts = _source_last_update(src)
                local_ts = _source_last_update(existing.config)
                if remote_ts > local_ts:
                    existing.name = name
                    existing.url = base_url
                    existing.config = src
                    existing.is_r18 = payload.is_r18
                    existing.owner_id = owner_id
                    if existing.submitter_id is None:
                        existing.submitter_id = user.id
                    db.add(existing)
                    updated += 1
                    results.append({"id": source_id, "name": name, "status": "updated"})
                else:
                    skipped += 1
                    results.append({"id": source_id, "name": name, "status": "skipped"})
                continue

            source = Source(
                id=source_id,
                name=name,
                url=base_url,
                plugin_name="yuedu",
                enabled=True,
                is_r18=payload.is_r18,
                config=src,
                owner_id=owner_id,
                submitter_id=user.id if scope == "global" else None,
                show_contributor=payload.show_contributor if scope == "global" else True,
            )
            db.add(source)
            imported += 1
            results.append({"id": source_id, "name": name, "status": "imported", "bookshelf_url": None})

    await db.commit()

    # Bookshelf URLs are detected lazily during sync, so import stays fast.

    return YueduImportResult(
        total=total,
        imported=imported,
        skipped=skipped,
        updated=updated,
        sources=results,
    )


class YueduImportSyncRequest(BaseModel):
    url: str | None = None
    json_text: str | None = None
    is_r18: bool = False
    cookie: str | None = None
    discover: bool = True
    max_discover_pages: int = 3
    scope: str = "personal"
    show_contributor: bool = True
    exclude_tags: list[str] = Field(default_factory=list)
    exclude_categories: list[str] = Field(default_factory=list)


class YueduImportSyncResult(BaseModel):
    sources_total: int
    sources_imported: int
    sources_skipped: int
    sources_updated: int = 0
    books_synced: int
    chapters_downloaded: int
    books_discovered: int
    errors: list[dict[str, Any]]
    details: list[dict[str, Any]]


class YueduImportTaskResult(BaseModel):
    tasks: list[dict[str, Any]]


@router.post("/import-task", response_model=YueduImportTaskResult, status_code=202)
async def import_yuedu_sources_as_tasks(
    payload: YueduImportSyncRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Import sources and enqueue one crawl task per source for progress tracking."""
    import_result = await import_yuedu_sources(
        YueduImportRequest(
            url=payload.url,
            json_text=payload.json_text,
            is_r18=payload.is_r18,
            cookie=payload.cookie,
            scope=payload.scope,
            show_contributor=payload.show_contributor,
        ),
        user,
        db,
    )
    if import_result.status == "pending_approval":
        return YueduImportTaskResult(tasks=[])

    tasks: list[dict[str, Any]] = []
    if payload.discover:
        queued = []
        for src_info in import_result.sources:
            task = CrawlTask(
                id=str(uuid4()),
                source=src_info["id"],
                mode="discover_all",
                max_pages=payload.max_discover_pages,
                exclude_tags=[v.strip() for v in payload.exclude_tags if v.strip()],
                exclude_categories=[v.strip() for v in payload.exclude_categories if v.strip()],
                status="pending",
                user_id=user.id,
            )
            db.add(task)
            queued.append(task)
        await db.flush()
        for src_info, task in zip(import_result.sources, queued):
            tasks.append({
                "id": task.id,
                "task_id": task.id,
                "source_id": task.source,
                "source_name": src_info.get("name", task.source),
                "status": task.status,
                "max_pages": task.max_pages,
                "mode": task.mode,
                "started_at": task.started_at,
                "finished_at": task.finished_at,
                "error": task.error,
                "result": task.result,
                "progress": task.progress,
                "created_at": task.created_at,
            })
        await db.commit()

    return YueduImportTaskResult(tasks=tasks)


@router.post("/import-and-sync", response_model=YueduImportSyncResult)
async def import_and_sync_all(
    payload: YueduImportSyncRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Import yuedu sources and immediately sync all discovered books.

    This is the primary one-click workflow:
    1. Import all book sources from the URL/JSON
    2. If cookie provided, save it for each source
    3. For each source, sync bookshelf (needs cookie)
    4. For each source, discover books from explore/category pages
    5. Return comprehensive results
    """
    from uuid import uuid4
    from app.services.sync import SyncService

    # Step 1: Import sources
    import_result = await import_yuedu_sources(
        YueduImportRequest(
            url=payload.url,
            json_text=payload.json_text,
            is_r18=payload.is_r18,
            cookie=payload.cookie,
            scope=payload.scope,
            show_contributor=payload.show_contributor,
        ),
        user,
        db,
    )
    if import_result.status == "pending_approval":
        return YueduImportSyncResult(
            sources_total=import_result.total,
            sources_imported=0,
            sources_skipped=import_result.skipped,
            sources_updated=0,
            books_synced=0,
            chapters_downloaded=0,
            books_discovered=0,
            errors=[{"source": "global", "stage": "approval", "error": "pending approval"}],
            details=[],
        )

    result = YueduImportSyncResult(
        sources_total=import_result.total,
        sources_imported=import_result.imported,
        sources_skipped=import_result.skipped,
        sources_updated=import_result.updated,
        books_synced=0,
        chapters_downloaded=0,
        books_discovered=0,
        errors=[],
        details=[],
    )

    # Step 3 & 4: Sync bookshelf + discover for each imported source in parallel
    from app.core.config import sync_source_concurrency
    from app.core.database import SessionLocal

    async def _sync_source(src_info):
        source_id = src_info["id"]
        source_name = src_info.get("name", source_id)
        detail = {"source_id": source_id, "name": source_name, "sync": {}, "discover": {}}
        errors: list[dict[str, Any]] = []
        async with SessionLocal() as session:
            sync_service = SyncService(session)
            try:
                cookie_record = await session.scalar(
                    select(Cookie).where(Cookie.source == source_id)
                )
                if cookie_record:
                    shelf_result = await sync_service.sync_bookshelf(source_id)
                    synced = sum(
                        r.get("created_chapters", 0)
                        for r in shelf_result.get("results", [])
                        if isinstance(r, dict)
                    )
                    detail["sync"] = {
                        "books_found": shelf_result.get("total", 0),
                        "chapters_downloaded": synced,
                    }
                else:
                    detail["sync"] = {"skipped": "no cookie"}
            except Exception as exc:
                await session.rollback()
                detail["sync"] = {"error": str(exc)[:200]}
                errors.append({"source": source_id, "stage": "sync", "error": str(exc)[:200]})

            if payload.discover:
                try:
                    discover_result = await sync_service.discover_and_sync_all(
                        source_id,
                        max_pages=payload.max_discover_pages,
                        exclude_tags=payload.exclude_tags,
                        exclude_categories=payload.exclude_categories,
                    )
                    detail["discover"] = {
                        "pages_checked": discover_result["pages_checked"],
                        "books_found": discover_result["books_found"],
                        "books_synced": discover_result["books_synced"],
                        "books_failed": discover_result["books_failed"],
                        "chapters_created": discover_result["chapters_created"],
                    }
                except Exception as exc:
                    await session.rollback()
                    detail["discover"] = {"error": str(exc)[:200]}
                    errors.append({"source": source_id, "stage": "discover", "error": str(exc)[:200]})
        return detail, errors

    # One worker per source (see crawl_runner._worker_loop): each source keeps
    # its own request pacing, so syncing them all at once does not raise the
    # request rate any single site sees.
    concurrency = sync_source_concurrency()
    semaphore = asyncio.Semaphore(concurrency) if concurrency > 0 else None

    async def _limited(src_info):
        if semaphore is None:
            return await _sync_source(src_info)
        async with semaphore:
            return await _sync_source(src_info)

    outcomes = await asyncio.gather(
        *(_limited(src_info) for src_info in import_result.sources),
        return_exceptions=True,
    )
    for src_info, outcome in zip(import_result.sources, outcomes):
        if isinstance(outcome, BaseException):
            result.errors.append({
                "source": src_info["id"],
                "stage": "source",
                "error": str(outcome)[:200],
            })
            result.details.append({
                "source_id": src_info["id"],
                "name": src_info.get("name", src_info["id"]),
                "sync": {"error": str(outcome)[:200]},
                "discover": {},
            })
            continue
        detail, errors = outcome
        result.details.append(detail)
        result.errors.extend(errors)
        sync_info = detail.get("sync") or {}
        discover_info = detail.get("discover") or {}
        result.books_synced += sync_info.get("books_found", 0)
        result.chapters_downloaded += sync_info.get("chapters_downloaded", 0)
        result.chapters_downloaded += discover_info.get("chapters_created", 0)
        result.books_discovered += discover_info.get("books_found", 0)

    return result


@router.post("/preview")
async def preview_yuedu_sources(
    payload: YueduImportRequest,
    user: User = Depends(get_current_user),
):
    """Preview what sources a URL or JSON text would import without saving."""
    scope = payload.scope or "personal"
    sources_json = await _load_import_sources(payload)

    preview = []
    for src in sources_json:
        preview.append({
            "name": src.get("bookSourceName", "Unknown"),
            "url": src.get("bookSourceUrl", ""),
            "group": src.get("bookSourceGroup", ""),
            "is_r18": payload.is_r18,
            "type": _source_type_name(src.get("bookSourceType", 0)),
        })

    return {"count": len(preview), "sources": preview}


def _extract_sources(parsed: Any) -> list[dict[str, Any]]:
    """Extract source list from various JSON shapes."""
    if isinstance(parsed, list):
        return _dedupe_sources(parsed)
    if isinstance(parsed, dict):
        for key in ("value", "data", "sources", "bookSources"):
            value = parsed.get(key)
            if isinstance(value, list):
                return _dedupe_sources(value)
        if "bookSourceName" in parsed:
            return _dedupe_sources([parsed])
        for v in parsed.values():
            if isinstance(v, list):
                return _dedupe_sources(v)
    return []


def _make_source_id(name: str, url: str, owner_id: str | None = None) -> str:
    """Generate a unique source ID from name and URL."""
    raw = f"{name}_{url}" if not owner_id else f"{owner_id}_{name}_{url}"
    suffix = hashlib.md5(raw.encode()).hexdigest()[:12]
    return f"yuedu_{suffix}" if not owner_id else f"user:{owner_id}:yuedu_{suffix}"


def _source_type_name(t: int) -> str:
    if t == 0:
        return "text"
    elif t == 1:
        return "audio"
    elif t == 2:
        return "image"
    return "unknown"
