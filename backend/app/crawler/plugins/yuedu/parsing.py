"""Generic HTML parsing and text hygiene for the YueDu plugin.

Split out of the ``YueduPlugin`` god class.  These are the fallbacks
used when a book source declares no rule (or its rule found nothing):
pull a title/author/cover/tags/chapters out of an arbitrary page, then
clean the result.  The cleaners are the accumulated answer to real
site chrome leaking into metadata -- nav menus becoming 'tags', a
footer email-protection link becoming a 'chapter', a 345-byte Japanese
title overflowing a filesystem component limit.
"""

from app.crawler.base import RemoteChapter
from app.services.book_metadata import (
    AUTHOR_LABEL, METADATA_FIELD, TAG_LABEL, clean_source_author, clean_source_tags, split_kind_text,
)
from app.services.book_title import normalize_title
from app.crawler.plugins.yuedu.common import logger
from app.crawler.plugins.yuedu.images import cover_candidates, image_sources
from app.crawler.plugins.yuedu.rule_engine import YueduRuleEngine
from app.crawler.plugins.yuedu.selectors import GENERIC_BOOK_AUTHOR_SELECTORS
from app.crawler.plugins.yuedu.selectors import GENERIC_BOOK_COVER_SELECTORS
from app.crawler.plugins.yuedu.selectors import GENERIC_BOOK_DESC_SELECTORS
from app.crawler.plugins.yuedu.selectors import GENERIC_BOOK_TITLE_SELECTORS
from app.crawler.plugins.yuedu.selectors import GENERIC_CHAPTER_SELECTORS
from app.crawler.plugins.yuedu.selectors import CHAPTER_TITLE_RE
from app.crawler.plugins.yuedu.selectors import SERIES_INDEX_MAX_PARTS
from app.crawler.plugins.yuedu.selectors import SERIES_INDEX_PART_TAIL_MAX
from app.crawler.plugins.yuedu.selectors import SERIES_INDEX_PREFIX_MIN
from app.crawler.plugins.yuedu.selectors import SERIES_INDEX_SKIP_TEXTS
from bs4 import BeautifulSoup, Comment
from bs4 import Tag
from typing import Any
from urllib.parse import urljoin
from urllib.parse import urlparse
import json
import re


_FIELD_LABEL = re.compile(rf"^\s*(?:{AUTHOR_LABEL}|{TAG_LABEL})\s*$", re.I)


