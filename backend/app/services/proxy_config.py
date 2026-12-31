"""Shared proxy settings for source imports, HTTP, browsers and JS requests."""

import json
import os
import tempfile
import threading
from dataclasses import asdict, dataclass, replace
from functools import lru_cache
from pathlib import Path
from urllib.parse import unquote, urlsplit


class ProxyConfigError(RuntimeError):
    """A saved config could not be used. Do not silently switch to direct."""


@dataclass
class ProxyConfig:
    enabled: bool = False
    https_proxy: str = ""
    http_proxy: str = ""
    allow_direct_fallback: bool = True

    def proxy_for(self, url: str) -> str | None:
        """One mixed port can serve both protocols. Use the target scheme for two."""
        if not self.enabled:
            return None
        if url.lower().startswith("http://"):
            server = self.http_proxy or self.https_proxy
        else:
            server = self.https_proxy or self.http_proxy
        if not server:
            raise ProxyConfigError("启用代理时请填写至少一个代理地址。")
        return server

    def validated(self) -> "ProxyConfig":
        cfg = replace(self, http_proxy=self.http_proxy.strip(), https_proxy=self.https_proxy.strip())
        if not cfg.enabled:
            return cfg
        if not (cfg.http_proxy or cfg.https_proxy):
            raise ProxyConfigError("启用代理时请填写至少一个代理地址。")
        for address in (cfg.https_proxy, cfg.http_proxy):
            if not address:
                continue
            try:
                parsed = urlsplit(address)
                if (
                    parsed.scheme not in {"http", "https"} or not parsed.hostname
                    or parsed.port == 0 or parsed.netloc.endswith(":")
                    or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
                    or any(c.isspace() or not c.isprintable() for c in address)
                ):
                    raise ValueError
            except ValueError:
                raise ProxyConfigError("代理地址格式错误，请填写 HTTP 或 HTTPS 代理地址。") from None
        return cfg


_lock = threading.Lock()

# Initialize from environment
_default_https = os.environ.get("HTTPS_PROXY", "") or os.environ.get("https_proxy", "")
_default_http = os.environ.get("HTTP_PROXY", "") or os.environ.get("http_proxy", "")

_config = ProxyConfig(
    enabled=bool(_default_https or _default_http),
    https_proxy=_default_https,
    http_proxy=_default_http or _default_https,
)


def _config_path() -> Path:
    """Where the proxy setting is persisted.

    Inside ``STORAGE_PATH`` -- that directory is the one mount every NovelHub
    container shares, while the parent (``/app``) is the image's own writable
    layer.  A file there survived until the container was recreated and then
    vanished silently, which on 2026-10-18 showed up as "alicesw cannot be
    reached any more" (the crawler has no direct route to it, so without the
    proxy every request failed) even though the admin page still had the
    setting on screen before the restart.
    """
    from app.core.config import settings
    return Path(settings.STORAGE_PATH) / "proxy_config.json"


def _legacy_config_path() -> Path:
    """The pre-2026-10-18 location, next to the image's ``/app`` directory.

    Still read (never written) so an install that saved its proxy before the
    move keeps working without the admin having to re-enter it.
    """
    from app.core.config import settings
    return Path(settings.STORAGE_PATH).parent / "proxy_config.json"


@lru_cache(maxsize=2)
def _read_config_file(path: Path, _signature: tuple[int, int, int]) -> ProxyConfig:
    """Check for atomic replacements on every call, parse only once per version."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
            raise ValueError
        if not isinstance(data.get("allow_direct_fallback", True), bool):
            raise ValueError
        return ProxyConfig(
            enabled=data["enabled"],
            https_proxy=data.get("https_proxy") or "",
            http_proxy=data.get("http_proxy") or "",
            allow_direct_fallback=data.get("allow_direct_fallback", True),
        ).validated()
    except (ValueError, AttributeError):
        raise ProxyConfigError("代理配置文件格式错误，请检查 proxy_config.json。") from None


def get_proxy_config() -> ProxyConfig:
    with _lock:
        try:
            for path in (_config_path(), _legacy_config_path()):
                try:
                    stat = path.stat()
                except FileNotFoundError:
                    continue
                return replace(_read_config_file(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size)))
        except OSError as exc:
            raise ProxyConfigError("无法读取代理配置，请检查共享书库目录的挂载和读取权限。") from exc
        return replace(_config)


def set_proxy_config(cfg: ProxyConfig) -> ProxyConfig:
    cfg = cfg.validated()
    with _lock:
        path = _config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # API workers may write concurrently. Never share a staging file or
        # report a change before it is visible to the crawler.
        tmp = tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=".proxy-", suffix=".tmp", mode="w", encoding="utf-8", delete=False,
        )
        try:
            with tmp:
                json.dump(asdict(cfg), tmp, ensure_ascii=False)
            os.replace(tmp.name, path)
            _read_config_file.cache_clear()
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return cfg


def get_playwright_proxy(url: str = "") -> dict | None:
    """Return Playwright proxy dict or None if disabled."""
    server = get_proxy_config().proxy_for(url)
    if not server:
        return None
    parsed = urlsplit(server)
    proxy = {"server": server}
    if parsed.username is not None:
        proxy["server"] = parsed.scheme + "://" + parsed.netloc.rsplit("@", 1)[-1]
        proxy["username"] = unquote(parsed.username)
        proxy["password"] = unquote(parsed.password or "")
    return proxy


def playwright_context_kwargs(url: str = "") -> dict:
    """Context kwargs that keep a Playwright context on the configured proxy.

    ``browser.new_context(**playwright_context_kwargs())`` makes the browser's
    egress match the proxied HTTP path.  A context that connects directly
    cannot open blocked sites, and cookies like ``cf_clearance`` are bound to
    the egress IP, so a direct context invalidates the session the proxied
    path obtained.
    """
    proxy = get_playwright_proxy(url)
    return {"proxy": proxy} if proxy else {}
