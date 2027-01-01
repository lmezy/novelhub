"""Cover and content-image fetching for the YueDu plugin.

Split out of the ``YueduPlugin`` god class.  Manga pages reference
placeholder URLs that never exist, so a 404/410 is remembered (with a
TTL) instead of costing every chapter three retries for the same dead
URL.  A CDN failure must not be recorded against the *source* host's
transport health, which is a mistake this module exists to avoid.
"""

import asyncio
import random
import re
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlparse

import httpx
from bs4 import Tag

from app.core.transient import UpstreamBackoff
from app.crawler.plugins.yuedu.common import logger
from app.crawler.plugins.yuedu.urls import UrlsMixin
from app.services.proxy_config import ProxyConfigError


def image_sources(image: Tag) -> list[str]:
    """A lazy image's src often points at a spinner or a transparent pixel."""
    return [str(image[key]).strip() for key in ("data-src", "data-original", "data-lazy-src", "src")
            if image.get(key)]


def cover_candidates(value: Any) -> Iterator[str]:
    """Keep original URL options for fetching, but inspect only the actual image path."""
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from cover_candidates(item)
    elif isinstance(value, dict):
        yield from cover_candidates(value.get("url") or value.get("contentUrl") or value.get("@id"))
    elif isinstance(value, str):
        for line in value.splitlines():
            candidate = line.strip()
            bare = UrlsMixin._strip_url_options_suffix(candidate)
            if (bare.lower() in {"", "null", "undefined", "none", "false", "/"}
                    or bare.startswith(("#", "?")) or re.search(r'[\s<>{}"]', bare)):
                continue
            try:
                parsed = urlparse(bare)
                if parsed.scheme and (parsed.scheme not in ("http", "https") or not parsed.hostname):
                    continue
            except ValueError:
                continue
            # Directories like /img/, /images/ and /static/ also serve real books.
            name = parsed.path.rsplit("/", 1)[-1].lower()
            if (name.endswith(".svg") or "favicon" in name or re.fullmatch(
                r"(?:logo|icon|banner|qrcode|default|no[-_]?(?:pic|image|cover)|loading|lazyload|"
                r"placeholder|blank|spacer|pixel|avatar)(?:[-_@.][a-z0-9]+)*\.(?:jpe?g|png|gif|webp|avif)", name,
            )):
                continue
            yield candidate


class ImagesMixin:
    """Methods extracted from ``YueduPlugin``."""

    @classmethod
    def _image_known_missing(cls, url: str) -> bool:
        """Whether a CDN already answered 404/410 for ``url`` recently."""
        expiry = cls._missing_image_urls.get(url)
        if expiry is None:
            return False
        if expiry < time.monotonic():
            cls._missing_image_urls.pop(url, None)
            return False
        return True

    @classmethod
    def _remember_missing_image(cls, url: str) -> None:
        if len(cls._missing_image_urls) >= cls._missing_image_limit:
            cls._missing_image_urls.clear()
        cls._missing_image_urls[url] = time.monotonic() + cls._missing_image_ttl

    async def fetch_content_image(
        self,
        url: str,
        referer: str | None = None,
    ) -> tuple[bytes, str] | None:
        """Fetch one in-content image, applying imageDecode when configured."""
        result = await self._fetch_image(url, referer=referer)
        if result is None:
            return None
        data, content_type = result
        if self.engine:
            data = self.engine.decode_content_image(data) or data
        return data, content_type

    async def _fetch_image(
        self, url: str, *, referer: str | None = None, cover: bool = False,
    ) -> tuple[bytes, str] | None:
        if not url.startswith(("http://", "https://")):
            return None
        clean_url, options = self._split_options_suffix(url)
        url = clean_url or url
        if self._image_known_missing(url):
            return None
        headers = self._build_headers({
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
            **({"Referer": referer} if referer else {}),
            **(options or {}).get("headers", {}),
        }, url=url)
        if cover:
            headers.setdefault("Referer", self.base_url.rstrip("/") + "/")

        async def send(client: httpx.AsyncClient, _proxy: str | None, attempt: int) -> httpx.Response | None:
            nonlocal headers
            resp = await client.get(url, headers=headers)
            if resp.status_code == 403 and attempt == 0:
                headers = self._with_403_fallback(headers)
                await asyncio.sleep(1.0 + random.uniform(0.5, 1.0))
                return None
            if resp.status_code in (404, 410):
                self._remember_missing_image(url)
                return resp
            if self._is_transient_upstream_status(resp.status_code):
                await self._retry_status(url, resp, attempt)
                return None
            resp.raise_for_status()
            self._capture_cookie_jar(resp)
            return resp

        try:
            # A CDN failure must not demote the book site's proxy.
            response = await self._request_with_retries(url, send, track_health=False)
        except ProxyConfigError:
            raise
        except httpx.InvalidURL:
            logger.warning("Invalid image URL in book source")
            return None
        except UpstreamBackoff:
            if cover:  # Optional. The origin cooldown still applies.
                return None
            raise
        except Exception as exc:
            logger.warning(
                "Failed to fetch %s from %s: %s",
                "cover" if cover else "content image", self._origin(url),
                str(exc.response.status_code) if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__,
            )
            return None
        if response.status_code in (404, 410) or len(response.content) < 128:
            return None
        return response.content, response.headers.get("content-type", "")
