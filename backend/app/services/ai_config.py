"""AI provider configuration.

The AI feature used to be configurable only through ``AI_*`` environment
variables, which means changing a model or pasting a key required rebuilding
the backend container.  The configuration now lives in ``app_settings`` (like
auto-sync and registration approval) and is editable from the admin UI, with
the environment variables kept as defaults so existing deployments keep
working.

API keys are stored encrypted (AES-GCM via ``COOKIE_SECRET``), the same
treatment cookies get: the repository and the database dumps never carry a
plaintext credential.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any, Mapping
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from loguru import logger

from app.models.app_setting import AppSetting
from app.services.cookie_crypto import decrypt_cookie, encrypt_cookie

# -- app_settings keys -------------------------------------------------------

AI_ENABLED_KEY = "ai_enabled"
AI_PROVIDER_KEY = "ai_provider"
AI_BASE_URL_KEY = "ai_base_url"
AI_API_KEY_KEY = "ai_api_key"
AI_MODEL_KEY = "ai_model"
AI_TEMPERATURE_KEY = "ai_temperature"
AI_MAX_TOKENS_KEY = "ai_max_tokens"
AI_TIMEOUT_KEY = "ai_timeout"
AI_USE_PROXY_KEY = "ai_use_proxy"
AI_PROXY_URL_KEY = "ai_proxy_url"
AI_CONTEXT_CHARS_KEY = "ai_context_chars"
AI_RAG_ENABLED_KEY = "ai_rag_enabled"
AI_RAG_TOP_K_KEY = "ai_rag_top_k"
#: When a reader opens a book, queue it for background RAG indexing.  Off by
#: default: every indexed book costs embedding tokens and Postgres space.
AI_RAG_AUTO_INDEX_KEY = "ai_rag_auto_index"
AI_EMBEDDING_PROVIDER_KEY = "ai_embedding_provider"
AI_EMBEDDING_BASE_URL_KEY = "ai_embedding_base_url"
AI_EMBEDDING_API_KEY_KEY = "ai_embedding_api_key"
AI_EMBEDDING_MODEL_KEY = "ai_embedding_model"
AI_AUTO_DIAGNOSE_KEY = "ai_auto_diagnose"
#: The saved provider list (JSON) and which entry is in use.  The single set of
#: ``ai_provider`` / ``ai_base_url`` / ``ai_model`` / ``ai_api_key`` keys above
#: stays authoritative only while no provider list is stored, so every existing
#: install (and the environment-variable fallbacks) keeps working unchanged.
AI_PROFILES_KEY = "ai_providers"
AI_ACTIVE_PROFILE_KEY = "ai_active_profile"
AI_EMBEDDING_PROFILES_KEY = "ai_embedding_providers"
AI_ACTIVE_EMBEDDING_PROFILE_KEY = "ai_active_embedding_profile"
LEGACY_EMBEDDING_PROFILE_ID = "legacy-embedding"

ALL_KEYS = (
    AI_ENABLED_KEY,
    AI_PROVIDER_KEY,
    AI_BASE_URL_KEY,
    AI_API_KEY_KEY,
    AI_MODEL_KEY,
    AI_TEMPERATURE_KEY,
    AI_MAX_TOKENS_KEY,
    AI_TIMEOUT_KEY,
    AI_USE_PROXY_KEY,
    AI_PROXY_URL_KEY,
    AI_CONTEXT_CHARS_KEY,
    AI_RAG_ENABLED_KEY,
    AI_RAG_TOP_K_KEY,
    AI_RAG_AUTO_INDEX_KEY,
    AI_EMBEDDING_PROVIDER_KEY,
    AI_EMBEDDING_BASE_URL_KEY,
    AI_EMBEDDING_API_KEY_KEY,
    AI_EMBEDDING_MODEL_KEY,
    AI_AUTO_DIAGNOSE_KEY,
    AI_PROFILES_KEY,
    AI_ACTIVE_PROFILE_KEY,
    AI_EMBEDDING_PROFILES_KEY,
    AI_ACTIVE_EMBEDDING_PROFILE_KEY,
)

#: Upper bound for the saved provider list: a runaway client must not be able to
#: grow one ``app_settings`` row forever.
MAX_PROFILES = 20

#: Keys that survive from a submitted provider entry into the stored JSON, so a
#: client cannot smuggle arbitrary data into the row.
PROFILE_FIELDS = ("id", "name", "provider", "base_url", "model", "api_key")

#: ``AIConfig`` field name -> stored setting key.  Callers (the admin route, the
#: UI) speak in field names, storage speaks in ``ai_*`` keys.
FIELD_TO_KEY = {
    "enabled": AI_ENABLED_KEY,
    "provider": AI_PROVIDER_KEY,
    "base_url": AI_BASE_URL_KEY,
    "api_key": AI_API_KEY_KEY,
    "model": AI_MODEL_KEY,
    "temperature": AI_TEMPERATURE_KEY,
    "max_tokens": AI_MAX_TOKENS_KEY,
    "timeout": AI_TIMEOUT_KEY,
    "use_proxy": AI_USE_PROXY_KEY,
    "proxy_url": AI_PROXY_URL_KEY,
    "context_chars": AI_CONTEXT_CHARS_KEY,
    "rag_enabled": AI_RAG_ENABLED_KEY,
    "rag_top_k": AI_RAG_TOP_K_KEY,
    "rag_auto_index": AI_RAG_AUTO_INDEX_KEY,
    "embedding_provider": AI_EMBEDDING_PROVIDER_KEY,
    "embedding_base_url": AI_EMBEDDING_BASE_URL_KEY,
    "embedding_api_key": AI_EMBEDDING_API_KEY_KEY,
    "embedding_model": AI_EMBEDDING_MODEL_KEY,
    "auto_diagnose": AI_AUTO_DIAGNOSE_KEY,
    "profiles": AI_PROFILES_KEY,
    "active_profile_id": AI_ACTIVE_PROFILE_KEY,
    "embedding_profiles": AI_EMBEDDING_PROFILES_KEY,
    "active_embedding_profile_id": AI_ACTIVE_EMBEDDING_PROFILE_KEY,
}

# -- provider presets --------------------------------------------------------

# ``kind`` selects the wire protocol: OpenAI-compatible ``/chat/completions``
# (which every Chinese vendor and every local runtime speaks) or Anthropic's
# ``/v1/messages``.  ``needs_key`` marks providers that legitimately run
# without a credential (a local Ollama), so "no key" is not reported as a
# configuration error for them.
PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "openai": {
        "label": "OpenAI",
        "kind": "openai",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "embedding_model": "text-embedding-3-small",
    },
    "deepseek": {
        "label": "DeepSeek",
        "kind": "openai",
        "base_url": "https://api.deepseek.com/v1",
        # Model names on this endpoint change: a wrong name is answered with
        # 400 "The supported API model names are ..." (the admin UI turns that
        # answer into clickable buttons) and /v1/models lists the truth.
        "model": "deepseek-flash",
        "embedding_model": "",
    },
    "qwen": {
        "label": "通义千问 / DashScope",
        "kind": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "embedding_model": "text-embedding-v3",
    },
    "moonshot": {
        "label": "Kimi / Moonshot",
        "kind": "openai",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
        "embedding_model": "",
    },
    "zhipu": {
        "label": "智谱 GLM",
        "kind": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
        "embedding_model": "embedding-3",
    },
    "siliconflow": {
        "label": "SiliconFlow",
        "kind": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-7B-Instruct",
        "embedding_model": "BAAI/bge-m3",
    },
    "ollama": {
        "label": "Ollama（本地）",
        "kind": "openai",
        "base_url": "http://localhost:11434/v1",
        "model": "qwen2.5:7b",
        "embedding_model": "nomic-embed-text",
        "needs_key": False,
    },
    "claude": {
        "label": "Anthropic Claude",
        "kind": "anthropic",
        "base_url": "https://api.anthropic.com",
        "model": "claude-3-5-haiku-latest",
        "embedding_model": "",
    },
    "hermes": {
        "label": "Hermes（本地）",
        "kind": "openai",
        "base_url": "http://localhost:8080/v1",
        "model": "hermes-3",
        "embedding_model": "",
        "needs_key": False,
    },
    "custom": {
        "label": "自定义（OpenAI 兼容）",
        "kind": "openai",
        "base_url": "",
        "model": "",
        "embedding_model": "",
    },
}

DEFAULT_PROVIDER = "openai"

#: Embedding defaults for providers that can serve vectors but are picked as an
#: embedding provider independently of the chat provider.
EMBEDDING_PRESETS: dict[str, dict[str, str]] = {
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "text-embedding-3-small",
    },
    "qwen": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "text-embedding-v3",
    },
    "zhipu": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "embedding-3",
    },
    "siliconflow": {
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "BAAI/bge-m3",
    },
    "ollama": {
        "base_url": "http://localhost:11434/v1",
        "model": "nomic-embed-text",
    },
}

#: Providers known to expose an OpenAI-compatible ``/embeddings`` endpoint.
EMBEDDING_CAPABLE = ("openai", "qwen", "zhipu", "siliconflow", "ollama", "custom")

MASKED_KEY = "********"


def normalize_provider(name: str | None) -> str:
    value = str(name or "").strip().lower()
    return value if value in PROVIDER_PRESETS else DEFAULT_PROVIDER


def provider_kind(provider: str | None) -> str:
    preset = PROVIDER_PRESETS.get(normalize_provider(provider), {})
    return str(preset.get("kind") or "openai")


def _preset(provider: str | None) -> dict[str, Any]:
    return PROVIDER_PRESETS.get(normalize_provider(provider), {})


def _embedding_preset(provider: str | None) -> dict[str, str]:
    key = normalize_provider(provider)
    if key in EMBEDDING_PRESETS:
        return EMBEDDING_PRESETS[key]
    # Fall back to the chat preset's embedding hint (may be empty).
    preset = _preset(key)
    return {
        "base_url": str(preset.get("base_url") or ""),
        "model": str(preset.get("embedding_model") or ""),
    }


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _as_float(value: Any, default: float) -> float:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def encrypt_secret(value: str) -> str:
    if not value:
        return ""
    return "enc:" + encrypt_cookie(value)


def decrypt_secret(value: str) -> str:
    """Decrypt a stored secret, tolerating legacy plaintext values.

    A stored value that cannot be decrypted (for example after ``COOKIE_SECRET``
    was rotated) resolves to an empty key: the admin UI then reports "API Key
    empty" instead of sending a base64 blob upstream and surfacing a 401.
    """
    text = str(value or "")
    if not text:
        return ""
    if text.startswith("enc:"):
        try:
            return decrypt_cookie(text[4:])
        except Exception as exc:
            logger.warning(
                "Stored AI credential could not be decrypted ({}); "
                "re-enter it in the admin AI settings.", type(exc).__name__,
            )
            return ""
    return text


@dataclass(frozen=True)
class AIProviderProfile:
    """One saved model provider (vendor + endpoint + key + model).

    The admin UI keeps a list of these so switching between vendors -- the
    DeepSeek key, the local Ollama, a proxy endpoint -- does not mean retyping
    the key and the model every time.  ``api_key`` is plaintext in memory and
    encrypted at rest, exactly like the single-provider key it replaces; the API
    only ever returns whether a key is set plus a masked hint.
    """

    id: str
    name: str = ""
    provider: str = DEFAULT_PROVIDER
    base_url: str = ""
    model: str = ""
    api_key: str = ""

    @property
    def provider_label(self) -> str:
        return str(_preset(self.provider).get("label") or self.provider)

    @property
    def label(self) -> str:
        """What the UI lists: the admin's name, else the vendor's name."""
        return self.name.strip() or self.provider_label

    @property
    def effective_base_url(self) -> str:
        return (self.base_url or str(_preset(self.provider).get("base_url") or "")).rstrip("/")

    @property
    def effective_model(self) -> str:
        return self.model or str(_preset(self.provider).get("model") or "")

    @property
    def needs_key(self) -> bool:
        return bool(_preset(self.provider).get("needs_key", True))

    @property
    def configured(self) -> bool:
        if not self.effective_base_url or not self.effective_model:
            return False
        return bool(self.api_key) or not self.needs_key

    def public_dict(self, *, active: bool = False, embedding: bool = False) -> dict[str, Any]:
        effective_base_url = self.effective_base_url
        effective_model = self.effective_model
        provider_label = self.provider_label
        if embedding:
            preset = _embedding_preset(self.provider) if self.provider else {}
            effective_base_url = (self.base_url or preset.get("base_url", "")).rstrip("/")
            effective_model = self.model or preset.get("model", "")
            if not self.provider:
                provider_label = ""
        return {
            "id": self.id,
            "name": self.name,
            "label": self.label if provider_label else self.name.strip(),
            "provider": self.provider,
            "provider_label": provider_label,
            "base_url": self.base_url,
            "effective_base_url": effective_base_url,
            "model": self.model,
            "effective_model": effective_model,
            "api_key_set": bool(self.api_key),
            "api_key_hint": _key_hint(self.api_key),
            "configured": bool(effective_base_url and effective_model and (self.api_key or not self.needs_key)),
            "active": active,
        }


def parse_profiles(raw: Any, *, embedding: bool = False) -> list[AIProviderProfile]:
    """Read the stored provider list, tolerant of anything unusable.

    A row written by a future version, a truncated JSON blob or a hand-edited
    value must not take the AI settings page down: entries that do not parse are
    skipped, and duplicate ids keep the first occurrence.
    """
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return []
        try:
            raw = json.loads(text)
        except (ValueError, TypeError):
            logger.warning("Stored AI provider list is not valid JSON; ignoring it.")
            return []
    if not isinstance(raw, list):
        return []

    profiles: list[AIProviderProfile] = []
    seen: set[str] = set()
    for entry in raw[:MAX_PROFILES]:
        if not isinstance(entry, dict):
            continue
        profile = profile_from_entry(entry, embedding=embedding)
        if profile is None or profile.id in seen:
            continue
        seen.add(profile.id)
        profiles.append(profile)
    return profiles


def profile_from_entry(entry: Mapping[str, Any], *, embedding: bool = False) -> AIProviderProfile | None:
    """Build one profile from a stored/submitted entry, or ``None`` if unusable."""
    profile_id = str(entry.get("id") or "").strip()
    if not profile_id:
        return None
    api_key = str(entry.get("api_key") or "")
    provider = str(entry.get("provider") or "").strip()
    return AIProviderProfile(
        id=profile_id,
        name=str(entry.get("name") or "").strip(),
        provider="" if embedding and not provider else normalize_provider(provider),
        base_url=str(entry.get("base_url") or "").strip(),
        model=str(entry.get("model") or "").strip(),
        api_key=decrypt_secret(api_key) if api_key else "",
    )


def serialize_profiles(profiles: "list[AIProviderProfile]") -> str:
    """JSON for storage: keys encrypted, nothing else added."""
    return json.dumps(
        [
            {
                "id": profile.id,
                "name": profile.name,
                "provider": profile.provider,
                "base_url": profile.base_url,
                "model": profile.model,
                "api_key": encrypt_secret(profile.api_key),
            }
            for profile in profiles
        ],
        ensure_ascii=False,
    )


@dataclass(frozen=True)
class AIConfig:
    """Resolved AI configuration (chat + embeddings)."""

    enabled: bool = False
    provider: str = DEFAULT_PROVIDER
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    temperature: float = 0.7
    max_tokens: int = 2048
    timeout: float = 90.0
    use_proxy: bool = False
    proxy_url: str = ""
    context_chars: int = 24000
    rag_enabled: bool = True
    rag_top_k: int = 6
    #: Queue a book for background indexing when a reader opens it.  Off by
    #: default: it spends embedding tokens and Postgres space without asking.
    rag_auto_index: bool = False
    embedding_provider: str = ""
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_model: str = ""
    #: When a sync task ends in an error state, ask the model to explain it.
    #: The answer is advice only -- nothing is ever applied without an admin
    #: approving the proposal it may produce.
    auto_diagnose: bool = True
    #: Saved provider list and the entry in use.  Empty means "no list saved":
    #: the single-provider fields above (and the environment) stay authoritative.
    profiles: tuple[AIProviderProfile, ...] = ()
    active_profile_id: str = ""
    embedding_profiles: tuple[AIProviderProfile, ...] = ()
    active_embedding_profile_id: str = ""

    # -- derived ------------------------------------------------------------

    @property
    def active_profile(self) -> AIProviderProfile | None:
        if not self.profiles:
            return None
        for profile in self.profiles:
            if profile.id == self.active_profile_id:
                return profile
        return self.profiles[0]

    @property
    def kind(self) -> str:
        return provider_kind(self.provider)

    @property
    def effective_base_url(self) -> str:
        return (self.base_url or str(_preset(self.provider).get("base_url") or "")).rstrip("/")

    @property
    def effective_model(self) -> str:
        return self.model or str(_preset(self.provider).get("model") or "")

    @property
    def provider_label(self) -> str:
        return str(_preset(self.provider).get("label") or self.provider)

    @property
    def needs_key(self) -> bool:
        return bool(_preset(self.provider).get("needs_key", True))

    @property
    def effective_embedding_provider(self) -> str:
        return normalize_provider(self.embedding_provider or self.provider)

    @property
    def effective_embedding_base_url(self) -> str:
        if self.embedding_base_url:
            return self.embedding_base_url.rstrip("/")
        if self.embedding_provider and (self.embedding_profiles or self.embedding_provider != self.provider):
            return str(_embedding_preset(self.embedding_provider).get("base_url") or "").rstrip("/")
        return self.effective_base_url

    @property
    def effective_embedding_model(self) -> str:
        if self.embedding_model:
            return self.embedding_model
        return str(_embedding_preset(self.effective_embedding_provider).get("model") or "")

    @property
    def embedding_space(self) -> str:
        identity = [self.effective_embedding_provider, self.effective_embedding_base_url,
                    self.effective_embedding_model]
        return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()

    @property
    def effective_embedding_api_key(self) -> str:
        if self.embedding_profiles and (self.embedding_provider or self.embedding_base_url):
            return self.embedding_api_key
        return self.embedding_api_key or self.api_key

    def legacy_embedding_profile(self) -> AIProviderProfile:
        # The legacy single-provider config may already be using the chat key
        # with a dedicated endpoint. Carry it over only for that same endpoint.
        dedicated = bool(self.embedding_provider or self.embedding_base_url)
        return AIProviderProfile(
            id=LEGACY_EMBEDDING_PROFILE_ID,
            provider=self.embedding_provider,
            base_url=self.embedding_base_url or (self.effective_embedding_base_url if dedicated else ""),
            model=self.embedding_model,
            api_key=self.effective_embedding_api_key if dedicated else self.embedding_api_key,
        )

    @property
    def embeddings_supported(self) -> bool:
        """Whether an embeddings request has somewhere sensible to go.

        Inheriting the *chat* endpoint only works for vendors that really serve
        ``/embeddings`` on the same base URL.  A "custom" chat endpoint used to
        inherit it and answer a bare 404 ("is not a registered API route"), so
        the inherited case now requires the vendor to document an embeddings
        API (``EMBEDDING_PRESETS``).  An explicitly configured embedding base
        URL, or a different embedding provider, always counts.
        """
        if not self.effective_embedding_base_url or not self.effective_embedding_model:
            return False
        if self.embedding_base_url:
            return True
        if self.effective_embedding_provider != self.provider:
            return self.effective_embedding_provider in EMBEDDING_CAPABLE
        if self.effective_embedding_provider not in EMBEDDING_CAPABLE:
            return False
        return bool(_embedding_preset(self.effective_embedding_provider).get("model"))

    @property
    def configured(self) -> bool:
        """Whether a chat request has everything it needs to be attempted."""
        if not self.enabled:
            return False
        if not self.effective_base_url or not self.effective_model:
            return False
        if self.needs_key and not self.api_key:
            return False
        return True

    def public_dict(self) -> dict[str, Any]:
        """Configuration for the admin UI: never includes the raw key."""
        embedding_profiles = self.embedding_profiles or (self.legacy_embedding_profile(),)
        embedding_profile_id = self.active_embedding_profile_id or embedding_profiles[0].id
        return {
            "enabled": self.enabled,
            "configured": self.configured,
            "provider": self.provider,
            "provider_label": self.provider_label,
            "provider_kind": self.kind,
            "base_url": self.base_url,
            "effective_base_url": self.effective_base_url,
            "model": self.model,
            "effective_model": self.effective_model,
            "api_key_set": bool(self.api_key),
            "api_key_hint": _key_hint(self.api_key),
            "temperature": self.temperature,
            "max_tokens": self.max_tokens,
            "timeout": self.timeout,
            "use_proxy": self.use_proxy,
            "proxy_url": self.proxy_url,
            "context_chars": self.context_chars,
            "rag_enabled": self.rag_enabled,
            "rag_top_k": self.rag_top_k,
            "rag_auto_index": self.rag_auto_index,
            "embedding_provider": self.embedding_provider,
            "embedding_base_url": self.embedding_base_url,
            "embedding_model": self.embedding_model,
            "effective_embedding_model": self.effective_embedding_model,
            "effective_embedding_base_url": self.effective_embedding_base_url,
            "embedding_api_key_set": bool(self.embedding_api_key),
            "embeddings_supported": self.embeddings_supported,
            "embedding_profiles": [
                profile.public_dict(active=profile.id == embedding_profile_id, embedding=True)
                for profile in embedding_profiles
            ],
            "active_embedding_profile_id": embedding_profile_id,
            "embedding_profile_source": "profiles" if self.embedding_profiles else "single",
            "auto_diagnose": self.auto_diagnose,
            "profiles": [
                profile.public_dict(active=profile.id == self.active_profile_id)
                for profile in self.profiles
            ],
            "active_profile_id": self.active_profile_id,
            #: "profiles" once a provider list is saved, otherwise the single
            #: set of keys above is what the AI service actually uses.  The UI
            #: says so instead of showing a list that has no effect.
            "profile_source": "profiles" if self.profiles else "single",
            "providers": [
                {
                    "value": name,
                    "label": str(preset.get("label") or name),
                    "kind": preset.get("kind", "openai"),
                    "base_url": preset.get("base_url", ""),
                    "model": preset.get("model", ""),
                    "embedding_model": preset.get("embedding_model", ""),
                    "needs_key": bool(preset.get("needs_key", True)),
                    "embeddings": name in EMBEDDING_CAPABLE,
                }
                for name, preset in PROVIDER_PRESETS.items()
            ],
        }


def _key_hint(api_key: str) -> str:
    """A short, non-reversible hint so the admin can tell which key is stored."""
    key = str(api_key or "")
    if not key:
        return ""
    if len(key) <= 8:
        return MASKED_KEY
    return f"{key[:3]}{MASKED_KEY}{key[-4:]}"


def resolve_ai_config(
    stored: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> AIConfig:
    """Build an :class:`AIConfig` from stored settings plus env defaults.

    ``stored`` wins over ``env`` for every field, so an admin can override a
    container-level default without a rebuild while an un-configured install
    still picks up ``AI_API_KEY`` etc.
    """
    stored = {k: v for k, v in (stored or {}).items() if v is not None}
    env = env if env is not None else os.environ

    def pick(key: str, env_name: str, default: str = "") -> str:
        if key in stored and str(stored[key]).strip() != "":
            return str(stored[key]).strip()
        value = env.get(env_name, "")
        return str(value).strip() if value else default

    # A saved provider list owns the vendor fields; the single-provider keys are
    # the fallback (existing installs, environment defaults) and the target of
    # an update that does not mention the list at all.
    profiles = tuple(parse_profiles(stored.get(AI_PROFILES_KEY)))
    requested_active = str(stored.get(AI_ACTIVE_PROFILE_KEY) or "").strip()
    active = None
    if profiles:
        active = next(
            (profile for profile in profiles if profile.id == requested_active),
            profiles[0],
        )
    active_profile_id = active.id if active is not None else ""

    if active is not None:
        provider = normalize_provider(active.provider)
        preset = _preset(provider)
        api_key = active.api_key
        base_url = active.base_url or str(preset.get("base_url") or "")
        model = active.model or str(preset.get("model") or "")
    else:
        provider = normalize_provider(pick(AI_PROVIDER_KEY, "AI_PROVIDER", DEFAULT_PROVIDER))
        preset = _preset(provider)

        api_key = pick(AI_API_KEY_KEY, "AI_API_KEY")
        if api_key:
            api_key = decrypt_secret(api_key)

        base_url = pick(AI_BASE_URL_KEY, "AI_BASE_URL", str(preset.get("base_url") or ""))
        model = pick(AI_MODEL_KEY, "AI_MODEL", str(preset.get("model") or ""))

    embedding_provider_raw = pick(AI_EMBEDDING_PROVIDER_KEY, "AI_EMBEDDING_PROVIDER")
    embedding_provider = (
        normalize_provider(embedding_provider_raw) if embedding_provider_raw else ""
    )
    embedding_api_key = pick(AI_EMBEDDING_API_KEY_KEY, "AI_EMBEDDING_API_KEY")
    if embedding_api_key:
        embedding_api_key = decrypt_secret(embedding_api_key)
    embedding_base_url = pick(AI_EMBEDDING_BASE_URL_KEY, "AI_EMBEDDING_BASE_URL")
    embedding_model = pick(AI_EMBEDDING_MODEL_KEY, "AI_EMBEDDING_MODEL")
    embedding_profiles = tuple(parse_profiles(stored.get(AI_EMBEDDING_PROFILES_KEY), embedding=True))
    active_embedding_id = ""
    if embedding_profiles:
        requested_id = str(stored.get(AI_ACTIVE_EMBEDDING_PROFILE_KEY) or "").strip()
        active_embedding = next(
            (profile for profile in embedding_profiles if profile.id == requested_id),
            embedding_profiles[0],
        )
        active_embedding_id = active_embedding.id
        embedding_provider = active_embedding.provider
        embedding_base_url = active_embedding.base_url
        embedding_model = active_embedding.model
        embedding_api_key = active_embedding.api_key

    enabled_raw = pick(AI_ENABLED_KEY, "AI_ENABLED")
    if enabled_raw == "":
        # Nothing explicit: an install with a key (or a keyless local runtime)
        # is considered on, everything else off.
        enabled = bool(api_key) or not bool(preset.get("needs_key", True))
    else:
        enabled = _truthy(enabled_raw)

    return AIConfig(
        enabled=enabled,
        provider=provider,
        base_url=base_url,
        api_key=api_key,
        model=model,
        temperature=_as_float(pick(AI_TEMPERATURE_KEY, "AI_TEMPERATURE", "0.7"), 0.7),
        max_tokens=_as_int(pick(AI_MAX_TOKENS_KEY, "AI_MAX_TOKENS", "2048"), 2048),
        timeout=_as_float(pick(AI_TIMEOUT_KEY, "AI_TIMEOUT", "90"), 90.0),
        use_proxy=_truthy(pick(AI_USE_PROXY_KEY, "AI_USE_PROXY")),
        proxy_url=pick(AI_PROXY_URL_KEY, "AI_PROXY_URL"),
        context_chars=_as_int(pick(AI_CONTEXT_CHARS_KEY, "AI_CONTEXT_CHARS", "24000"), 24000),
        rag_enabled=_truthy(pick(AI_RAG_ENABLED_KEY, "AI_RAG_ENABLED"), True),
        rag_top_k=_as_int(pick(AI_RAG_TOP_K_KEY, "AI_RAG_TOP_K", "6"), 6),
        rag_auto_index=_truthy(pick(AI_RAG_AUTO_INDEX_KEY, "AI_RAG_AUTO_INDEX")),
        embedding_provider=embedding_provider,
        embedding_base_url=embedding_base_url,
        embedding_api_key=embedding_api_key,
        embedding_model=embedding_model,
        auto_diagnose=_truthy(pick(AI_AUTO_DIAGNOSE_KEY, "AI_AUTO_DIAGNOSE"), True),
        profiles=profiles,
        active_profile_id=active_profile_id,
        embedding_profiles=embedding_profiles,
        active_embedding_profile_id=active_embedding_id,
    )


def not_configured_reason(cfg: AIConfig) -> str:
    """Why :attr:`AIConfig.configured` is false, in actionable Chinese."""
    if not cfg.enabled:
        return ("AI 功能未启用：请在「设置 → AI」里启用并填写服务地址与 API Key。"
                if not cfg.api_key else
                "AI 功能已关闭：请在「设置 → AI」里打开开关。")
    if not cfg.effective_base_url:
        return "AI 服务地址（Base URL）为空：请在「设置 → AI」里填写。"
    if not cfg.effective_model:
        return "AI 模型名为空：请在「设置 → AI」里填写。"
    if cfg.needs_key and not cfg.api_key:
        return "AI API Key 为空：请在「设置 → AI」里填写。"
    return "AI 未配置。"


async def _load_raw(db: AsyncSession) -> dict[str, str]:
    rows = await db.scalars(select(AppSetting).where(AppSetting.key.in_(ALL_KEYS)))
    return {row.key: row.value for row in rows}


async def get_ai_config(db: AsyncSession) -> AIConfig:
    """Load the AI configuration from the database."""
    return resolve_ai_config(await _load_raw(db))


async def set_ai_config(db: AsyncSession, values: Mapping[str, Any]) -> AIConfig:
    """Persist a partial configuration update and return the resolved result.

    Accepts either ``AIConfig`` field names (``api_key``) or storage keys
    (``ai_api_key``); ``None`` means "not sent" and an empty string clears the
    field so it falls back to the provider preset / environment default.

    ``profiles`` (the saved provider list) and ``active_profile_id`` are the one
    exception to the field-by-field rule: sending ``profiles`` replaces the
    whole list, because a half-merged list would silently drop a vendor's key.

    While a list exists, the vendor fields (``provider`` / ``base_url`` /
    ``model`` / ``api_key``) update the **active profile** instead of the
    single-provider keys.  A cached older frontend therefore keeps working --
    it still edits the provider in use, it just does not know the other entries
    exist.
    """
    existing = await db.scalars(select(AppSetting).where(AppSetting.key.in_(ALL_KEYS)))
    rows = {row.key: row for row in existing}
    stored_profiles = parse_profiles(
        rows[AI_PROFILES_KEY].value if AI_PROFILES_KEY in rows else ""
    )
    active_id = str(
        rows[AI_ACTIVE_PROFILE_KEY].value if AI_ACTIVE_PROFILE_KEY in rows else ""
    ).strip()

    submitted_profiles = values.get("profiles")
    if submitted_profiles is not None:
        legacy_api_key = (
            decrypt_secret(rows[AI_API_KEY_KEY].value)
            if AI_API_KEY_KEY in rows
            else ""
        )
        profiles = _merge_profiles(
            stored_profiles,
            submitted_profiles,
            legacy_api_key=legacy_api_key,
        )
        requested_active = values.get("active_profile_id")
        if requested_active is None:
            requested_active = active_id
        requested_active = str(requested_active or "").strip()
        if profiles and requested_active not in {p.id for p in profiles}:
            requested_active = profiles[0].id
        values = {
            **values,
            "profiles": serialize_profiles(profiles),
            "active_profile_id": requested_active if profiles else "",
        }
        # The list is the source of truth from here on, so the vendor fields in
        # the same payload are already inside the merged list.
        for field in ("provider", "base_url", "model", "api_key"):
            values.pop(field, None)
    elif stored_profiles:
        if values.get("active_profile_id") is not None:
            requested_active = str(values["active_profile_id"]).strip()
            if requested_active not in {p.id for p in stored_profiles}:
                requested_active = active_id
            values = {**values, "active_profile_id": requested_active}
        values = _merge_active_profile_values(values, stored_profiles, active_id)

    values = _apply_embedding_profile_updates(rows, values)

    prepared: dict[str, str] = {}
    for field, value in values.items():
        if value is None:
            continue
        key = FIELD_TO_KEY.get(field)
        if key is None:
            key = field if field in ALL_KEYS else None
        if key is None:
            continue
        if key in (AI_API_KEY_KEY, AI_EMBEDDING_API_KEY_KEY):
            text = str(value)
            # The UI sends the mask back when the admin did not retype the key.
            if text == MASKED_KEY:
                continue
            prepared[key] = encrypt_secret(text) if text else ""
        elif isinstance(value, bool):
            prepared[key] = "true" if value else "false"
        else:
            prepared[key] = str(value)

    for key, value in prepared.items():
        row = rows.get(key)
        if row is None:
            db.add(AppSetting(key=key, value=value))
        else:
            row.value = value
    await db.commit()

    return await get_ai_config(db)


def _merge_profiles(
    stored: list[AIProviderProfile],
    submitted: Any,
    *,
    legacy_api_key: str = "",
    embedding: bool = False,
) -> list[AIProviderProfile]:
    """Apply a submitted provider list over the stored one.

    ``api_key`` follows the same convention as the single-provider field: the
    mask or an absent value keeps the stored key of the same provider id, an
    empty string clears it, anything else is the new key.

    ``legacy_api_key`` is the single-provider key this list replaces.  Saving
    the first list is how an existing install turns its one configuration into
    a provider entry -- without handing that key to the first entry, the key
    would silently disappear the moment the admin pressed save.
    """
    if not isinstance(submitted, list):
        return stored
    by_id = {profile.id: profile for profile in stored}
    merged: list[AIProviderProfile] = []
    seen: set[str] = set()
    for raw in submitted[:MAX_PROFILES]:
        if not isinstance(raw, dict):
            continue
        entry = {key: raw[key] for key in PROFILE_FIELDS if key in raw}
        profile_id = str(entry.get("id") or "").strip() or uuid4().hex
        entry["id"] = profile_id
        if profile_id in seen:
            continue
        seen.add(profile_id)
        previous = by_id.get(profile_id)
        api_key = entry.get("api_key")
        if api_key is None or str(api_key) == MASKED_KEY:
            if previous is not None:
                entry["api_key"] = previous.api_key
            elif not stored and not merged and legacy_api_key:
                entry["api_key"] = legacy_api_key
            else:
                entry["api_key"] = ""
        else:
            entry["api_key"] = str(api_key)
        profile = profile_from_entry(entry, embedding=embedding)
        if profile is not None:
            merged.append(profile)
    return merged


def _merge_active_profile_values(
    values: Mapping[str, Any],
    stored: list[AIProviderProfile],
    active_id: str,
    *,
    embedding: bool = False,
) -> dict[str, Any]:
    """Fold single-provider fields into the active provider entry.

    This is the compatibility path for a client that does not send a provider
    list (an older cached bundle, a script): without it, its edits would land in
    ``ai_provider``/``ai_api_key`` and be ignored, because the list wins.
    """
    prefix = "embedding_" if embedding else ""
    fields = tuple(prefix + field for field in ("provider", "base_url", "model", "api_key"))
    if not any(values.get(field) is not None for field in fields):
        return dict(values)

    profiles = list(stored)
    index = next(
        (i for i, profile in enumerate(profiles) if profile.id == active_id),
        0,
    )
    current = profiles[index]
    updated = {
        "id": current.id,
        "name": current.name,
        "provider": current.provider,
        "base_url": current.base_url,
        "model": current.model,
        "api_key": current.api_key,
    }
    for field in ("provider", "base_url", "model"):
        value = values.get(prefix + field)
        if value is not None:
            updated[field] = str(value).strip()
    api_key = values.get(prefix + "api_key")
    if api_key is not None and str(api_key) != MASKED_KEY:
        updated["api_key"] = str(api_key)

    profile = profile_from_entry(updated, embedding=embedding)
    if profile is None:
        return dict(values)
    profiles[index] = profile

    payload = dict(values)
    for field in fields:
        payload.pop(field, None)
    payload[prefix + "profiles"] = serialize_profiles(profiles)
    payload["active_" + prefix + "profile_id"] = profile.id
    return payload


def _apply_embedding_profile_updates(
    rows: Mapping[str, AppSetting], values: Mapping[str, Any],
) -> dict[str, Any]:
    stored = {key: row.value for key, row in rows.items()}
    profiles = parse_profiles(stored.get(AI_EMBEDDING_PROFILES_KEY), embedding=True)
    active_id = str(stored.get(AI_ACTIVE_EMBEDDING_PROFILE_KEY) or "").strip()
    requested_id = values.get("active_embedding_profile_id")
    submitted = values.get("embedding_profiles")
    if submitted is None:
        if requested_id is not None and any(profile.id == requested_id for profile in profiles):
            active_id = str(requested_id)
        updated = _merge_active_profile_values(values, profiles, active_id, embedding=True) if profiles else dict(values)
        if requested_id is not None:
            updated["active_embedding_profile_id"] = active_id
        return updated

    if not profiles and isinstance(submitted, list):
        legacy = resolve_ai_config(stored).legacy_embedding_profile()
        for entry in submitted[:MAX_PROFILES]:
            if not isinstance(entry, dict) or entry.get("id") != legacy.id:
                continue
            draft = profile_from_entry(entry, embedding=True)
            if draft and draft.provider == legacy.provider and draft.base_url.rstrip("/") == legacy.base_url.rstrip("/"):
                profiles = [legacy]
            break
    merged = _merge_profiles(profiles, submitted, embedding=True)
    if not merged:
        merged = [AIProviderProfile(id=uuid4().hex, provider="")]
    selected = str(requested_id if requested_id is not None else active_id).strip()
    if selected not in {profile.id for profile in merged}:
        selected = merged[0].id
    updated = {**values, "embedding_profiles": serialize_profiles(merged), "active_embedding_profile_id": selected}
    for field in ("embedding_provider", "embedding_base_url", "embedding_model", "embedding_api_key"):
        updated.pop(field, None)
    return updated
