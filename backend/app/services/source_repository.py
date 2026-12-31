"""HTTP access for online book source imports and the admin proxy check."""

import asyncio
import ssl
import time
from dataclasses import asdict, dataclass
from functools import cache
from typing import Literal

import httpx
from loguru import logger

from app.core.transient import is_transient_transport_error
from app.services.proxy_config import ProxyConfig, ProxyConfigError, get_proxy_config


YCKCEO_LISTING_PATH = "/yuedu/shuyuan/index.html"
PROXY_TEST_URL = "https://www.yckceo.com" + YCKCEO_LISTING_PATH
PROXY_REFERENCE_URL = "https://example.com/"


@dataclass(frozen=True)
class ProxyCheck:
    elapsed_ms: int
    status_code: int | None = None
    error: Literal["timeout", "proxy", "tls", "connect", "request"] | None = None
    tls_reason: Literal["self_signed", "expired", "hostname"] | None = None


@dataclass(frozen=True)
class ProxyTestResult(ProxyCheck):
    reference: ProxyCheck | None = None


@cache
def _probe_ssl_context() -> ssl.SSLContext:
    # Loading the CA bundle can block the event loop for seconds on Windows.
    # Share trust settings only. Connections and cookies stay per probe.
    return httpx.create_ssl_context(trust_env=False)


async def check_repository_proxy(config: ProxyConfig, *, compare: bool = False) -> ProxyTestResult:
    """Use the same submitted proxy for both fixed HTTPS targets. Never save it."""
    proxy = config.validated().proxy_for(PROXY_TEST_URL)
    if not proxy:
        raise ProxyConfigError("请先启用代理。")
    try:
        context = await asyncio.to_thread(_probe_ssl_context)
    except (OSError, ValueError):
        return ProxyTestResult(elapsed_ms=0, error="tls")
    reference = None
    if compare:
        primary, reference = await asyncio.gather(
            _probe(proxy, PROXY_TEST_URL, context), _probe(proxy, PROXY_REFERENCE_URL, context),
        )
    else:
        primary = await _probe(proxy, PROXY_TEST_URL, context)
    return ProxyTestResult(**asdict(primary), reference=reference)


async def _probe(proxy: str, url: str, context: ssl.SSLContext) -> ProxyCheck:
    """Check only the first response, with TLS verification and no fallback."""
    start = time.monotonic()
    status = None
    error = None
    tls_reason = None
    try:
        async with asyncio.timeout(12):
            async with httpx.AsyncClient(proxy=proxy, verify=context, trust_env=False, timeout=10) as client:
                # Only read response headers. No imported rules or login state.
                async with client.stream("GET", url) as response:
                    status = response.status_code
    except (TimeoutError, httpx.TimeoutException):
        error = "timeout"
    except httpx.ProxyError:
        error = "proxy"
    except httpx.ConnectError as exc:
        # HTTPX maps the certificate error through httpcore.
        cause = exc
        while not isinstance(cause, ssl.SSLError) and cause.__cause__ is not None:
            cause = cause.__cause__
        error = "tls" if isinstance(cause, ssl.SSLError) else "connect"
        if isinstance(cause, ssl.SSLCertVerificationError):
            # Return only a category, never the raw proxy or certificate text.
            message = (getattr(cause, "verify_message", "") or "").lower()
            if "self-signed" in message or "self signed" in message:
                tls_reason = "self_signed"
            elif "expired" in message:
                tls_reason = "expired"
            elif "hostname mismatch" in message:
                tls_reason = "hostname"
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        error = "request"
    return ProxyCheck(round((time.monotonic() - start) * 1000), status, error, tls_reason)


async def fetch_source_response(
    url: str,
    timeout: float = 30.0,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    cfg = get_proxy_config()
    proxy = cfg.proxy_for(url)

    async def fetch(route: str | None) -> httpx.Response:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            proxy=route,
            trust_env=False,
            # Preserve compatibility with existing TLS-intercepting deployments.
            verify=False,
        ) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            return resp

    try:
        return await fetch(proxy)
    except httpx.RequestError as exc:
        if (
            not proxy or not cfg.allow_direct_fallback
            or not is_transient_transport_error(exc)
            or isinstance(exc, httpx.PoolTimeout)
        ):
            raise
        # A proxy may have been replaced or direct access disabled during the wait.
        current = get_proxy_config()
        retry = current.proxy_for(url)
        if retry == proxy:
            if not current.allow_direct_fallback:
                raise
            retry = None
        logger.warning(
            "Source import via proxy failed ({}), retrying {}",
            type(exc).__name__, "new proxy" if retry else "direct",
        )
    return await fetch(retry)
