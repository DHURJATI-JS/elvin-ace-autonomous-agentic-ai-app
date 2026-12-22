"""Application settings: ``.env`` file -> ``os.environ`` -> typed ``Settings``.

Precedence (highest first):

1. Real OS environment variables (``os.environ``) - e.g. set by Docker, systemd, CI.
2. Values from the project's ``.env`` file. They are loaded INTO ``os.environ`` by
   python-dotenv at import time, but never override a variable that is already set.
3. The defaults declared on :class:`Settings` below.

Because the ``.env`` file is copied into ``os.environ``, any module can also read raw
values with ``os.environ["KEY"]`` or the small :func:`env` helper; ``settings`` is the
typed, validated view of the same data and is what application code should prefer.

Use :func:`get_settings` to read the active settings. Every variable is documented in
``.env.example``. This module imports nothing from ``app``, so any module can import it
without creating an import cycle.
"""

from __future__ import annotations

import logging
import os
import secrets
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from dotenv import load_dotenv
from pydantic import SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

logger = logging.getLogger(__name__)

#: Project root (the folder that contains ``app/``, ``manage.py`` and ``.env``).
BASE_DIR: Path = Path(__file__).resolve().parents[2]
#: The ``app`` package directory.
APP_DIR: Path = BASE_DIR / "app"
#: The env file that is loaded into ``os.environ`` (override with the ENV_FILE variable).
ENV_FILE: Path = Path(os.environ.get("ENV_FILE") or (BASE_DIR / ".env"))

# Values that env(..., cast=bool) treats as true. Settings fields use pydantic's own bool parsing.
_TRUE = {"1", "true", "yes", "on", "y", "t"}


def load_env_file(path: Path | str = ENV_FILE, *, override: bool = False) -> bool:
    """Load ``KEY=value`` pairs from ``path`` into ``os.environ``.

    Existing environment variables win unless ``override`` is true. Returns True when
    the file existed and was read.
    """
    path = Path(path)
    if not path.is_file():
        return False
    return load_dotenv(path, override=override, encoding="utf-8")


# Load the .env file as early as possible so that os.environ is complete for everyone.
load_env_file()


def env(key: str, default: Any = None, cast: Callable[[str], Any] | type = str) -> Any:
    """Read a raw value from ``os.environ`` (``.env`` already merged in).

    ``cast`` may be ``str``, ``int``, ``float``, ``bool`` (``1/true/yes/on``), ``list``
    (comma separated) or any callable taking the raw string.

    >>> env("PORT", 8000, int)  # doctest: +SKIP
    """
    raw = os.environ.get(key)
    if raw is None:
        return default
    if cast is bool:
        return raw.strip().lower() in _TRUE
    if cast is list:
        return [part.strip() for part in raw.split(",") if part.strip()]
    return cast(raw)


#: A ``list[str]`` field that is written in the environment as a comma separated string
#: (``ALLOWED_HOSTS=localhost,127.0.0.1``) instead of JSON.
CSV = Annotated[list[str], NoDecode]

# Every field typed CSV must also be listed here: _split_csv turns "a,b" into a list only for
# these names, and an unlisted CSV field fails validation as soon as it is set in .env.
_CSV_FIELDS = (
    "ALLOWED_HOSTS",
    "CORS_ORIGINS",
    "CSRF_EXEMPT_PATHS",
    "CSRF_TRUSTED_ORIGINS",
    "CSP_EXTRA_IMG_SRC",
    "CSP_EXTRA_CONNECT_SRC",
    "CSP_EXTRA_FONT_SRC",
    "CSP_EXTRA_STYLE_SRC",
    "CSP_EXTRA_FRAME_SRC",
    "EXTRA_STATIC_DIRS",
    "EXTRA_TEMPLATE_DIRS",
    "URL_PARAM_ALLOWLIST",
    "URL_PARAM_BLOCKLIST",
    "ALLOWED_UPLOAD_EXTENSIONS",
    "AUTOLOAD_PACKAGES",
    "AUTOLOAD_EXCLUDE",
    "NEWS_FEEDS",
    "SCAM_FEEDS",
    "MARKET_WATCHLIST",
)

