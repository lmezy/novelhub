"""Book page and table-of-contents resolution for the YueDu plugin.

Split out of the ``YueduPlugin`` god class.  ``fetch_book`` orchestrates
metadata, the TOC and the chapter list; ``_find_toc_url`` guesses a
separate TOC page when the source declares no ``tocUrl``.  The guess is
kept conservative on purpose: a guessed 'directory' page is often a
site-wide index, and running the source's own ``ruleToc`` on the book
page (Legado's default semantics) is what actually recovers those books.
"""

from app.crawler.base import EmptyTocError
from app.crawler.base import RemoteBook
from app.crawler.base import RemoteChapter
from app.crawler.plugins.yuedu.common import logger
from app.crawler.plugins.yuedu.errors import is_transient_transport_error
from app.crawler.plugins.yuedu.page_kind import PageKindMixin
from app.crawler.plugins.yuedu.post import (
    apply_article_rules, article_chapters, article_selector, read_article, use_article_body,
)
from app.crawler.plugins.yuedu.selectors import TOC_LINK_PATH_RE
from app.crawler.plugins.yuedu.selectors import TOC_LINK_TEXTS
from bs4 import BeautifulSoup
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urldefrag, urljoin
from urllib.parse import urlparse
import asyncio
import random
import re


def describe_book_page(html: str, toc_selector: str = "") -> str:
    """One line about a book page whose table of contents parsed to nothing.

    Written after the 要撸小说 case (2026-10-19): the same URL answered a 403
    JS-redirect stub, a full page whose ``ul#ul_all_chapters`` was empty, and a
    60-second timeout, all within minutes, depending on which exit IP the proxy
    handed out -- and every one of them surfaced as the same "no usable
    metadata/chapters" error.  The verdict says which knob to turn.
    """
    text = str(html or "")
    if PageKindMixin._is_blocked_page(text) or PageKindMixin._is_challenge_page(text):
        return "站点返回了人机验证页面，请在浏览器中检查书源的验证状态"
    if len(text) < 2048 and re.search(r"window\.location\.href\s*=", text, re.I):
        return "站点返回了跳转脚本，请检查书源的书籍地址和跳转目标"
    container = toc_container_hint(toc_selector)
    if container and container not in text:
        return f"页面已加载，但里面没有目录容器 {container}（书源规则可能已过期）"
    if container:
        return f"页面已加载，目录容器 {container} 中没有解析出章节，请检查目录规则"
    return "页面已加载，但没有解析出任何章节链接（书源规则可能已过期）"


def toc_container_hint(selector: str) -> str:
    """``ul#ul_all_chapters > li`` -> ``id="ul_all_chapters"`` (best effort)."""
    text = str(selector or "")
    match = re.search(r"#([A-Za-z0-9_-]+)", text)
    if match:
        return f'id="{match.group(1)}"'
    match = re.search(r"\.([A-Za-z0-9_-]+)", text)
    if match:
        return f'class="{match.group(1)}"'
    return ""


