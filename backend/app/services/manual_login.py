"""Short-lived, user-owned Playwright sessions for interactive source login."""

import asyncio
import base64
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from app.services.proxy_config import playwright_context_kwargs

logger = logging.getLogger(__name__)


@dataclass
class ManualLoginSession:
    user_id: str
    credential_id: str
    source_id: str
    source_name: str
    base_url: str
    login_url: str
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_used: float = field(default_factory=time.monotonic)
    expiry_task: asyncio.Task | None = None
    _browser: Any = None
    _context: Any = None
    _page: Any = None
    _pw: Any = None

    async def start(self, username: str, password: str) -> dict:
        """Open one browser on the configured route. Never retain the password."""
        from playwright.async_api import async_playwright

        kwargs = playwright_context_kwargs(self.login_url)
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-setuid-sandbox"],
        )
        self._context = await self._browser.new_context(
            viewport={"width": 1280, "height": 800},
            locale="zh-CN",
            **kwargs,
        )
        self._page = await self._context.new_page()
        for attempt in range(2):
            try:
                await self._page.goto(self.login_url, wait_until="domcontentloaded", timeout=20000)
                break
            except Exception as exc:
                logger.warning("Login navigation failed (%s)", type(exc).__name__)
                if attempt:
                    raise ConnectionError("Login page unavailable") from None

        # A redirect may lead to a different site. Leave the form to the
        # user there, and never put the username into a site's search box.
        if self.origin() == urlsplit(self.base_url)[:2]:
            try:
                await self._try_fill_credentials(username, password)
            except Exception:
                logger.debug("Login form needs manual input")
        return await self.snapshot()

    async def _try_fill_credentials(self, username: str, password: str) -> None:
        password_input = await self._page.query_selector("input[type=password]:visible")
        if not password_input or not await password_input.evaluate(
            "el => !el.form || new URL(el.form.action, location.href).origin === location.origin"
        ):
            return
        account = await self._page.query_selector(
            "input:is([name=username],[name=user],[name=account],[type=email],[autocomplete=username]):visible"
        )
        if account:
            await account.fill(username, timeout=1500)
        await password_input.fill(password, timeout=1500)

    def origin(self) -> tuple[str, str]:
        return urlsplit(self._page.url)[:2]

    async def snapshot(self) -> dict[str, str]:
        data = await self._page.screenshot(type="jpeg", quality=80, full_page=False, timeout=10000)
        scheme, host = self.origin()
        return {
            "screenshot": "data:image/jpeg;base64," + base64.b64encode(data).decode(),
            "origin": f"{scheme}://{host}" if scheme in ("http", "https") else "",
        }

    async def _after_action(self) -> dict[str, str]:
        # Keep interactive clicks responsive on pages with long-lived requests.
        await self._page.wait_for_timeout(350)
        try:
            await self._page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        return await self.snapshot()

    async def click(self, x: int, y: int) -> dict[str, str]:
        await self._page.mouse.click(x, y)
        return await self._after_action()

    async def type_text(self, text: str) -> dict[str, str]:
        await self._page.keyboard.insert_text(text)
        return await self.snapshot()

    async def press_key(self, key: str) -> dict[str, str]:
        await self._page.keyboard.press(key)
        return await self._after_action()

    async def scroll(self, delta_y: int) -> dict[str, str]:
        await self._page.evaluate("delta => window.scrollBy(0, delta)", delta_y)
        return await self.snapshot()

    async def get_url(self) -> str:
        return self._page.url

    async def source_cookies(self) -> str:
        """Exclude unrelated cookies from embedded pages and login providers."""
        cookies = await self._context.cookies(self.base_url)
        return "; ".join(
            f"{c['name']}={c['value']}" for c in cookies
            if c.get("name") and c.get("value")
        )

    async def close(self) -> None:
        for resource, method in (
            (self._context, "close"), (self._browser, "close"), (self._pw, "stop"),
        ):
            if resource is not None:
                try:
                    await getattr(resource, method)()
                except Exception:
                    logger.debug("Login browser resource was already closed")
        self._context = self._browser = self._page = self._pw = None


class ManualLoginManager:
    """Register only ready sessions. An abandoned tab must not keep Chromium alive."""

    IDLE_SECONDS = 300
    _sessions: dict[str, ManualLoginSession] = {}

    @classmethod
    async def start(cls, session: ManualLoginSession, username: str, password: str) -> dict:
        try:
            result = await session.start(username, password)
            if not result.get("screenshot"):
                raise RuntimeError("Missing browser screenshot")
        except BaseException:
            await session.close()
            raise
        session.last_used = time.monotonic()
        cls._sessions[session.session_id] = session
        session.expiry_task = asyncio.create_task(cls._expire(session))
        return result

    @classmethod
    def get_session(cls, session_id: str) -> ManualLoginSession | None:
        return cls._sessions.get(session_id)

    @classmethod
    async def _expire(cls, session: ManualLoginSession) -> None:
        remaining = cls.IDLE_SECONDS
        while True:
            await asyncio.sleep(remaining)
            async with session.lock:
                remaining = cls.IDLE_SECONDS - (time.monotonic() - session.last_used)
                if remaining <= 0:
                    await cls.remove(session)
                    return

    @classmethod
    async def remove(cls, session: ManualLoginSession) -> None:
        """Called with the session lock held, including on shutdown."""
        if cls._sessions.pop(session.session_id, None) is None:
            return
        if session.expiry_task and session.expiry_task is not asyncio.current_task():
            session.expiry_task.cancel()
        session.expiry_task = None
        await session.close()

    @classmethod
    async def close_all(cls) -> None:
        for session in list(cls._sessions.values()):
            async with session.lock:
                await cls.remove(session)
