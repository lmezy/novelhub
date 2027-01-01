"""Bookshelf (favourites) reading for the YueDu plugin.

Split out of the ``YueduPlugin`` god class.  Used by the Cookie health
check to tell a still-valid session from an expired one, so it must
fail loudly-but-cheaply rather than hang on a blocked source.
"""

import re
from urllib.parse import urldefrag, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup, Tag

from app.core.transient import UpstreamStatusError, is_transient_transport_error
from app.crawler.base import BookshelfLoginRequired, BookshelfUnavailable, RemoteShelfBook
from app.crawler.plugins.yuedu.common import logger
from app.crawler.plugins.yuedu.images import image_sources
from app.crawler.plugins.yuedu.js_runtime import try_eval_js_pattern
from app.crawler.plugins.yuedu.selectors import BOOKSHELF_LINK_PATTERNS
from app.crawler.plugins.yuedu.selectors import BOOKSHELF_PATH_CANDIDATES
from app.crawler.plugins.yuedu.selectors import SHELF_AUTHOR_SELECTORS
from app.crawler.plugins.yuedu.selectors import SHELF_ITEM_SELECTORS
from app.crawler.plugins.yuedu.selectors import SHELF_LINK_SELECTORS
from app.services.proxy_config import ProxyConfigError


class BookshelfMixin:
    """Discover personal shelves separately from public catalogue discovery."""

    async def fetch_bookshelf(self, cookie: str) -> list[RemoteShelfBook]:
        """Try a saved shelf, site navigation and then distinct conventional paths."""
        self.set_cookie(cookie)
        base = self.base_url.split("##", 1)[0]
        seen: set[str] = set()
        home: BeautifulSoup | None = None

        async def load(url: str) -> BeautifulSoup | None:
            if not url or url in seen:
                return None
            seen.add(url)
            try:
                html = await self._get(url)
            except UpstreamStatusError:
                raise
            except ProxyConfigError as exc:
                raise BookshelfUnavailable(str(exc)) from exc
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if status in (404, 405, 410):
                    return None
                if status == 401:
                    raise BookshelfLoginRequired("书源要求登录，请检查账号和 Cookie。") from exc
                raise BookshelfUnavailable(f"书架请求返回 HTTP {status}，无法确认登录状态。") from exc
            except Exception as exc:
                if is_transient_transport_error(exc):
                    raise BookshelfUnavailable("书架连接失败，请检查网络和代理设置。") from exc
                if "anti-bot/captcha" in str(exc):
                    raise BookshelfUnavailable("站点要求人工验证，请在浏览器完成验证后重试。") from exc
                raise
            return BeautifulSoup(html, "lxml") if html else None

        async def probe(url: str) -> list[RemoteShelfBook] | None:
            soup = await load(url)
            if soup is None:
                return None
            # Some sites serve their homepage with HTTP 200 for every
            # unknown path. Do not treat the same public list as a shelf.
            if home is not None and soup == home:
                return None
            # Avoid adding a recommendation sidebar to a personal shelf.
            shelf = soup.select_one("#bookshelf, .bookshelf, #bookcase, .bookcase, .shelf-list")
            content = shelf if shelf is not None else soup
            if shelf is None and soup.select_one('form input[type="password" i]'):
                raise BookshelfUnavailable("书架返回了登录表单，请检查登录状态。")
            if re.search(r"书架(?:还是|暂时|目前)?(?:为空|是空的|没有书)|暂无收藏|bookshelf is empty",
                         content.get_text(" ", strip=True), re.I):
                return []
            books = self._parse_bookshelf_html(content, base_url=self._strip_url_options_suffix(url))
            books = [book for book in books if self._same_source_origin(book.url)]
            if books:
                self.config["bookshelf_url"] = url
                return books
            return None

        configured = self.config.get("bookshelf_url")
        if configured:
            url = self._shelf_url(str(configured), base)
            if not url:
                raise BookshelfUnavailable("书架地址必须与书源同源，请检查 bookshelf_url。")
            books = await probe(url)
            if books is not None:
                return books

        # The homepage is navigation, not a list of the user's favourites.
        home = await load(base)
        detected = self._shelf_links(home, base) if home else []
        for href in [*detected, *BOOKSHELF_PATH_CANDIDATES]:
            url = self._shelf_url(href, base)
            if url and url != base:
                books = await probe(url)
                if books is not None:
                    return books
        return []

    def _shelf_url(self, href: str, base: str) -> str | None:
        """Do not forward a user's Cookie to third-party navigation links."""
        try:
            url = urljoin(base, href.strip())
            clean, options = self._split_options_suffix(url)
            if not clean.startswith(("http://", "https://")) or not self._same_source_origin(clean):
                return None
            return url if options else urldefrag(clean).url
        except (ValueError, httpx.InvalidURL):
            return None

    def _shelf_links(self, soup: BeautifulSoup, base: str) -> list[str]:
        urls: list[str] = []
        for link in soup.select("a[href]"):
            label = link.get_text(strip=True).lower()
            # Only navigation labels, never "收藏本书" or per-book actions.
            label = re.sub(r"[\s(（]*\d+[)）]?\s*$", "", label)
            if label not in BOOKSHELF_LINK_PATTERNS:
                continue
            url = self._shelf_url(link["href"], base)
            if url and url != base and url not in urls:
                urls.append(url)
        return urls

    def _parse_bookshelf_html(
        self,
        html: str | Tag,
        base_url: str | None = None,
    ) -> list[RemoteShelfBook]:
        """Parse a list page or a shelf container using common CSS patterns."""
        soup = BeautifulSoup(html, "lxml") if isinstance(html, str) else html
        resolve_base = base_url or self.base_url
        items: list[Tag] = []

        # Try each selector pattern
        for selector in SHELF_ITEM_SELECTORS:
            candidates = soup.select(selector)
            if candidates:
                items = candidates
                break

        if not items:
            # Last resort: any link that looks like a book title
            for a_tag in soup.select("a[href]"):
                href = (a_tag.get("href") or "").strip()
                if not href or href in ("#", "/"):
                    continue
                txt = a_tag.get_text(strip=True)
                if txt and len(txt) >= 2 and len(txt) <= 60:
                    if any(seg in href.lower() for seg in ["/book/", "/novel/", "/read/", "/detail/", "/info/", "/article/", "/xiaoshuo/"]):
                        items.append(a_tag)
            if not items:
                return []

        books: list[RemoteShelfBook] = []
        for item in items:
            link_el = None
            if item.name == "a" and item.get("href"):
                link_el = item
            else:
                for sel in SHELF_LINK_SELECTORS:
                    link_el = item.select_one(sel)
                    if link_el and link_el.get("href"):
                        break

            if not link_el or not link_el.get("href"):
                continue

            href = link_el.get("href", "").strip()
            if not href or href == "#" or href == "/":
                continue

            title = link_el.get_text(strip=True)
            if not title or len(title) < 2:
                continue

            # Filter out navigation links
            skip_titles = {"首页", "上一页", "下一页", "末页", "home", "next", "prev", "login", "注册"}
            if title.lower() in {t.lower() for t in skip_titles}:
                continue

            # Try to find latest chapter title
            latest = None
            for sel in [
                "span.latest", "span[class*='latest']", "span[class*='update']",
                "span.new", "span[class*='new']",
                "p:last-child span", "span:last-child",
            ]:
                latest_el = item.select_one(sel)
                if latest_el:
                    txt = latest_el.get_text(strip=True)
                    if txt and len(txt) > 2 and txt != title:
                        latest = txt
                        break

            full_url = self._make_absolute(href, resolve_base)
            if not full_url.startswith(("http://", "https://")):
                continue
            if not self._is_book_url(full_url, require_pattern=True):
                continue

            # Skip non-book URLs: search, tag, category, author, user pages
            skip_patterns = ["/search/", "/tag/", "/tags/", "/category/", "/categories/",
                           "/author/", "/user/", "/users/", "/login", "/register",
                           "/signup", "/about", "/help", "/faq", "/contact"]
            if any(p in full_url.lower() for p in skip_patterns):
                continue
            nav_paths = ["/rank", "/top", "/sort", "/allvisit", "/lastupdate",
                         "/update", "/new", "/finish", "/quanben", "/wanben",
                         "/bookcase", "/bookshelf", "/history", "/index", "/list", "/page"]
            path = urlparse(full_url).path.lower()
            if any(self._is_nav_path(path, p) for p in nav_paths):
                continue

            book_id = self._book_id_from_url(full_url)
            path = urlparse(full_url).path.lower()
            last_segment = book_id.rsplit("/", 1)[-1] if "/" in book_id else book_id
            # Skip empty IDs or bare numeric category IDs, but keep numeric
            # book IDs under /novel/ or /book/ paths.
            if not last_segment or (
                last_segment.isdigit()
                and not any(
                    seg in path
                    for seg in ("/novel/", "/book/", "/read/", "/detail/")
                )
            ):
                continue

            books.append(self._shelf_book(item, link_el, title, full_url, resolve_base, latest))

        # Merge in every book-looking anchor.  This catches list pages whose
        # wrapper markup is too generic for the item selectors above.
        seen_urls = {book.url for book in books}
        books.extend(self._parse_direct_anchor_books(soup, resolve_base, seen_urls))

        return books

    def _shelf_book(
        self, item: Tag, anchor: Tag, title: str, url: str, base: str, latest: str | None = None,
    ) -> RemoteShelfBook:
        """Only take metadata from a card belonging to a single book."""
        card = item
        if item.name == "a" and item.parent and item.parent.name not in ("body", "html", "[document]"):
            card = item.parent
        for link in card.descendants:
            if not isinstance(link, Tag) or link.name != "a" or not link.get("href"):
                continue
            other = self._make_absolute(link["href"], base)
            if other != url and self._is_book_url(other, require_pattern=True):
                card = anchor
                break
        bylines, labels = self._labelled_fields(card)
        author = self._clean_author(bylines)
        for selector in SHELF_AUTHOR_SELECTORS:
            if author:
                break
            author_el = card.select_one(selector)
            if author_el:
                author = self._clean_author(author_el.get_text(" ", strip=True))
        labels.extend(el.get_text(" ", strip=True) for el in card.select(
            ".tag, .tags, .category, .genre, a[rel~=tag], a[href*='/tag/'], a[href*='/category/']"
        ))
        cover = self._pick_cover_url([
            image_sources(img) for img in card.select("img")
            if not img.find_parent("a", href=re.compile(r"/(?:author|writer|user)/"))
        ], base)
        return RemoteShelfBook(
            source_book_id=self._book_id_from_url(url), title=title, author=author or "Unknown",
            url=url, latest_chapter_title=latest, tags=self._clean_tags(labels, title, author),
            cover_url=cover or None,
        )

    def _parse_direct_anchor_books(
        self,
        soup: BeautifulSoup,
        base_url: str,
        seen_urls: set[str] | None = None,
    ) -> list[RemoteShelfBook]:
        """Scan all anchors for book-like links without relying on wrappers."""
        books: list[RemoteShelfBook] = []
        seen_urls = set() if seen_urls is None else seen_urls
        skip_titles = {"首页", "上一页", "下一页", "末页", "home", "next", "prev", "login", "注册"}
        nav_paths = ["/rank", "/top", "/sort", "/allvisit", "/lastupdate",
                     "/update", "/new", "/finish", "/quanben", "/wanben",
                     "/bookcase", "/bookshelf", "/history", "/index", "/list", "/page"]
        skip_patterns = ["/search/", "/tag/", "/tags/", "/category/", "/categories/",
                         "/author/", "/user/", "/users/", "/login", "/register",
                         "/signup", "/about", "/help", "/faq", "/contact"]
        for a_tag in soup.select("a[href]"):
            href = (a_tag.get("href") or "").strip()
            if not href or href == "#" or href.startswith("javascript:"):
                continue
            full_url = self._make_absolute(href, base_url)
            if not full_url.startswith(("http://", "https://")):
                continue
            if not self._is_book_url(full_url, require_pattern=True):
                continue
            path = urlparse(full_url).path.lower()
            if any(self._is_nav_path(path, p) for p in nav_paths):
                continue
            if any(p in full_url.lower() for p in skip_patterns):
                continue
            if full_url in seen_urls:
                continue

            title = a_tag.get_text(" ", strip=True)
            if not title:
                title = a_tag.get("title") or a_tag.get("alt") or ""
            if not title and a_tag.parent is not None:
                heading = a_tag.parent.select_one("h3, h2, h4, .book-name, .book-title")
                title = heading.get_text(" ", strip=True) if heading else ""
            title = title.strip()
            if not title or len(title) < 2 or title.lower() in skip_titles:
                continue

            book_id = self._book_id_from_url(full_url)
            last_segment = book_id.rsplit("/", 1)[-1] if "/" in book_id else book_id
            if not last_segment or (
                last_segment.isdigit()
                and not any(seg in path for seg in ("/novel/", "/book/", "/read/", "/detail/"))
            ):
                continue

            seen_urls.add(full_url)
            books.append(self._shelf_book(a_tag, a_tag, title, full_url, base_url))

        return books

    async def detect_bookshelf_url(self) -> str | None:
        """Return the first same-origin shelf link in the site's navigation."""
        base = self.base_url.split("##", 1)[0]
        links = self._shelf_links(BeautifulSoup(await self._get(base), "lxml"), base)
        return next(iter(links), None)

    def check_login_status(self, html: str) -> bool:
        """Check if the current login session is still valid.

        Uses loginCheckJs from the book source config. Returns True
        if login is valid, False if redirect/logout is detected.
        Now uses real JS runtime for loginCheckJs evaluation.
        """
        check_js = self.config.get("loginCheckJs", "")
        if not check_js or not check_js.strip():
            return True  # No check configured, assume valid

        if self.engine:
            return self.engine.eval_login_check_js(check_js, html)

        # Fallback to pattern evaluation
        try:
            result = try_eval_js_pattern(check_js, html)
            if result is not None:
                result_str = str(result).strip().lower()
                if any(w in result_str for w in ("login", "logout", "redirect", "false", "0", "null", "undefined")):
                    logger.warning(f"Login check failed for {self.display_name}: {result_str[:100]}")
                    return False
        except Exception as e:
            logger.warning(f"Login check error for {self.display_name}: {e}")

        return True  # Assume valid on error