class BookMixin:
    def _record_book_page_diagnosis(self, toc_html: str, toc_url: str) -> None:
        """Remember why a book page produced no chapters.

        Mirrors ``_explore_page_diagnostics``: the sync layer appends this to the
        "no usable metadata/chapters" error, which is otherwise the same sentence
        for an anti-bot shell page, a page whose TOC container disappeared and a
        page whose container is simply empty (see ``describe_book_page``).
        """
        rule_toc = getattr(self, "config", None)
        selector = ""
        if isinstance(rule_toc, dict):
            toc_rule = rule_toc.get("ruleToc")
            if isinstance(toc_rule, dict):
                selector = str(toc_rule.get("chapterList") or "")
        self._book_page_diagnosis = (toc_url, describe_book_page(toc_html, selector))

    """Methods extracted from ``YueduPlugin``."""

    def build_book_url(self, book_id: str) -> str:
        """Reconstruct a book detail URL from a stored source book id."""
        if book_id.startswith(("http://", "https://")):
            return book_id
        if book_id.startswith("/"):
            return urljoin(self.base_url, book_id)
        if "/" in book_id:
            return urljoin(self.base_url.rstrip("/") + "/", book_id)

        prefix = "/novel/"
        pattern = self.config.get("bookUrlPattern", "")
        if pattern:
            match = re.search(r"https?://[^/]+(/[^?#]*?)(?:\.html|\{[^}]+\}|[^/]+)$", pattern)
            if match:
                prefix = match.group(1).rsplit("/", 1)[0] + "/"
        return f"{self.base_url.rstrip('/')}{prefix}{book_id}"
    async def fetch_book(self, url: str) -> RemoteBook:
        return await self.fetch_book_with_progress(url)

    async def fetch_book_with_progress(
        self, url: str, progress_cb: Callable[[str, int], Awaitable[None]] | None = None,
    ) -> RemoteBook:
        """Fetch book info + chapter list from a book page URL."""
        if not self.engine:
            raise RuntimeError("YueduPlugin not configured")

        # A source may append a Legado ``,{...}`` option suffix to the book URL
        # (e.g. 要撸小说 appends `,{"webView":true}` to every book link).  That
        # suffix must NOT become the book's identity: it corrupts baseUrl, makes
        # source_book_id/url comparisons fail, and flows into the DB.  Keep it
        # only for the page fetch (so `_get` can honor webView/JS), and use the
        # clean URL for every identity/base operation below.
        fetch_url = url
        identity_url, url_options = self._split_options_suffix(url)
        if not identity_url:
            identity_url = url

        # Rules may refer to Legado's page-scoped ``baseUrl``.
        self.engine.set_page_url(identity_url)

        # Use webJs-enabled fetch if the source has webJs configured
        web_js = self.engine.get_web_js()
        if web_js:
            html = await self._get_with_web_js(fetch_url, web_js)
        else:
            html = await self._get(fetch_url)
        if self._looks_like_upstream_error(html):
            raise RuntimeError(
                "Upstream server returned a transient 5xx error page "
                f"(Cloudflare/520 etc.): {fetch_url}"
            )
        if self._looks_like_removed_page(html):
            raise RuntimeError(
                "该书在源站已被删除或禁用（站点提示：小说被禁用或已删除）: "
                f"{fetch_url}"
            )
        # ``ruleBookInfo`` often starts with ``{{book.name}}`` (绅士漫画 and
        # others): Legado resolves it against the book object the opening
        # request already carried.  NovelHub only knows the URL here, so clear
        # any book left over from a previous fetch on this engine instead of
        # letting ``{{book.name}}`` resolve to another book's title.
        self.engine.set_book({})
        info = self.engine.parse_book_info(html)

        # Run preUpdateJs before parsing TOC
        toc_data = {"bookUrl": identity_url, "baseUrl": self.base_url}
        self.engine.run_pre_update_js(toc_data)

        toc_url = str(info.get("tocUrl") or "").strip()
        # Remember whether the source *itself* declared where its catalogue is.
        # A URL guessed by ``_find_toc_url`` is only a hint, so the stricter
        # "the catalogue page is authoritative" rule below applies to the
        # declared one only.
        toc_url_from_rules = bool(toc_url)
        if not toc_url:
            toc_url = self._find_toc_url(html, identity_url)
        if toc_url and not toc_url.startswith(("http://", "https://")):
            toc_url = self._make_absolute(toc_url, identity_url)
        if not toc_url:
            toc_url = identity_url

        if toc_url.rstrip("/") == identity_url.rstrip("/"):
            toc_html = html
        else:
            toc_html = await self._get(toc_url)
            if self._looks_like_upstream_error(toc_html):
                raise RuntimeError(f"Upstream server returned a transient 5xx TOC page: {toc_url}")
            if self._looks_like_removed_page(toc_html):
                raise ValueError(f"源站提示目录已删除：{toc_url}")

        self.engine.set_page_url(toc_url)
        # Legado exposes the parsed book as the ``book`` JS variable; TOC
        # rules such as SiS's single-entry list reference ``book.name``.
        self.engine.set_book({
            "name": str(info.get("name") or "").strip(),
            "author": str(info.get("author") or "").strip(),
            "url": identity_url,
            "bookUrl": identity_url,
            "baseUrl": self.base_url,
        })
        toc = self._resolve_toc_entries(
            self.engine.parse_toc(toc_html),
            toc_url,
        )
        # Capture the image manifest produced by a TOC ``chapterList`` script
        # before another concurrent book can overwrite the JS runtime's global
        # variable store.
        self._chapter_image_manifest = self._read_chapter_image_manifest()
        android_toc_rule = self._uses_android_js_rule("ruleToc", "chapterList")
        # ``_find_toc_url`` only *guesses* a catalogue URL from a link on the
        # book page, and the guess can land on a site-wide index instead of this
        # book's TOC.  On 中文成人文学网 (blog.xbookcn.net) the post links to
        # ``/search/label/目录索引``, and the source's ruleToc -- written for the
        # post itself, which is also Legado's default when
        # ``ruleBookInfo.tocUrl`` is empty -- then returned one self-referential
        # entry ("book title -> the index URL"), which the chapter loop dropped
        # as a duplicate of the book title and left the book with 0 chapters.
        # A guessed page that yields nothing, or only entries pointing back at
        # itself, is useless: run the source's own rules on the book page
        # instead of letting the guess decide.
        guessed_toc_is_useless = (
            not toc
            or all(
                self._make_absolute(
                    str(entry.get("chapterUrl") or ""),
                    toc_url,
                ).rstrip("/") == toc_url.rstrip("/")
                for entry in toc
            )
        )
        if (
            guessed_toc_is_useless
            and not toc_url_from_rules
            and toc_url.rstrip("/") != identity_url.rstrip("/")
        ):
            self.engine.set_page_url(identity_url)
            retry_toc = self._resolve_toc_entries(
                self.engine.parse_toc(html),
                identity_url,
            )
            self.engine.set_page_url(identity_url if retry_toc else toc_url)
            if retry_toc:
                toc = retry_toc
                toc_url = identity_url
                toc_html = html
                self._chapter_image_manifest = self._read_chapter_image_manifest()
            else:
                # Keep the generic fallback below reachable: a list of
                # self-referential entries is not a chapter list.
                toc = []
        if not toc and not android_toc_rule:
            # The configured ruleToc may be outdated. Fall back to the generic
            # chapter scanner on the real TOC page (book page or full list).
            generic_toc = self._parse_book_generic(toc_html, toc_url)
            toc = [
                {
                    "chapterName": chapter.title,
                    "chapterUrl": chapter.url,
                }
                for chapter in generic_toc["chapters"]
            ]

        await self._extend_paginated_toc(
            toc, toc_html, toc_url, str(info.get("name") or identity_url), progress_cb,
        )

        generic = self._parse_book_generic(html, url)
        if not str(info.get("name") or "").strip():
            info["name"] = generic["title"]
        raw_rule_author = str(info.get("author") or "").strip()
        rule_author = self._clean_author(str(info.get("author") or "").strip())
        generic_author = self._clean_author(str(generic.get("author") or "").strip())
        soup = BeautifulSoup(html, "lxml")
        article = None
        content_rules = self.config.get("ruleContent") or {}
        selector = article_selector(content_rules)
        # Only use an inline body when one TOC entry unambiguously refers to
        # this page and its heading agrees with the selected article.
        if (len(toc) == 1 and (selector or "\n" in str(info.get("name") or ""))
                and str(toc[0].get("chapterUrl") or "").rstrip("/") == identity_url.rstrip("/")):
            article = read_article(soup, str(info.get("name") or ""), url, selector)
        labelled_author = "" if article else self._clean_author(self._extract_labelled_author(soup))
        submitter = None
        if article:
            info["name"] = article.title
            # A forum's generic page author can be the uploader. Preserve
            # dedicated work-author rules when they identify a different person.
            if selector == "forum":
                poster = soup.select_one("meta[name=author][content]")
                if poster:
                    submitter = self._clean_author(poster["content"]) or None
            info["author"] = article.author or ("" if rule_author == submitter else rule_author)
        elif (rule_author and labelled_author != rule_author and labelled_author.startswith(rule_author)
                and self._matches_author_link(soup, rule_author)):
            info["author"] = rule_author
        elif labelled_author and not self._looks_like_invalid_author(labelled_author):
            info["author"] = labelled_author
        elif not rule_author or self._looks_like_invalid_author(rule_author):
            info["author"] = generic_author or rule_author
        else:
            info["author"] = rule_author
        if not info.get("intro"):
            info["intro"] = generic["description"]
        if not info.get("status"):
            info["status"] = generic["status"]
        if not self._pick_cover_url(info.get("coverUrl"), url):
            info["coverUrl"] = self._pick_cover_url(generic.get("cover"), url)
        generic_tags = generic.get("tags") or []
        raw_kind = info.get("kind") or ""
        book_title = self._clean_book_title(str(info.get("name") or "").strip()) or "Unknown"
        author = self._clean_author(str(info.get("author") or "").strip()) or "Unknown"
        # The rule-defined ``ruleBookInfo.kind`` (the source's own category)
        # and the page's own keywords/tag list are both kept: sources such as
        # 爱丽丝书屋 declare only the broad category in ``kind`` while the page
        # carries the real tags.  What must never be scraped is the site's
        # navigation menu -- see ``_inside_navigation``.
        kind_tags = self._split_kind_text(raw_kind)
        tags = list(dict.fromkeys([
            *kind_tags,
            *generic_tags,
        ]))
        tags = self._clean_tags(
            tags,
            book_title,
            author,
            extra_noise=[raw_rule_author],
        )
        info["kind"] = ",".join(tags)
        info["name"] = book_title
        info["author"] = author

        chapters: list[RemoteChapter] = []
        self_chapter_title = ""
        chapter_num = 0
        seen_chapter_urls: set[str] = set()
        for ch in toc:
            # Skip volume headers
            is_volume = str(ch.get("isVolume", "")).strip().lower()
            if is_volume in ("true", "1", "yes"):
                continue

            title = ch.get("chapterName", f"Chapter {chapter_num + 1}")
            ch_url = ch.get("chapterUrl", "")
            if not ch_url:
                is_vip = str(ch.get("isVip", "")).strip().lower()
                is_pay = str(ch.get("isPay", "")).strip().lower()
                if is_vip in ("true", "1", "yes") or is_pay in ("true", "1", "yes"):
                    title = f"[VIP] {title}"
                continue
            # A ``chapterUrl`` rule may carry a Legado ``,{...}`` / ``{...}``
            # URL-option suffix (wn09's ``...@href##$##{"webView":true}``):
            # split the fetch identity from the request options the way
            # Legado's ``AnalyzeUrl`` does, so the identity stays a clean URL
            # while the webView flag survives for the chapter fetch.
            ch_url, chapter_options = self._split_options_suffix(str(ch_url))
            chapter_suffix = ""
            if chapter_options:
                web_view = bool(chapter_options.get("web_view"))
                if web_view:
                    chapter_suffix = ',{"webView":true}'
            if ch_url and not ch_url.startswith("http"):
                ch_url = self._make_absolute(ch_url, identity_url)
            if urlparse(ch_url).scheme not in ("http", "https"):
                continue
            title = re.sub(r"[ \t]*\t[ \t]*", " ", str(title or "").strip()) or f"Chapter {chapter_num + 1}"
            # Forum sources frequently model a post as a one-chapter book and
            # intentionally return the same URL from ruleToc. Keep it as a
            # fallback rather than discarding it as a book-detail URL.
            if ch_url.rstrip("/") == identity_url.rstrip("/"):
                self_chapter_title = self_chapter_title or title
                continue
            if not self._is_chapter_url(ch_url, identity_url):
                continue
            if (
                title in ("目录", "简介", "上一章", "下一章", "返回目录", "首页", "开始阅读")
                or title == book_title
            ):
                continue
            if ch_url in seen_chapter_urls:
                continue
            seen_chapter_urls.add(ch_url)
            chapter_num += 1
            chapters.append(RemoteChapter(
                source_chapter_id=ch_url,
                title=title,
                url=ch_url + chapter_suffix,
                chapter_number=chapter_num,
            ))

        if not chapters and self_chapter_title:
            self_title = self_chapter_title
            if article or self_title == "Chapter 1":
                self_title = book_title
            # A post can be the index of a whole work ("…1-23"): its own body
            # links to every other instalment, while ``ruleToc`` only ever saw
            # the thread title.  Keeping this page as the book's *only* chapter
            # left the rest of the work unreadable, so the linked parts become
            # chapters too -- the book page stays chapter 1 because it carries
            # the opening instalment.
            series_parts = self._series_index_parts(html, identity_url, book_title)
            if series_parts:
                logger.info(
                    "Series index expanded into %s chapters for %s",
                    len(series_parts) + 1,
                    identity_url,
                )
            chapters = [
                RemoteChapter(
                    source_chapter_id=url,
                    title=self_title,
                    url=url,
                    chapter_number=1,
                ),
                *[
                    RemoteChapter(
                        source_chapter_id=part["url"],
                        title=part["title"],
                        url=part["url"],
                        chapter_number=index,
                    )
                    for index, part in enumerate(series_parts, start=2)
                ],
            ]
        if not chapters and not android_toc_rule:
            if toc_url_from_rules and toc_url.rstrip("/") != identity_url.rstrip("/"):
                # The source declared a dedicated catalogue page and it came
                # back without a single chapter.  Scanning the book detail page
                # here is wrong: its links are recommendations ("相关推荐",
                # "作者其他作品"), which then turned into chapters that were
                # really other books and failed one by one with "Chapter
                # returned empty content".  Skip the book with a clear reason
                # instead of inventing a table of contents.
                self._record_book_page_diagnosis(toc_html, toc_url)
                raise EmptyTocError(
                    "书源目录规则已失效：书源声明的目录页没有解析出任何章节"
                    f"（{toc_url}）。该书在源站可能没有章节，或站点已把目录改成"
                    "动态加载，请更新书源规则或改用其它书源。"
                )
            chapters = generic["chapters"]
        if not chapters and self._has_forum_content(html):
            # Several Cool18-compatible sources use Android Jsoup in ruleToc.
            # The page itself is a complete post, so retain it as one chapter.
            chapters = [RemoteChapter(
                source_chapter_id=url,
                title=book_title,
                url=url,
                chapter_number=1,
            )]
        chapters = self._dedupe_chapters(chapters, identity_url)
        if article and self_chapter_title and chapters and (selector or use_article_body(content_rules)):
            if selector:
                article = apply_article_rules(article, content_rules, self.engine._apply_replace_regex)
            # A real linked table of contents takes precedence over headings
            # inside the opening instalment. Keep every linked part intact.
            chapters[:1] = article_chapters(article, url, book_title, split=len(chapters) == 1)
        if not chapters:
            # The page loaded but gave us nothing to read: remember what the
            # site actually answered so the sync error can say why.
            self._record_book_page_diagnosis(toc_html, toc_url)
        chapters = self._attach_next_urls(chapters)

        cover_url = self._pick_cover_url(info.get("coverUrl"), identity_url)
        description = info.get("intro", "")
        status = info.get("status", "")

        return RemoteBook(
            source_book_id=self._book_id_from_url(identity_url),
            title=book_title,
            author=author,
            description=description if description else None,
            status=status if status else None,
            chapters=chapters,
            tags=tags,
            cover_url=cover_url or None,
            submitter=submitter,
        )

    async def _extend_paginated_toc(
        self, toc: list[dict[str, Any]], toc_html: str, toc_url: str,
        progress_title: str, progress_cb: Callable[[str, int], Awaitable[None]] | None,
    ) -> None:
        # Queue URLs in rule order. A page selector may list the entire
        # catalogue at once, so bound the actual batch of HTML responses.
        def page_key(page_url: str) -> str:
            # Keep Legado request options (including POST bodies) in the key.
            if "#" not in page_url:
                return page_url
            bare, options = self._split_options_suffix(page_url)
            return page_url if options else urldefrag(bare).url

        seen_toc_urls = {page_key(toc_url)}
        pending: deque[str] = deque()

        def enqueue_links(page_html: str, page_url: str) -> None:
            for link in self.engine.get_next_toc_urls(page_html, page_url):
                key = page_key(link)
                if key not in seen_toc_urls:
                    seen_toc_urls.add(key)
                    pending.append(link)

        enqueue_links(toc_html, toc_url)
        parallelism = self._thread_count()
        pages_read = 1
        if pending and progress_cb:
            await progress_cb(progress_title, pages_read)
        seen_chapters = {(entry.get("chapterUrl"), entry.get("chapterName")) for entry in toc}
        repeated_pages = 0
        while pending:
            batch = [pending.popleft() for _ in range(min(parallelism, len(pending)))]
            fetches = [asyncio.create_task(self._get(link)) for link in batch]
            try:
                htmls = await asyncio.gather(*fetches)
            except BaseException:
                for fetch in fetches:
                    fetch.cancel()
                await asyncio.gather(*fetches, return_exceptions=True)
                raise
            for page_url, page_html in zip(batch, htmls):
                if self._looks_like_upstream_error(page_html):
                    raise RuntimeError(f"Upstream server returned a transient 5xx TOC page: {page_url}")
                if not page_html.strip() or self._looks_like_removed_page(page_html):
                    raise ValueError(f"目录分页为空或已从源站删除：{page_url}")
                self.engine.set_page_url(page_url)
                entries = self._resolve_toc_entries(self.engine.parse_toc(page_html), page_url)
                page_chapters = {(entry.get("chapterUrl"), entry.get("chapterName")) for entry in entries}
                new_entries = page_chapters.difference(seen_chapters)
                seen_chapters.update(page_chapters)
                toc.extend(entries)
                enqueue_links(page_html, page_url)
            # Some sites keep generating fresh "next" URLs for the same last
            # page. Only flag a repeating single chain, never a page dropdown.
            if len(batch) == 1 and len(pending) == 1:
                repeated_pages = 0 if new_entries else repeated_pages + 1
                if repeated_pages >= 3:
                    raise ValueError("目录分页连续返回相同章节，请检查书源的 nextTocUrl 规则")
            else:
                repeated_pages = 0
            pages_read += len(batch)
            if progress_cb:
                await progress_cb(progress_title, pages_read)

    def _find_toc_url(self, html: str, book_url: str) -> str:
        """Find a full chapter-list URL from a book detail page.

        Many sites keep only the latest chapters on the book page and put the
        complete TOC on a separate page (for example `/other/chapters/id/1.html`
        or `/chapters/1.html`). The link text is usually "查看所有章节".
        """
        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            return ""

        candidates: list[str] = []
        for a_tag in soup.select("a[href]"):
            href = (a_tag.get("href") or "").strip()
            if not href or href.startswith(("javascript:", "#")):
                continue
            text = a_tag.get_text(" ", strip=True).strip().lower()
            absolute = self._make_absolute(href, book_url or self.base_url)
            if not absolute.startswith(("http://", "https://")):
                continue
            if urlparse(absolute).path in ("", "/"):
                continue
            if absolute.rstrip("/") == self._make_absolute(
                book_url,
                self.base_url,
            ).rstrip("/"):
                continue
            if text and any(marker in text for marker in TOC_LINK_TEXTS):
                candidates.append(absolute)
                continue
            if TOC_LINK_PATH_RE.search(urlparse(absolute).path):
                candidates.append(absolute)

        # Prefer an explicit TOC path over a generic link text match.
        for candidate in candidates:
            if TOC_LINK_PATH_RE.search(urlparse(candidate).path):
                return candidate
        return candidates[0] if candidates else ""
    @staticmethod
    def _resolve_toc_entries(
        entries: list[dict[str, Any]],
        base_url: str,
    ) -> list[dict[str, Any]]:
        """Resolve TOC chapter URLs against the page they were parsed from."""
        for entry in entries:
            ch_url = str(entry.get("chapterUrl") or "").strip()
            if ch_url and not ch_url.startswith(("http://", "https://")):
                entry["chapterUrl"] = urljoin(base_url, ch_url)
        return entries
    @staticmethod
    def _attach_next_urls(chapters: list[RemoteChapter]) -> list[RemoteChapter]:
        return [
            RemoteChapter(
                source_chapter_id=chapter.source_chapter_id,
                title=chapter.title,
                url=chapter.url,
                chapter_number=chapter.chapter_number,
                inline_content=chapter.inline_content,
                next_url=(
                    chapters[index + 1].url
                    if index + 1 < len(chapters)
                    else None
                ),
                previous_url=chapters[index - 1].url if index > 0 else None,
            )
            for index, chapter in enumerate(chapters)
        ]
    async def fetch_cover(self, url: str) -> tuple[bytes, str] | None:
        """Fetch a cover image, applying coverDecodeJs when configured."""
        import asyncio

        if not url.startswith(("http://", "https://")):
            return None
        # A source may append a Legado ``,{...}`` URL-options suffix to the
        # cover URL too. Strip it before requesting so it is not sent as part
        # of the path (which turns into a 404 for otherwise valid images).
        clean_url, _ = self._split_options_suffix(url)
        url = clean_url or url
        if self._image_known_missing(url):
            return None
        headers = self._build_headers({
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        })
        # Cover CDNs commonly reject a direct request without the book site's
        # Referer. A source-defined Referer wins over this default.
        headers.setdefault("Referer", self.base_url.rstrip("/") + "/")

        proxy_url = None
        try:
            from app.services.proxy_config import get_proxy_config
            cfg = get_proxy_config()
            if cfg.enabled:
                proxy_url = cfg.https_proxy or cfg.http_proxy
        except Exception:
            pass

        async def _request(proxy: str | None) -> tuple[bytes, str] | None:
            """Fetch over one transport; ``None`` means "gone for good"."""
            nonlocal headers
            last_error: Exception | None = None
            for attempt in range(3):
                try:
                    await self._wait_for_request(url)
                    client = await self._get_http_client(proxy)
                    resp = await client.get(url, headers=headers)
                    if resp.status_code == 403 and attempt == 0:
                        headers = self._with_403_fallback(headers)
                        await asyncio.sleep(1.0 + random.uniform(0.5, 1.0))
                        continue
                    if resp.status_code in (404, 410):
                        self._remember_missing_image(url)
                        logger.debug(
                            "Cover missing (HTTP %s): %s",
                            resp.status_code,
                            url,
                        )
                        return None
                    if self._is_transient_upstream_status(resp.status_code):
                        await self._retry_status(url, resp, attempt)
                        continue
                    resp.raise_for_status()
                    self._capture_cookie_jar(resp)
                    return resp.content, resp.headers.get("content-type", "")
                except Exception as exc:
                    if not is_transient_transport_error(exc):
                        raise
                    last_error = exc
                    await self._reset_http_client(proxy)
                    if attempt < 2:
                        await asyncio.sleep((2 ** attempt) + random.uniform(0.5, 1.5))
            if last_error is not None:
                raise last_error
            raise RuntimeError(f"Request failed after retries: {url}")

        last_error: Exception | None = None
        transports = self._ordered_transports(proxy_url)
        for index, proxy in enumerate(transports):
            try:
                result = await _request(proxy)
            except Exception as exc:
                if not is_transient_transport_error(exc):
                    last_error = exc
                    break
                last_error = exc
                if index + 1 == len(transports):
                    break
                logger.warning(
                    "%s request failed for cover (%s); retrying %s",
                    self._transport_label(proxy),
                    type(exc).__name__,
                    self._retry_transport_label(transports[index + 1]),
                )
                continue
            if result is None:
                return None
            data, content_type = result
            if not data or len(data) < 128:
                return None
            data = self._decode_inline_cover_rule(data)
            if self.engine:
                decoded = self.engine.decode_cover(data)
                if decoded:
                    data = decoded
            return data, content_type
        if last_error is not None:
            logger.warning(
                "Failed to fetch cover %s: %s",
                url,
                str(last_error).strip() or type(last_error).__name__,
            )
        return None
    def _decode_inline_cover_rule(self, data: bytes) -> bytes:
        """Support AES-CBC cover snippets exported by some YueDu sources."""
        rule = str((self.config.get("ruleBookInfo") or {}).get("coverUrl") or "")
        if "AES/CBC/PKCS5Padding" not in rule or "copyOfRange(raw, 0, 16)" not in rule:
            return data

        key_match = re.search(
            r"String\(\s*(['\"])(.*?)\1\s*\)\.getBytes",
            rule,
            re.DOTALL,
        )
        if not key_match or len(data) <= 16:
            return data
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            from cryptography.hazmat.primitives import padding

            key = key_match.group(2).encode("utf-8")
            decryptor = Cipher(
                algorithms.AES(key), modes.CBC(data[:16])
            ).decryptor()
            padded = decryptor.update(data[16:]) + decryptor.finalize()
            unpadder = padding.PKCS7(algorithms.AES.block_size).unpadder()
            return unpadder.update(padded) + unpadder.finalize()
        except Exception as exc:
            logger.debug("Could not decode inline cover rule: %s", exc)
            return data