class ParsingMixin:
    """Methods extracted from ``YueduPlugin``."""

    def _parse_book_generic(
        self,
        html: str,
        url: str,
        info: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Parse a detail page using common novel-site patterns.

        This is a fallback for YueDu sources whose configured rules no longer
        match the live page. It extracts title/author/description and any
        chapter links so a source can still sync without a rule rewrite.
        """
        soup = BeautifulSoup(html, "lxml")
        title = ""
        for selector in GENERIC_BOOK_TITLE_SELECTORS:
            el = soup.select_one(selector)
            if el is None:
                continue
            value = el.get("content") if el.name == "meta" else el.get_text(" ", strip=True)
            if value:
                title = str(value).strip()
                break

        if not title:
            title = self._extract_labelled_title(soup)

        if not title:
            title_tag = soup.find("title")
            if title_tag:
                title = title_tag.get_text(" ", strip=True)
                title = re.split(r"\s+[-_|]\s+", title, maxsplit=1)[0].strip()
        title = self._clean_book_title(title)

        description = ""
        for selector in GENERIC_BOOK_DESC_SELECTORS:
            el = soup.select_one(selector)
            if el is None:
                continue
            value = el.get("content") if el.name == "meta" else el.get_text(" ", strip=True)
            if value:
                description = str(value).strip()
                break

        status = ""
        page_text = soup.get_text(" ", strip=True)
        for marker in ("已完结", "完结", "连载中", "连载"):
            if marker in page_text:
                status = "completed" if marker in ("已完结", "完结") else "ongoing"
                break

        chapter_links: list[Tag] = []
        for selector in GENERIC_CHAPTER_SELECTORS:
            links = soup.select(selector)
            if len(links) >= 2:
                chapter_links = links
                break

        if not chapter_links:
            for a in soup.select("a[href]"):
                href = (a.get("href") or "").strip()
                if not href or href == "#" or href.startswith("javascript:"):
                    continue
                abs_url = self._make_absolute(href, url)
                if self._is_chapter_url(abs_url, url):
                    chapter_links.append(a)

        chapter_links = self._filter_guessed_chapter_links(chapter_links, url)

        chapters: list[RemoteChapter] = []
        seen_urls: set[str] = set()
        chapter_number = 0
        skip_titles = {"目录", "简介", "上一章", "下一章", "返回目录", "首页"}
        for a in chapter_links:
            text = a.get_text(" ", strip=True)
            if not text or text in skip_titles or len(text) > 80:
                continue
            href = (a.get("href") or "").strip()
            if not href or href == "#" or href.startswith("javascript:"):
                continue
            abs_url = self._make_absolute(href, url)
            if abs_url in seen_urls:
                continue
            if not self._is_chapter_url(abs_url, url):
                continue
            seen_urls.add(abs_url)
            chapter_number += 1
            chapters.append(RemoteChapter(
                source_chapter_id=abs_url,
                title=text,
                url=abs_url,
                chapter_number=chapter_number,
            ))

        metadata = self._book_metadata(soup, info or {}, title, url)
        return {
            "title": title,
            **metadata,
            "description": description,
            "status": status,
            "chapters": chapters,
        }

    def _filter_guessed_chapter_links(self, links: list[Tag], book_url: str) -> list[Tag]:
        """Drop links a guessed chapter list must not have adopted.

        Callers reach this scanner only after the source's own ``ruleToc``
        produced nothing, so the links are guesses.  Two independent signals
        decide whether a guess may stand:

        * **relatedness** to the book URL (see ``_toc_entry_matches_book_id``):
          a chapter URL normally extends the book URL (``/book/12`` ->
          ``/book/12/34.html``) or repeats its id; anything else is another
          book's page or an ad landing page.
        * **the title reads like a chapter** ("第12章", "（03）", "12.").  Sites
          fill book pages with "最近更新"/"热搜词" blocks whose link texts are
          *book titles*; 要撸小说 offered "致最终残留之物完整版哪里看" and Icu
          offered 137 other novels, all of which were stored as chapters with
          another novel's text.

        When the source *declared* a ``chapterList`` rule it also told us what
        its chapters look like, and that rule has stopped matching -- so the
        guess is held to the stricter standard (a related URL, or a chapter-like
        title).  Sources without such a rule keep the looser behaviour: the
        generic scan is their normal parser, and forum-style sources legitimately
        put every instalment on an unrelated sibling URL.
        """
        declared_chapter_list = bool(
            str((self.config.get("ruleToc") or {}).get("chapterList") or "").strip()
        )
        strong: list[Tag] = []
        weak: list[Tag] = []
        titled: list[Tag] = []
        for link in links:
            href = str(link.get("href") or "").strip()
            if not href:
                continue
            abs_url = self._make_absolute(href, book_url)
            title_ok = bool(CHAPTER_TITLE_RE.search(link.get_text(" ", strip=True)))
            if self._toc_entry_matches_book_id(abs_url, book_url):
                strong.append(link)
            else:
                if not declared_chapter_list:
                    weak.append(link)
                if title_ok:
                    titled.append(link)
        kept = strong or (titled if declared_chapter_list else weak or titled)
        if len(kept) != len(links):
            logger.debug(
                "Guessed TOC for %s: kept %s of %s link(s)%s",
                book_url,
                len(kept),
                len(links),
                "" if declared_chapter_list else " (source declares no chapterList)",
            )
        return kept
    @classmethod
    def _inside_navigation(cls, element: Any) -> bool:
        """Whether an element sits inside the site chrome (menu/header/footer).

        Book pages repeat the site's category menu (书库/完本/玄幻/都市/…), so
        links from those blocks must never be scraped as book tags.
        """
        node = element
        depth = 0
        while node is not None and depth < 10:
            name = getattr(node, "name", None)
            if name in ("nav", "header", "footer"):
                return True
            if name in ("body", "html") or name is None:
                return False
            tokens: list[str] = []
            classes = node.get("class") if hasattr(node, "get") else None
            if classes:
                tokens.extend(str(value) for value in classes)
            ident = ""
            if hasattr(node, "get"):
                ident = str(node.get("id") or "")
            if ident:
                tokens.append(ident)
            for token in tokens:
                parts = re.split(r"[^a-z0-9]+", token.lower())
                if any(
                    part.startswith(cls._NAV_CONTAINER_KEYWORDS)
                    for part in parts
                    if part
                ):
                    return True
            node = node.parent
            depth += 1
        return False
    def _clean_book_title(self, title: str | None) -> str:
        title = str(title or "").strip().strip("《》").strip()
        if not title:
            return ""
        for marker in self._site_markers():
            match = re.search(
                rf"[-_|\s(]*[^\-_|\n)]*{re.escape(marker)}[^\-_|\n)]*\)?$",
                title,
                re.IGNORECASE,
            )
            if not match or match.start() <= 0:
                continue
            cleaned = title[: match.start()].strip(" -_|")
            cleaned = re.sub(r"[-_|][^-_|]+$", "", cleaned).strip()
            if cleaned:
                title = cleaned
                break
        title = re.sub(
            r"[-_|]\s*(?:最新章节|全文阅读|免费阅读|小说|最新更新)\s*$",
            "",
            title,
            flags=re.IGNORECASE,
        ).strip()
        title = re.sub(
            r"\s+(?:作\s*者|著\s*者|author)\s*[:：].*$",
            "",
            title,
            flags=re.IGNORECASE,
        ).strip()
        # A rule like ``h2@text`` can match several elements, so the value may
        # be a newline-joined list (風月文學網 h528 returns the post title
        # followed by the sidebar headings 分站/分類/最新文章).  Keep the first
        # line that is not site chrome.
        if "\n" in title:
            chrome = {
                "分站", "分類", "分类", "最新", "最新文章", "最新章節",
                "最新章节", "首页", "首頁", "主页", "主頁", "目錄", "目录",
                "章節列表", "章节列表", "作者", "狀態", "状态", "字數", "字数",
                "簡介", "简介", "分页", "分頁",
            }
            candidates = [
                line.strip()
                for line in title.splitlines()
                if line.strip() and line.strip() not in chrome
            ]
            if candidates:
                title = candidates[0]
        title = re.sub(r"\s+", " ", title).strip()
        return title
    @staticmethod
    def _extract_labelled_title(soup: BeautifulSoup) -> str:
        """Extract a title the page explicitly labels as the work's name.

        Some sites ship no ``<title>`` at all and describe the book only as
        ``书名：X`` inside the detail card (Icu / hq555.icu does exactly that).
        Its ``ruleBookInfo.name`` is ``{{book.name}}`` -- Legado resolves that
        against the book object the search result carried, which NovelHub does
        not have when it opens a URL -- so without this the book had no name and
        ``sync_book`` rejected it ("no usable metadata") although every chapter
        parsed fine.
        """
        for meta in soup.select(
            "meta[property='og:novel:book_name'], "
            "meta[name='og:novel:book_name'], "
            "meta[property='og:novel:name']"
        ):
            content = (meta.get("content") or "").strip()
            if content:
                return content

        for script in soup.select("script[type='application/ld+json']"):
            try:
                data = json.loads(script.get_text(strip=True))
            except (json.JSONDecodeError, TypeError, ValueError):
                continue
            name = data.get("name") if isinstance(data, dict) else None
            if name:
                return str(name).strip()

        label = (
            r"(?:书\s*名|書\s*名|小说名|小說名|漫画名|漫畫名|作品名|book\s*name)"
        )
        for node in soup.find_all(string=True):
            if node.parent is not None and node.parent.name in ("script", "style"):
                continue
            text = str(node).strip()
            if not text or len(text) > 80:
                continue
            match = re.search(
                label + r"\s*[:：]\s*([^\n<]{1,60})",
                text,
                re.IGNORECASE,
            )
            if match:
                return match.group(1).strip()
        return ""

    @staticmethod
    def _remove_metadata_noise(soup: BeautifulSoup, ignored_images: set[str]) -> set[str]:
        """Scope the metadata scan after the original tree has supplied the TOC.

        Broad CSS rules also return text from these blocks. Record it so that
        a rule cannot reintroduce the menu after the fallback has excluded it.
        """
        ignored: set[str] = set()
        for block in soup.select(
            "nav, aside, footer, [role=navigation], .sidebar, .related, .related-books, "
            ".related-posts, .recommend, .recommendations, .comments, #comments, .comment-list, "
            ".tag-cloud, .tagcloud, .tag_cloud, .breadcrumb, .menu, .navigation"
        ):
            if block.parent:
                ignored.update(block.stripped_strings)
                for image in block.find_all("img"):
                    ignored_images.update(image_sources(image))
                block.decompose()

        # A row of /sort/... or /category/... links may have no nav element.
        # Group by the containing list, not by the whole document: a book's
        # own category can legitimately occur again in that menu.
        groups: dict[int, list[Tag]] = {}
        for link in soup.find_all("a", href=re.compile(r"/(?:category|categories|fenlei|sort)/", re.I)):
            parent = link.parent
            if parent.name == "li":
                parent = parent.parent
            if parent.name not in ("html", "body"):
                groups.setdefault(id(parent), []).append(link)
        for links in groups.values():
            if len(links) >= 3:
                for link in links:
                    ignored.update(link.stripped_strings)
                    link.decompose()
        if ignored:
            ignored.difference_update(soup.stripped_strings)
        return ignored

    @staticmethod
    def _structured_works(soup: BeautifulSoup, title: str):
        for script in soup.select("script[type='application/ld+json']"):
            try:
                data = json.loads(script.get_text(strip=True))
            except (ValueError, TypeError):
                continue
            if isinstance(data, dict):
                data = data.get("@graph", [data])
            if not isinstance(data, list):
                continue
            for item in data:
                if not isinstance(item, dict):
                    continue
                types = item.get("@type")
                if not isinstance(types, list):
                    types = [types]
                if not any(t in ("Book", "Novel", "ComicStory") for t in types):
                    continue
                if title and item.get("name") and normalize_title(str(item["name"])) != normalize_title(title):
                    continue
                yield item

    def _labelled_fields(self, soup: Tag) -> tuple[list[str], list[str]]:
        """Read a byline or category row, including a value in the adjacent element."""
        authors, tags = [], []
        for node in soup.find_all(string=lambda s: s and (METADATA_FIELD.search(s) or _FIELD_LABEL.fullmatch(s))):
            parent = node.parent
            if (isinstance(node, Comment) or parent.name in ("script", "style", "title")
                    or self._inside_navigation(parent)):
                continue
            text = str(node).strip()
            if len(text) > 240:
                continue
            if _FIELD_LABEL.fullmatch(text):
                if parent.name not in ("dt", "th", "td", "span", "b", "strong", "label", "em"):
                    continue
                text += "："
            fields = list(METADATA_FIELD.finditer(text))
            if not fields or not any(m.lastgroup for m in fields):
                continue
            # Never join the entire page. An empty label could otherwise
            # absorb the next chapter heading or an unrelated byline.
            if not text[fields[-1].end():].strip():
                label = node
                if parent.name in ("dt", "th", "td", "span", "b", "strong", "label", "em") and parent.string is node:
                    label = parent
                for sibling in label.next_siblings:
                    if isinstance(sibling, Comment):
                        continue
                    if isinstance(sibling, Tag):
                        if sibling.name not in ("a", "span", "b", "strong", "em", "h2", "i", "dd", "td"):
                            break
                        value = sibling.get_text(" ", strip=True)
                    else:
                        value = str(sibling).strip()
                    if not value or value in ("、", ",", "，", "/"):
                        continue
                    if METADATA_FIELD.match(value) or _FIELD_LABEL.fullmatch(value):
                        break
                    text += "\n" + value
                    if fields[-1].lastgroup != "tag" or getattr(sibling, "name", None) not in ("a", "span"):
                        break
            if any(m.lastgroup == "author" for m in fields):
                authors.append(text)
            if any(m.lastgroup == "tag" for m in fields):
                tags.append(text[fields[0].start():])
        return authors, tags

    def _book_metadata(self, soup: BeautifulSoup, info: dict[str, Any], title: str, url: str) -> dict[str, Any]:
        """Combine the source's rules with evidence belonging to this work."""
        ignored_images: set[str] = set()
        ignored = self._remove_metadata_noise(soup, ignored_images)
        card = (self.engine.book_info_element(soup) if self.engine else None) or soup
        title = self._clean_book_title(str(info.get("name") or title))
        markers = list(self._site_markers())
        site = soup.select_one("meta[property='og:site_name'][content]")
        if site and site["content"]:
            markers.append(site["content"].strip())

        def credit(value: Any) -> str:
            return clean_source_author(value, title=title, markers=markers)

        def meta_values(selector: str) -> list[str]:
            return [str(el.get("content") or "") for el in soup.select(selector)]

        work_authors = meta_values(
            "meta[property='og:novel:author'], meta[name='og:novel:author'], meta[property='book:author']"
        )
        works = list(self._structured_works(soup, title))
        work_authors.extend(work.get("author") for work in works)
        bylines, labelled_tags = self._labelled_fields(card)
        document_authors = meta_values("meta[name=author], meta[property='article:author']")
        linked_authors = [
            el.get("content") or el.get_text(" ", strip=True)
            for el in card.select("[itemprop='author'], a[rel~=author], a[href*='/author/'], a[href*='/writer/']")
            if not self._inside_navigation(el)
        ]
        rule_author = info.get("author")
        if isinstance(rule_author, str):
            lines = [line for line in rule_author.splitlines() if line.strip() not in ignored]
            if len(lines) > 1 and linked_authors:
                # Rules like "section a@text" may hit the category before the byline.
                linked = {credit(value) for value in linked_authors} - {""}
                lines = [line for line in lines if credit(line) in linked] or lines
            rule_author = "\n".join(lines)
        rule_author = credit(rule_author)
        explicit = meta_values(
            "meta[property='og:novel:category'], meta[name='og:novel:category'], "
            "meta[property='article:tag'], meta[property='book:tag']"
        )
        for work in works:
            explicit.extend(split_kind_text(work.get("genre")))
            explicit.extend(split_kind_text(work.get("keywords")))
        explicit.extend(labelled_tags)

        # A document byline can name the account posting the page. The work's
        # own structured data and a dedicated rule outrank generic page text.
        author = credit(work_authors)
        if not author and rule_author and all(rule_author != credit(v) for v in document_authors):
            author = rule_author
        if not author:
            author = credit(bylines) or credit(linked_authors)
        if not author:
            profiles = [
                el.get_text(" ", strip=True) for el in card.select(", ".join(GENERIC_BOOK_AUTHOR_SELECTORS))
                if el.name != "meta" and not self._inside_navigation(el)
            ]
            author = credit(profiles)
        if not author:
            for text in meta_values(
                "meta[name=description], meta[property='og:description'], meta[property='og:title'], meta[name=keywords]"
            ):
                match = re.search(
                    r"由(?:作家|作者|著者)[:：]?\s*([^，。,.、|]{1,60}?)(?:创作|撰写|著|，|。|,|\.|$)"
                    r"|(?:作者|著者)[:：]\s*([^，。,.、|]{1,60})", text,
                )
                if match:
                    author = credit(match[1] or match[2])
                    if author:
                        break
        document_only = not author
        author = author or rule_author or credit(document_authors)

        for link in card.select(
            "[class*='tag'] a, [class*='kind'] a, [class*='category'] a, a[rel~=tag], "
            ".tags, .book-tags, .tag, span.category, span.genre, [itemprop='genre'], [itemprop='keywords'], "
            "a[href*='/tag/'], a[href*='/tags/'], a[href*='/booktag/'], a[href*='/booktags/'], "
            "a[href*='/category/'], a[href*='/categories/'], a[href*='/fenlei/'], a[href*='/sort/']"
        ):
            value = link.get("content") or link.get_text("\n", strip=True)
            if self._inside_navigation(link):
                ignored.add(value)
            else:
                explicit.append(value)
        rule_tags = split_kind_text(info.get("kind"))
        rule_tags = [v for v in rule_tags if v not in ignored]
        # In a keywords list, a labelled byline occupies just one entry.
        keywords = [
            part for value in meta_values("meta[name='keywords' i]") for part in re.split(r"[,，;；]", value)
        ]
        if soup.title:
            suffix = soup.title.get_text(" ", strip=True).rsplit(" - ", 1)
            if len(suffix) == 2:
                ignored.update(suffix[1].split())
        keyword_tags = [v for v in split_kind_text(keywords) if v not in ignored]
        return {
            "author": author,
            "author_is_fallback": bool(document_only and author),
            "rule_author": rule_author,
            "cover": self._book_cover(soup, card, info.get("coverUrl"), works, ignored_images, url),
            "tags": clean_source_tags(
                [*rule_tags, *explicit, *keyword_tags], title, author, markers=markers,
                extra_noise=[rule_author, *document_authors],
            ),
        }

    def _clean_author(self, author: Any) -> str:
        return clean_source_author(author, markers=self._site_markers())

    _split_kind_text = staticmethod(split_kind_text)

    @classmethod
    def _clean_listing_kind(cls, title: Any) -> str:
        """Drop explore/ranking titles that are not real book categories.

        A book discovered through "周排行" is not tagged 周排行.
        """
        text = str(title or "").strip()
        if not text:
            return ""
        if cls._LISTING_ONLY_KIND_RE.search(text):
            return ""
        return text
    def _clean_tags(
        self,
        tags: list[str],
        title: str = "",
        author: str = "",
        extra_noise: list[str] | None = None,
    ) -> list[str]:
        return clean_source_tags(
            tags, title, author, markers=self._site_markers(), extra_noise=extra_noise or (),
        )

    def _book_cover(
        self, soup: BeautifulSoup, card: Tag, rule: Any, works: list[dict], ignored: set[str], url: str,
    ) -> str:
        """Use this work's rule/structured data before guessing from the cleaned card."""
        for value in cover_candidates(rule):
            if self._strip_url_options_suffix(value) not in ignored:
                return self._pick_cover_url(value, url)
        for work in works:
            if cover := self._pick_cover_url(work.get("image"), url):
                return cover
        for selector in GENERIC_BOOK_COVER_SELECTORS:
            for el in (soup if selector.startswith("meta") else card).select(selector):
                values = el.get("content") if el.name == "meta" else image_sources(el)
                if cover := self._pick_cover_url(values, url):
                    return cover
        for img in card.find_all("img"):
            if self._inside_navigation(img):
                continue
            for value in cover_candidates(image_sources(img)):
                if card is not soup or re.search(r"cover|book|novel", urlparse(value).path, re.I):
                    return self._pick_cover_url(value, url)
        return ""

    def _pick_cover_url(self, value: Any, base_url: str | None = None) -> str:
        """Resolve against the page containing the image, before leaving that page."""
        for candidate in cover_candidates(value):
            absolute = self._make_absolute(candidate, base_url or self.base_url)
            if absolute.startswith(("http://", "https://")):
                return absolute
        return ""

    @staticmethod
    def _clean_extracted_text(text: str) -> str:
        """Drop comment-count artifacts (lines that are pure short digits).

        Many chapter sites render a ``<span class=\"z count_N\">0</span>``
        comment counter inside every paragraph; ``get_text`` would include
        the counter as its own line.  A real novel paragraph is never just
        a 1-3 digit number, so such lines are dropped.
        """
        kept = []
        for line in str(text or "").split("\n"):
            stripped = line.strip()
            if not stripped:
                continue
            if re.fullmatch(r"\d{1,3}", stripped):
                continue
            kept.append(stripped)
        return "\n".join(kept).strip()
    @staticmethod
    def _looks_like_rule_diagnostic(content: str, html: str) -> bool:
        """Do not persist failed script output as a chapter body."""
        value = str(content or "").strip()
        if not value:
            return True
        if value == str(html or "").strip():
            return True
        return any(marker in value for marker in (
            "org.jsoup", "Packages.", "java.lang.", "ReferenceError:",
        ))
    def _uses_android_js_rule(self, section: str, field: str) -> bool:
        """Identify Legado rules that need Android/JVM-only APIs.

        ``org.jsoup`` is emulated by the Node shim and ``java.*`` has a
        stub, so only raw ``Packages.*`` JVM calls remain unsupported.
        """
        rule = (self.config.get(section) or {}).get(field, "")
        text = str(rule or "")
        if "Packages." in text and "org.jsoup" not in text:
            return True
        return any(marker in text for marker in (
            "android.", "androidx.", "javax.swing.", "org.json.JSONObject",
        ))
    def _parse_chapter_content_generic(self, html: str, base_url: str = "") -> str:
        """Extract readable text when the configured content rule misses.

        Manga / photo sources have chapter pages without any text container:
        their content is one or more images.  Falling back to those images
        (as markdown, which the reader renders) keeps such chapters readable
        instead of ending in ``Chapter returned empty content``.
        """
        soup = BeautifulSoup(html, "lxml")
        # Gallery pages often contain an ad image before the real page.  Prefer
        # the site's own content-image containers so the ad never becomes the
        # chapter and pagination can follow one primary image at a time.
        primary_images = self._gallery_primary_images(soup, base_url)
        if primary_images:
            return "\n".join(primary_images)
        content_selectors = (
            "#content-section pre",
            "#content-section",
            ".content-section pre",
            ".content-section",
            ".chapter_content_box",
            "#content",
            "#chapter-content",
            ".page-content pre",
            ".page-content",
            "article",
            "div.content",
            ".chapter-content",
            ".read-content",
            ".reader-content",
            ".article",
            "main",
            ".post-content",
            ".entry-content",
            ".article-content",
            ".read-main",
            "#read-content",
            ".book-content",
            ".text-content",
            ".novel-content",
            ".readContent",
            ".Readarea",
            "#chapter",
            ".chapter",
            ".txt",
        )
        for selector in content_selectors:
            el = soup.select_one(selector)
            if el is None:
                continue
            for tag in el.find_all(["script", "style", "ins", "nav", "header", "footer"]):
                tag.decompose()
            text = self._clean_extracted_text(
                self._content_text_preserving_images(str(el))
            )
            if text:
                return text
        images = self._chapter_images(soup, base_url)
        if images:
            return "\n".join(images)
        return ""
    @staticmethod
    def _content_text_preserving_images(content: str) -> str:
        """Convert parsed chapter HTML to text while keeping image references."""
        soup = BeautifulSoup(content, "lxml")
        for tag in soup.find_all(
            ["script", "style", "ins", "nav", "header", "footer", "iframe"],
        ):
            tag.decompose()
        for img in soup.find_all("img"):
            src = (
                img.get("src")
                or img.get("data-src")
                or img.get("data-original")
                or ""
            ).strip()
            if not src:
                img.decompose()
                continue
            alt = img.get("alt") or ""
            img.replace_with(f"![{alt}]({src})")
        return ParsingMixin._clean_extracted_text(soup.get_text("\n", strip=True))
    @staticmethod
    def _dedupe_chapters(
        chapters: list["RemoteChapter"],
        book_url: str,
    ) -> list["RemoteChapter"]:
        """Deduplicate chapters by URL and by repeated title on the same book.

        A broad generic TOC scanner often sees the same chapter twice (for
        example a "start reading" button plus the real list entry, or a link
        ending in `/0.html` alongside the canonical hash URL). When the same
        normalized title appears under the same parent path, keep the
        canonical-looking URL.
        """
        def normalized_url(url: str) -> str:
            return url.split("#", 1)[0].rstrip("/")

        def parent_path(url: str) -> str:
            path = urlparse(url).path.rstrip("/")
            return path.rsplit("/", 1)[0] if "/" in path else path

        seen_urls: set[str] = set()
        by_title: dict[str, list[RemoteChapter]] = {}
        result: list[RemoteChapter] = []

        for chapter in chapters:
            key = normalized_url(chapter.url)
            if key in seen_urls:
                continue
            seen_urls.add(key)
            title_key = normalize_title(chapter.title)
            if title_key:
                by_title.setdefault(title_key, []).append(chapter)
            result.append(chapter)

        final: list[RemoteChapter] = []
        seen_kept: set[str] = set()
        for chapter in result:
            if id(chapter) in seen_kept:
                continue
            title_key = normalize_title(chapter.title)
            group = by_title.get(title_key) or [chapter]
            same_path_groups: dict[str, list[RemoteChapter]] = {}
            for ch in group:
                same_path_groups.setdefault(parent_path(ch.url), []).append(ch)
            duplicate_group = next(
                (
                    same_group
                    for same_group in same_path_groups.values()
                    if len(same_group) > 1
                ),
                None,
            )
            if duplicate_group is None:
                final.append(chapter)
                seen_kept.add(id(chapter))
                continue

            def _canonical_score(ch: RemoteChapter) -> tuple[int, int]:
                path = urlparse(ch.url).path.rstrip("/")
                last = path.rsplit("/", 1)[-1].lower()
                if last in ("0", "0.html"):
                    return (0, len(path))
                if re.fullmatch(r"[0-9a-f]{8,}", last.rsplit(".", 1)[0], re.I):
                    return (2, len(path))
                return (1, len(path))

            best = max(duplicate_group, key=_canonical_score)
            if chapter is best:
                final.append(chapter)
                for ch in group:
                    seen_kept.add(id(ch))
            else:
                seen_kept.add(id(chapter))
        return final
    @staticmethod
    def _dedupe_content_images(content: str) -> str:
        """Drop duplicate image-only lines while preserving text and order."""
        lines: list[str] = []
        seen: set[str] = set()
        image_line = re.compile(r"^!\[[^\]]*\]\(([^)]+)\)$")
        for line in str(content or "").splitlines():
            stripped = line.strip()
            match = image_line.match(stripped)
            if match:
                key = match.group(1).split("#", 1)[0]
                if key in seen:
                    continue
                seen.add(key)
            lines.append(line)
        return "\n".join(lines).strip()

    # ---- series index (合集帖) ------------------------------------------
    #
    # Forum sources model a post as a one-chapter book, so a post that merely
    # *indexes* a work ("【忘尘山:高冷仙子皆为炉鼎】1-23") becomes a book whose
    # single chapter holds just the first instalment: the source's ``ruleToc``
    # matched the thread title, and the remaining parts are only reachable
    # through the links the post body itself carries.  Everything below turns
    # those links into chapters, so one book stops meaning "one part".

    @staticmethod
    def _title_key(text: str) -> str:
        """Comparison key for a title: letters/digits/CJK only, lowercased.

        Drops the punctuation that differs between a site's heading and its
        link text (``：`` vs ``:``, ``（）`` vs ``()``, spaces).
        """
        return "".join(char for char in str(text or "").lower() if char.isalnum())

    @staticmethod
    def _common_key_prefix(keys: list[str]) -> str:
        """Longest prefix shared by every key."""
        if not keys:
            return ""
        prefix = keys[0]
        for key in keys[1:]:
            limit = min(len(prefix), len(key))
            index = 0
            while index < limit and prefix[index] == key[index]:
                index += 1
            prefix = prefix[:index]
            if not prefix:
                break
        return prefix

    @staticmethod
    def _key_prefix_tail(text: str, prefix_key: str) -> str:
        """Return what ``text`` says after its first ``prefix_key`` key chars."""
        if not prefix_key:
            return str(text or "")
        raw = str(text or "")
        seen = 0
        for index, char in enumerate(raw):
            if char.isalnum():
                seen += 1
                if seen == len(prefix_key):
                    return raw[index + 1:]
        return ""

    def _content_body_elements(self, html: str) -> list[Any]:
        """Elements the source's own content rule treats as the post body.

        Anchoring on ``ruleContent.content`` is what separates the parts of a
        work from the page chrome: a "相关推荐" box holds links too, and only the
        body the source itself reads for the chapter may become chapters.
        """
        engine = getattr(self, "engine", None)
        if engine is None:
            return []
        rule = str(
            (self.config.get("ruleContent") or {}).get("content") or ""
        ).strip()
        # A ``<js>``/``@js:`` content rule produces values, not elements.
        if not rule or self._uses_android_js_rule("ruleContent", "content"):
            return []
        if rule.lower().startswith("@css:"):
            rule = rule[5:].strip()
        steps = YueduRuleEngine._split_element_steps(rule)
        if not steps:
            return []
        try:
            return list(engine._get_elements(html, steps[0]))
        except Exception:
            # A rule the engine cannot select is simply not usable here; the
            # book keeps the single-chapter shape it had before.
            return []

    def _series_index_parts(
        self,
        html: str,
        page_url: str,
        book_title: str,
    ) -> list[dict[str, str]]:
        """Other parts of this work, as linked from inside the post body.

        Returns ``[{"title", "url"}]`` in reading order (the announced part
        number), or an empty list when the body does not carry a series index.
        """
        body_elements = self._content_body_elements(html)
        if not body_elements:
            return []
        book_key = self._title_key(book_title)
        if len(book_key) < SERIES_INDEX_PREFIX_MIN:
            return []
        page_host = urlparse(page_url).netloc.lower()
        page_identity = page_url.split("#", 1)[0].rstrip("/")

        candidates: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for element in body_elements:
            try:
                anchors = element.select("a[href]")
            except Exception:
                continue
            for anchor in anchors:
                href = str(anchor.get("href") or "").strip()
                title = anchor.get_text(" ", strip=True)
                if not href or not title or title in SERIES_INDEX_SKIP_TEXTS:
                    continue
                if self._inside_navigation(anchor):
                    continue
                target = urljoin(page_url, href).split("#", 1)[0]
                if not target.startswith(("http://", "https://")):
                    continue
                if urlparse(target).netloc.lower() != page_host:
                    continue
                if target.rstrip("/") == page_identity or target in seen_urls:
                    continue
                key = self._title_key(title)
                if len(key) < 2:
                    continue
                seen_urls.add(target)
                candidates.append({"title": title, "url": target, "key": key})

        if len(candidates) < 2:
            return []
        # Every part repeats the work's own name and differs only in its part
        # marker, so the shared prefix must be long *and* belong to this book.
        prefix = self._common_key_prefix([item["key"] for item in candidates])
        if len(prefix) < SERIES_INDEX_PREFIX_MIN or not book_key.startswith(prefix):
            return []

        parts: list[dict[str, Any]] = []
        for candidate in candidates:
            tail = self._key_prefix_tail(candidate["title"], prefix)
            if len(self._title_key(tail)) > SERIES_INDEX_PART_TAIL_MAX:
                continue
            numbers = re.findall(r"\d{1,4}", tail)
            if not numbers:
                continue
            parts.append({
                "title": candidate["title"],
                "url": candidate["url"],
                "order": (int(numbers[0]), int(numbers[-1])),
            })
        if len(parts) < 2:
            return []
        # The index lists the newest part first; reading order is the announced
        # part number.  ``sort`` is stable, so equal orders keep page order.
        parts.sort(key=lambda item: item["order"])
        return [
            {"title": str(item["title"]), "url": str(item["url"])}
            for item in parts[:SERIES_INDEX_MAX_PARTS]
        ]