# Path fields made absolute by _resolve_path (relative values are relative to the project root).
_PATH_FIELDS = ("TEMPLATES_DIR", "STATIC_DIR", "MINIFY_CACHE_DIR", "UPLOAD_DIR", "DATA_DIR", "SKILLS_DIR")


def _project_path(value: Path) -> Path:
    """Expand ``~`` and ``$VARS``; a relative path is relative to the project root, not the CWD."""
    value = Path(os.path.expandvars(os.path.expanduser(str(value))))
    return value if value.is_absolute() else (BASE_DIR / value).resolve()


class Settings(BaseSettings):
    """Typed settings. Every field can be set as an environment variable or in ``.env``.

    Application code reads the active instance with :func:`get_settings` (built from the
    environment, or the one given to ``create_app(settings)``) instead of creating its own.
    """

    # .env is already merged into os.environ above, so pydantic only reads os.environ.
    model_config = SettingsConfigDict(
        env_file=None,
        extra="ignore",  # unrelated variables (PATH, docker-compose keys...) are fine
        case_sensitive=False,  # Windows environment variables are case-insensitive anyway
        env_ignore_empty=True,  # "KEY=" in .env means "use the default"
        validate_default=True,
    )

    # ------------------------------------------------------------------ app
    APP_NAME: str = "Elvin Ace"
    APP_ENV: Literal["development", "production", "test"] = "development"
    DEBUG: bool = False
    SECRET_KEY: SecretStr | None = None
    HOST: str = "127.0.0.1"
    PORT: int = 8000
    WORKERS: int = 1
    RELOAD: bool | None = None  # default: on in development when WORKERS == 1
    # HTTPS on the home network (scripts/make_local_cert.py makes both files). Set both or neither; when set, the
    # session cookie gets the Secure flag (SESSION_HTTPS_ONLY default) and devices use https://<ip>:PORT.
    SSL_CERTFILE: Path | None = None
    SSL_KEYFILE: Path | None = None
    LOG_LEVEL: str = "INFO"
    DOCS_ENABLED: bool | None = None  # default: on outside production
    # Host names the app answers to. Loopback is always allowed too (health checks).
    ALLOWED_HOSTS: CSV = ["localhost", "127.0.0.1"]
    CORS_ORIGINS: CSV = []  # "*" disables credentialed CORS (cookies are never sent cross-site)
    FORWARDED_ALLOW_IPS: str = "127.0.0.1"

    # ------------------------------------------------------------- database
    # Use 127.0.0.1, not localhost: on Windows "localhost" adds ~2 s per new connection
    # (IPv6 ::1 is tried first). URL-encode special characters in the password with
    # urllib.parse.quote(password, safe="").
    DATABASE_URL: str = "postgresql+asyncpg://app:app@127.0.0.1:5432/app"
    DB_ECHO: bool = False
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_AUTO_CREATE: bool = False  # create missing tables at startup (dev convenience)

    # ---------------------------------------------------------------- redis
    REDIS_ENABLED: bool = True
    REDIS_URL: str = "redis://127.0.0.1:6379/0"
    CACHE_DEFAULT_TTL: int = 60
    # Namespace of every Redis key of this app (cache entries and rate-limit counters);
    # default: a slug of APP_NAME, so several apps can share one Redis.
    CACHE_KEY_PREFIX: str | None = None

    # ------------------------------------------------------ sessions & auth
    SESSION_COOKIE: str | None = None  # default: "__Host-session" on HTTPS, else "session"
    SESSION_MAX_AGE: int = 14 * 24 * 60 * 60
    SESSION_SAME_SITE: Literal["lax", "strict", "none"] = "lax"
    SESSION_HTTPS_ONLY: bool | None = None  # default: true in production
    BCRYPT_ROUNDS: int = 12
    PASSWORD_MIN_LENGTH: int = 8

    # ----------------------------------------------------------------- csrf
    CSRF_ENABLED: bool = True
    CSRF_HEADER_NAME: str = "X-CSRF-Token"
    CSRF_FIELD_NAME: str = "csrf_token"
    CSRF_EXEMPT_PATHS: CSV = []
    CSRF_TRUSTED_ORIGINS: CSV = []

    # ------------------------------------------------ security headers / csp
    SECURITY_HEADERS_ENABLED: bool = True
    CSP_ENABLED: bool = True
    CSP_REPORT_ONLY: bool = False
    CSP_REPORT_URI: str | None = None
    CSP_EXTRA_IMG_SRC: CSV = []
    CSP_EXTRA_CONNECT_SRC: CSV = []
    CSP_EXTRA_FONT_SRC: CSV = []
    CSP_EXTRA_STYLE_SRC: CSV = []
    CSP_EXTRA_FRAME_SRC: CSV = []
    HSTS_ENABLED: bool | None = None  # default: true in production
    HSTS_MAX_AGE: int = 63072000
    HSTS_PRELOAD: bool = False

    # --------------------------------------------------------- rate limiting
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_DEFAULT: str = "200/minute"
    RATE_LIMIT_STORAGE_URI: str | None = None  # default: REDIS_URL, or memory://
    RATE_LIMIT_LOGIN: str = "5/minute"  # per client IP
    RATE_LIMIT_LOGIN_ACCOUNT: str = "10/hour"  # per e-mail address, across all IPs

    # ------------------------------------------- templates / static / minify
    TEMPLATES_DIR: Path = APP_DIR / "templates"
    EXTRA_TEMPLATE_DIRS: CSV = []
    STATIC_DIR: Path = APP_DIR / "static"
    STATIC_URL: str = "/static"
    EXTRA_STATIC_DIRS: CSV = []  # Elvin Ace serves media through authenticated routes only
    STATIC_CACHE_MAX_AGE: int = 3600
    MINIFY_ENABLED: bool = True
    MINIFY_PREBUILD: bool = True
    MINIFY_CACHE_DIR: Path = BASE_DIR / ".cache" / "minified"
    MINIFY_KEEP_LICENSE_COMMENTS: bool = True

    # ----------------------------------------------------- url params filter
    URL_PARAM_MAX_LENGTH: int = 512
    URL_PARAM_MAX_COUNT: int = 64
    URL_PARAM_ALLOWLIST: CSV = []
    URL_PARAM_BLOCKLIST: CSV = ["password", "passwd", "secret", "token", "api_key", "csrf_token"]
    URL_PARAM_STRIP_HTML: bool = True

    # ------------------------------------------------------ uploads / clamav
    MAX_REQUEST_SIZE_MB: float = 26
    MAX_UPLOAD_SIZE_MB: float = 25
    # Private: outside every static folder, files are served by an authenticated route.
    UPLOAD_DIR: Path = BASE_DIR / "storage" / "uploads"
    UPLOAD_QUOTA_MB: float = 500  # total upload storage per user (0 = unlimited)
    ALLOWED_UPLOAD_EXTENSIONS: CSV = ["png", "jpg", "jpeg", "gif", "webp", "pdf", "txt", "csv", "zip"]
    CLAMAV_ENABLED: bool = True
    CLAMAV_HOST: str = "127.0.0.1"
    CLAMAV_PORT: int = 3310
    CLAMAV_UNIX_SOCKET: str | None = None
    CLAMAV_TIMEOUT: float = 60.0
    CLAMAV_MAX_STREAM_MB: float = 100  # keep equal to clamd StreamMaxLength (docker-compose.yml)
    CLAMAV_MAX_CONCURRENT_SCANS: int = 8  # per worker process (clamd MaxThreads defaults to 10)
    CLAMAV_FAIL_OPEN: bool = False  # True = accept files when the scanner is unreachable

    # ------------------------------------------------------------ embeddings
    EMBEDDINGS_ENABLED: bool = True
    EMBEDDINGS_BACKEND: Literal["local", "openai", "hash"] = "local"
    EMBEDDING_MODEL: str = "google/embeddinggemma-300m"
    EMBEDDING_REVISION: str | None = None  # optional git revision/commit of the model repo (reproducibility)
    EMBEDDING_DIM: int = 768
    EMBEDDING_DEVICE: str | None = None  # "cpu", "cuda", "mps" or empty for auto
    EMBEDDING_BATCH_SIZE: int = 16
    EMBEDDINGS_PRELOAD: bool = False
    HF_TOKEN: SecretStr | None = None

    # ----------------------------------------- openai-compatible llm gateway
    LLM_ENABLED: bool = True
    LLM_BASE_URL: str = "http://127.0.0.1:11434/v1"
    LLM_API_KEY: SecretStr | None = None
    LLM_MODEL: str = "gemma3"
    LLM_EMBEDDING_MODEL: str = "embeddinggemma"
    LLM_TIMEOUT: float = 120.0
    LLM_MAX_RETRIES: int = 1
    LLM_MAX_TOKENS: int = 1024
    LLM_MAX_TOKENS_PARAM: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    LLM_TEMPERATURE: float = 0.7
    LLM_SYSTEM_PROMPT: str = "You are a concise, helpful assistant."
    # Set by docker-compose for the app container (e.g. host.docker.internal): loopback URLs
    # such as an Ollama on the developer's machine are rewritten to reach the host.
    CONTAINER_HOST_GATEWAY: str | None = None

    # --------------------------------------------------------------- autoload
    AUTOLOAD_ENABLED: bool = True
    AUTOLOAD_PACKAGES: CSV = ["app.models", "app.services", "app.decorators", "app.schemas", "app.utils",
                              "app.skills"]
    ROUTERS_PACKAGE: str = "app.routers"
    AUTOLOAD_EXCLUDE: CSV = []

    # =================================================================== ELVIN ACE
    # ------------------------------------------------------------ single admin (login lives in .env)
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: SecretStr | None = None
    # AES-256-GCM key for encrypted columns (base64 of 32 random bytes). Generated by scripts/init_env.py.
    DATA_ENCRYPTION_KEY: SecretStr | None = None
    DATA_DIR: Path = BASE_DIR / "data"
    SKILLS_DIR: Path = BASE_DIR / "skills"
    # Accept the legal notice on first login (stored per user).
    LEGAL_VERSION: str = "1"

    # ------------------------------------------------------------ LLMs: gateway Gemma (primary)
    GATEWAY_BASE_URL: str = "http://127.0.0.1:8000/v1"
    GATEWAY_API_KEY: SecretStr | None = None
    GATEWAY_MODEL: str = "gemma"
    GATEWAY_CONTROL_URL: str = "http://127.0.0.1:8000"
    GATEWAY_CONTROL_KEY: SecretStr | None = None
    GATEWAY_CONTEXT_TOKENS: int = 8192
    GATEWAY_SLOTS: int = 2
    GATEWAY_VISION: bool = True
    # ------------------------------------------------------------ Docker Model Runner (fallback Gemma + Qwen coder)
    DMR_BASE_URL: str = "http://127.0.0.1:12434/engines/v1"
    DMR_GEMMA_MODEL: str = "docker.io/ai/gemma3:12b-q4_K_M"
    DMR_QWEN_MODEL: str = "docker.io/ai/qwen3-coder:30B-A3B-UD-Q4_K_XL"
    DMR_CONTEXT_TOKENS: int = 8192
    DMR_IDLE_UNLOAD_S: int = 900
    # ------------------------------------------------------------ optional cloud fallback (empty = off)
    ANTHROPIC_API_KEY: SecretStr | None = None
    ANTHROPIC_MODEL: str = "claude-opus-5-5"
    # Optional OpenAI-compatible cloud reviewer for the coding agent's Bug Hunt (empty key = not offered). Code
    # is only sent to it when the user picks it for a run.
    OPENAI_API_KEY: SecretStr | None = None
    OPENAI_BASE_URL: str = "https://api.openai.com/v1"
    OPENAI_MODEL: str = "gpt-5-mini"

    # ------------------------------------------------------------ managed local runtimes
    # Embeddings: llama-server (CPU only, always on) serving EmbeddingGemma.
    EMBED_BASE_URL: str = "http://127.0.0.1:18091/v1"
    EMBED_MANAGED: bool = True
    EMBED_SERVER_EXE: str = "C:/llama/llama-server.exe"
    # The GGUF the managed server loads; empty = no managed embeddings (search falls back to keywords). Machine-
    # specific: set it in .env (.env.example shows an example path).
    EMBED_MODEL_PATH: str = ""
    EMBED_GPU: bool = False  # True: run on the GPU in shared mode, moved to the CPU while the GPU is handed over
    EMBED_GPU_LAYERS: int = 99  # layers offloaded in shared mode (Qwen3-Embedding-8B next to Gemma: 18)
    EMBED_CTX: int = 4096
    EMBED_EXTRA_ARGS: str = ""
    # Optional cross-encoder reranker (llama-server --reranking), improves search precision.
    RERANK_MODEL_PATH: str = ""
    RERANK_PORT: int = 18092
    RERANK_GPU: bool = True  # small enough to share the GPU with Gemma; moved to the CPU (and skipped) otherwise
    # EMBED_GPU / RERANK_GPU only allow the GPU. A helper goes there when the measured free VRAM (Windows GPU
    # counters) leaves GPU_HEADROOM_MB spare, the reranker first. A full card pushes the gateway's Gemma into
    # system RAM, and replies get ~10x slower.
    GPU_VRAM_MB: int = 0  # dedicated VRAM; 0 = ask llama-server (--list-devices)
    GPU_HEADROOM_MB: int = 1024
    GPU_GATEWAY_RESERVE_MB: int = 10240  # kept free for the gateway's own model while it is not loaded
    # FLUX (optional): stable-diffusion.cpp sd-server, GPU exclusive, stopped when idle.
    FLUX_ENABLED: bool = True
    FLUX_SERVER_EXE: str = ""
    FLUX_DLL_DIRS: str = ""
    FLUX_MODEL: str = ""
    FLUX_LLM: str = ""
    FLUX_VAE: str = ""
    FLUX_PORT: int = 18611
    FLUX_STEPS: int = 6
    FLUX_IDLE_S: int = 90
    FLUX_EXTRA_ARGS: str = ""
    # ACE-Step 1.5 (optional): REST API server, GPU exclusive.
    ACESTEP_ENABLED: bool = True
    ACESTEP_URL: str = "http://127.0.0.1:18601"
    ACESTEP_API_KEY: SecretStr | None = None
    ACESTEP_LAUNCH: str = ""  # JSON argv list; empty = external server (not managed)
    ACESTEP_CWD: str = ""
    ACESTEP_IDLE_S: int = 120
    # Voice clone (Chatterbox turbo) + Whisper turbo STT (optional): scripts/voice_server.py in its own venv.
    VOICE_ENABLED: bool = True
    VOICE_PYTHON: str = ""
    VOICE_HOME: str = ""
    VOICE_MODEL: str = "turbo"
    VOICE_PORT: int = 14124
    VOICE_IDLE_S: int = 300  # unload Whisper + voice clone after 5 idle minutes: ~3 GB of VRAM back for Gemma
    VOICE_EXCLUSIVE_GPU: bool = False
    # Qwen Coder on the GPU (optional) for heavy coding tasks: llama-server, GPU exclusive.
    QWEN_GPU_ENABLED: bool = True
    QWEN_GPU_EXE: str = "C:/llama/llama-server.exe"
    QWEN_GPU_MODEL_PATH: str = ""
    QWEN_GPU_PORT: int = 18083
    QWEN_GPU_CTX: int = 16384
    QWEN_GPU_IDLE_S: int = 180
    # How long an exclusive GPU model stays warm after its last job before the gateway gets the GPU back.
    GPU_HOLD_S: int = 45
    # Default (non-cloned) TTS, e.g. Kokoro-FastAPI. Empty = browser speech synthesis.
    KOKORO_BASE_URL: str = ""
    KOKORO_DEFAULT_VOICE: str = "af_heart"
    KOKORO_PORT: int = 18880  # docker-compose publishes Kokoro here (127.0.0.1 only)

    # ------------------------------------------------------------ queue (Redis Streams, failsafe)
    QUEUE_WORKERS: int = 4
    QUEUE_SEND_LIMIT: int = 4
    QUEUE_BACKGROUND_MAX: int = 2
    QUEUE_JOB_TIMEOUT_S: int = 900
    QUEUE_RUN_WORKERS: bool = True  # run the workers inside the web process

    # ------------------------------------------------------------ browser + OCR
    BROWSER_ENABLED: bool = True
    BROWSER_HEADLESS: bool = True
    BROWSER_ALLOW_PRIVATE: bool = False
    BROWSER_MAX_TABS: int = 6
    TESSERACT_CMD: str = "C:/Program Files/Tesseract-OCR/tesseract.exe"

    # ------------------------------------------------------------ mail (empty = disabled)
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: SecretStr | None = None
    SMTP_STARTTLS: bool = True
    MAIL_FROM: str = ""
    IMAP_HOST: str = ""
    IMAP_PORT: int = 993
    IMAP_USER: str = ""
    IMAP_PASSWORD: SecretStr | None = None
    MAIL_POLL_S: int = 300

    # ------------------------------------------------------------ integrations
    GITHUB_TOKEN: SecretStr | None = None
    DAILY_UPDATE_HOUR: int = 7
    NEWS_FEEDS: CSV = []
    SCAM_FEEDS: CSV = []
    MARKET_WATCHLIST: CSV = ["^spx", "aapl.us", "msft.us", "nvda.us", "btc-usd"]

    # ------------------------------------------------------------ devices
    MAX_DEVICES: int = 10
    DEVICES_LAN_ONLY: bool = True

    # ------------------------------------------------------------- validators
    @field_validator(*_CSV_FIELDS, mode="before")
    @classmethod
    def _split_csv(cls, value: Any) -> Any:
        """``"a, b,,c"`` -> ``["a", "b", "c"]`` for the fields in ``_CSV_FIELDS``."""
        if value is None:
            return []
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):  # also accept JSON lists
                import json

                return json.loads(text)
            return [part.strip() for part in text.split(",") if part.strip()]
        return value

    @field_validator(*_PATH_FIELDS, mode="after")
    @classmethod
    def _resolve_path(cls, value: Path) -> Path:
        """Expand ``~`` and ``$VARS``; a relative path is relative to the project root, not the CWD."""
        return _project_path(value)

    @field_validator("SSL_CERTFILE", "SSL_KEYFILE", mode="before")
    @classmethod
    def _optional_project_path(cls, value: Any) -> Path | None:
        """Empty = not set (``SSL_CERTFILE=`` in .env); otherwise resolved like the other path settings."""
        if value is None or not str(value).strip():
            return None
        return _project_path(Path(str(value).strip()))

    @field_validator("EXTRA_TEMPLATE_DIRS", mode="after")
    @classmethod
    def _resolve_template_dirs(cls, value: list[str]) -> list[str]:
        # Relative to the project root (like every other path setting), not the CWD.
        out = []
        for entry in value:
            path = Path(os.path.expandvars(os.path.expanduser(entry)))
            out.append(str(path if path.is_absolute() else (BASE_DIR / path).resolve()))
        return out

    @field_validator("STATIC_URL", mode="after")
    @classmethod
    def _normalize_static_url(cls, value: str) -> str:
        """``"static/"`` -> ``"/static"``; an empty value or ``"/"`` falls back to ``/static``."""
        value = "/" + value.strip().strip("/")
        return value if value != "/" else "/static"

    @field_validator("BCRYPT_ROUNDS", mode="after")
    @classmethod
    def _check_rounds(cls, value: int) -> int:
        """bcrypt accepts a cost of 4-31; every +1 doubles the time one hash takes."""
        if not 4 <= value <= 31:
            raise ValueError("BCRYPT_ROUNDS must be between 4 and 31")
        return value

    @field_validator("LOG_LEVEL", mode="after")
    @classmethod
    def _upper_log_level(cls, value: str) -> str:
        """``info`` -> ``INFO``: the logging module rejects lower-case level names."""
        return value.upper()

    @field_validator("HF_TOKEN", "LLM_API_KEY", "SECRET_KEY", "CSP_REPORT_URI", "CLAMAV_UNIX_SOCKET",
                     "EMBEDDING_DEVICE", "EMBEDDING_REVISION", "SESSION_COOKIE", "RATE_LIMIT_STORAGE_URI",
                     "CACHE_KEY_PREFIX", "CONTAINER_HOST_GATEWAY", "ADMIN_PASSWORD", "DATA_ENCRYPTION_KEY",
                     "GATEWAY_API_KEY", "GATEWAY_CONTROL_KEY", "ANTHROPIC_API_KEY", "ACESTEP_API_KEY",
                     "SMTP_PASSWORD", "IMAP_PASSWORD", "GITHUB_TOKEN", "OPENAI_API_KEY", mode="before")
    @classmethod
    def _empty_to_none(cls, value: Any) -> Any:
        # "KEY=" in .env means "not set", not "empty string".
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _production_checks(self) -> Settings:
        """Refuse to start in production with an unsafe setup (weak SECRET_KEY, no Host allow-list);
        warn about setups that misbehave in development."""
        if self.is_production:
            key = self.SECRET_KEY.get_secret_value() if self.SECRET_KEY else ""
            if len(key) < 32:
                raise ValueError("SECRET_KEY must be set to a random string of 32+ characters in production "
                                 "(run: python manage.py gen-secret)")
            if self.DEBUG:
                logger.warning("DEBUG=true in production: tracebacks and API docs may be exposed")
            if "*" in self.ALLOWED_HOSTS:
                raise ValueError("ALLOWED_HOSTS=* is not allowed in production: list your domain name(s)")
            if not self.ALLOWED_HOSTS:  # an empty list would switch the Host check off entirely
                raise ValueError("ALLOWED_HOSTS is empty: list your domain name(s) for production")
        if bool(self.SSL_CERTFILE) != bool(self.SSL_KEYFILE):
            raise ValueError("Set both SSL_CERTFILE and SSL_KEYFILE (scripts/make_local_cert.py), or neither")
        if not self.is_production and not self.SECRET_KEY and self.WORKERS > 1:
            # Without SECRET_KEY every process invents its own key (see secret_key below), so a
            # session cookie signed by one worker is rejected by the next: random logouts/403s.
            logger.warning("SECRET_KEY is not set but WORKERS=%d: sessions and CSRF tokens will break "
                           "between workers - set SECRET_KEY (python manage.py gen-secret)", self.WORKERS)
        return self

    # ------------------------------------------------------- derived values
    # Several fields default to None, meaning "decide automatically" (DOCS_ENABLED,
    # SESSION_HTTPS_ONLY, SESSION_COOKIE, HSTS_ENABLED, RATE_LIMIT_STORAGE_URI, SECRET_KEY...).
    # The properties below resolve them: read settings.docs_enabled, not settings.DOCS_ENABLED.
    @property
    def is_production(self) -> bool:
        return self.APP_ENV == "production"

    @property
    def is_test(self) -> bool:
        return self.APP_ENV == "test"

    @property
    def docs_enabled(self) -> bool:
        return self.DOCS_ENABLED if self.DOCS_ENABLED is not None else not self.is_production

    @property
    def session_https_only(self) -> bool:
        if self.SESSION_HTTPS_ONLY is not None:
            return self.SESSION_HTTPS_ONLY
        return self.is_production or self.tls_enabled

    @property
    def tls_enabled(self) -> bool:
        """The app itself serves HTTPS (SSL_CERTFILE + SSL_KEYFILE)."""
        return bool(self.SSL_CERTFILE and self.SSL_KEYFILE)

    @property
    def session_cookie_name(self) -> str:
        if self.SESSION_COOKIE:
            return self.SESSION_COOKIE
        # The __Host- prefix pins the cookie to this exact host over HTTPS (no Domain, Path=/).
        return "__Host-session" if self.session_https_only else "session"

    @property
    def hsts_enabled(self) -> bool:
        return self.HSTS_ENABLED if self.HSTS_ENABLED is not None else self.is_production

    @property
    def rate_limit_storage_uri(self) -> str:
        if self.RATE_LIMIT_STORAGE_URI:
            return self.RATE_LIMIT_STORAGE_URI
        return self.REDIS_URL if self.REDIS_ENABLED else "memory://"

    @property
    def max_request_bytes(self) -> int:
        return int(self.MAX_REQUEST_SIZE_MB * 1024 * 1024)

    @property
    def max_upload_bytes(self) -> int:
        return int(self.MAX_UPLOAD_SIZE_MB * 1024 * 1024)

    @property
    def secret_key(self) -> str:
        """The secret key, or an ephemeral one in development (sessions reset on restart).

        Signs the session cookie (``SessionMiddleware`` in ``app/main.py``).
        """
        if self.SECRET_KEY and self.SECRET_KEY.get_secret_value():
            return self.SECRET_KEY.get_secret_value()
        return _ephemeral_secret()

    @property
    def is_sqlite(self) -> bool:
        return self.DATABASE_URL.startswith("sqlite")

    @property
    def llm_base_url(self) -> str:
        """LLM_BASE_URL, with 127.0.0.1/localhost mapped to the Docker host when in a container."""
        return _via_host_gateway(self.LLM_BASE_URL, self.CONTAINER_HOST_GATEWAY)

    @property
    def upload_quota_bytes(self) -> int:
        return int(self.UPLOAD_QUOTA_MB * 1024 * 1024)

    @property
    def cache_prefix(self) -> str:
        """Namespace for Redis keys of this app (two apps may share one Redis)."""
        import re

        raw = self.CACHE_KEY_PREFIX or self.APP_NAME
        return re.sub(r"[^a-z0-9]+", "-", raw.lower()).strip("-") or "app"


def _via_host_gateway(url: str, gateway: str | None) -> str:
    """Inside a container "127.0.0.1" is the container itself; point loopback URLs at the
    Docker host instead. Hosted gateways (OpenAI, OpenRouter...) are left untouched."""
    if not gateway:
        return url
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    if parts.hostname not in ("127.0.0.1", "localhost", "::1"):
        return url
    netloc = gateway + (f":{parts.port}" if parts.port else "")
    if parts.username:
        netloc = f"{parts.username}{':' + parts.password if parts.password else ''}@{netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


@lru_cache(maxsize=1)
def _ephemeral_secret() -> str:
    """A random key made once per process and cached, so every request in this process uses
    the same key (and the warning is logged only once).

    Every worker process makes its own key, so a cookie signed by one worker is rejected by
    another: set SECRET_KEY whenever WORKERS > 1.
    """
    logger.warning("SECRET_KEY is not set: using a temporary key (sessions are lost on restart). "
                   "Run `python manage.py gen-secret` and put the value in .env")
    return secrets.token_urlsafe(48)


# Set by set_settings() (create_app(settings) calls it); None = use the environment.
_override: Settings | None = None


@lru_cache(maxsize=1)
def _env_settings() -> Settings:
    """Settings built from ``os.environ`` on first use, then cached for the process."""
    return Settings()


def get_settings() -> Settings:
    """The active settings: the object given to ``create_app(settings)``, else built from
    the environment once and cached (``get_settings.cache_clear()`` rebuilds it)."""
    return _override if _override is not None else _env_settings()


def set_settings(value: Settings | None) -> None:
    """Make ``value`` the settings every module sees (``None`` = back to the environment).

    Note: a few objects are built from settings at import time (the rate limiter, the
    embedding column dimension); configure those through the environment.
    """
    global _override
    _override = value


# Keeps the familiar lru_cache API: get_settings.cache_clear() makes the next call re-read
# os.environ (useful after changing environment variables, e.g. in tests).
get_settings.cache_clear = _env_settings.cache_clear  # type: ignore[attr-defined]


# Snapshot taken at import time. It does NOT follow set_settings() / create_app(settings):
# code that must see the active settings calls get_settings() instead.
settings: Settings = get_settings()
