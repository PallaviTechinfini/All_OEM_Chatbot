"""
Configuration module for Lenovo Chat Support application.
Centralizes all configuration settings for easy management and scalability.
"""

import os
from contextvars import ContextVar, copy_context
from urllib.parse import urlparse
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

_active_shopify_store_var: ContextVar[str] = ContextVar(
    "active_shopify_store", default=""
)


class Config:
    """Application configuration class."""

    # API Configuration
    GENAI_API_KEY = os.getenv("GENAI_API_KEY")
    # Keep default on low-latency model; can override via env.
    GENAI_MODEL = os.getenv("GENAI_MODEL", "models/gemma-3-27b-it")
    GENAI_FAST_MODEL = os.getenv("GENAI_FAST_MODEL", GENAI_MODEL)

    # OPENAI CREDENTIALS
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
    OPENAI_MODEL = os.getenv("OPENAI_MODEL")
    LABEL_SCAN_OPENAI_KEY = os.getenv("LABEL_SCAN_OPENAI_KEY")

    # Flask Configuration
    FLASK_HOST = os.getenv("FLASK_HOST", "0.0.0.0")
    FLASK_PORT = int(os.getenv("FLASK_PORT", 5000))
    FLASK_DEBUG = os.getenv("FLASK_DEBUG", "True").lower() == "true"

    # CORS Configuration
    CORS_ORIGINS = os.getenv("CORS_ORIGINS", "*")

    # Application Settings
    MAX_QUERY_LENGTH = 1000
    MAX_RESPONSE_LENGTH = 5000

    # Multi-store Shopify configurations (populated from .env)
    SHOPIFY_STORES = {
        "spark": {
            "key": "spark",
            "store": (os.getenv("SPARK_SHOPIFY_STORE") or "").strip(),
            "access_token": (os.getenv("SPARK_ACCESS_TOKEN") or "").strip(),
            "client_id": (os.getenv("SPARK_CLIENT_ID") or "").strip(),
            "client_secret": (os.getenv("SPARK_CLIENT_SECRET") or "").strip(),
            "storefront_token": (os.getenv("SPARK_STOREFRONT_ACCESS_TOKEN") or "").strip(),
            "api_version": (os.getenv("SPARK_API_VERSION") or "2025-01").strip(),
            "public_url": (
                os.getenv("SPARK_PUBLIC_URL")
                or (
                    f"https://{(os.getenv('SPARK_SHOPIFY_STORE') or '').strip()}"
                    if (os.getenv("SPARK_SHOPIFY_STORE") or "").strip()
                    else "https://spark236.myshopify.com"
                )
            )
            .strip()
            .rstrip("/"),
            "support_email": (os.getenv("SPARK_SUPPORT_EMAIL") or "").strip(),
            "support_phone": (os.getenv("SPARK_SUPPORT_PHONE") or "").strip(),
            "support_url": (os.getenv("SPARK_SUPPORT_URL") or "").strip(),
            "aliases": ("spark", "spark236", "spark236.myshopify.com"),
        },
        "minal": {
            "key": "minal",
            "store": (os.getenv("MINAL_SHOPIFY_STORE") or "").strip(),
            "access_token": (os.getenv("MINAL_ACCESS_TOKEN") or "").strip(),
            "client_id": (os.getenv("MINAL_CLIENT_ID") or "").strip(),
            "client_secret": (os.getenv("MINAL_CLIENT_SECRET") or "").strip(),
            "storefront_token": (os.getenv("MINAL_STOREFRONT_ACCESS_TOKEN") or "").strip(),
            "api_version": (os.getenv("MINAL_API_VERSION") or "2025-01").strip(),
            "public_url": (
                os.getenv("MINAL_PUBLIC_URL")
                or (
                    f"https://{(os.getenv('MINAL_SHOPIFY_STORE') or '').strip()}"
                    if (os.getenv("MINAL_SHOPIFY_STORE") or "").strip()
                    else "https://minaltest-store.myshopify.com"
                )
            )
            .strip()
            .rstrip("/"),
            "support_email": (os.getenv("MINAL_SUPPORT_EMAIL") or "").strip(),
            "support_phone": (os.getenv("MINAL_SUPPORT_PHONE") or "").strip(),
            "support_url": (os.getenv("MINAL_SUPPORT_URL") or "").strip(),
            "aliases": (
                "minal",
                "minaltest",
                "minal test store",
                "minaltest-store",
                "minaltest-store.myshopify.com",
            ),
        },
    }

    @classmethod
    def resolve_shop_key(cls, shop_hint: str | None) -> str:
        """Normalize a shop key, store domain, or URL into a configured store key, or ''."""
        raw = str(shop_hint or "").strip().lower()
        if not raw:
            return ""
        if "://" in raw:
            host = (urlparse(raw).hostname or "").lower()
        else:
            host = raw.split("/", 1)[0].split(":", 1)[0].strip()
        host_no_www = host[4:] if host.startswith("www.") else host

        candidates = {raw, host, host_no_www}
        if "." in host_no_www:
            candidates.add(host_no_www.split(".", 1)[0])

        for key, cfg in cls.SHOPIFY_STORES.items():
            store_dom = (cfg.get("store") or "").lower()
            pub_host = (urlparse(cfg.get("public_url") or "").hostname or "").lower()
            tokens = set(cfg.get("aliases") or ())
            if store_dom:
                tokens.add(store_dom)
                tokens.add(store_dom.split(".", 1)[0])
            if pub_host:
                tokens.add(pub_host)
                tokens.add(pub_host.removeprefix("www."))
            if candidates & tokens:
                return key
        return ""

    @classmethod
    def set_active_shop(cls, shop_hint: str | None) -> str:
        """Bind the active Shopify store key for the current request/context (or '')."""
        key = cls.resolve_shop_key(shop_hint)
        _active_shopify_store_var.set(key)
        return key

    @classmethod
    def get_active_shop_key(cls) -> str:
        """Return the active Shopify store key (or '' if no shop is selected)."""
        return _active_shopify_store_var.get() or ""

    @classmethod
    def _has_admin_creds(cls, cfg: dict | None) -> bool:
        if not cfg or not cfg.get("store"):
            return False
        if cfg.get("access_token"):
            return True
        return bool(cfg.get("client_id") and cfg.get("client_secret"))

    @classmethod
    def has_active_shop(cls, shop_hint: str | None = None) -> bool:
        """Return True only when an active/hinted shop exists and has credentials."""
        key = cls.resolve_shop_key(shop_hint) if shop_hint else cls.get_active_shop_key()
        cfg = cls.SHOPIFY_STORES.get(key) if key else None
        return cls._has_admin_creds(cfg)

    @classmethod
    def get_shopify_config(cls, shop_hint: str | None = None) -> dict:
        """Return the active (or hinted) store's Shopify credentials; raises if missing."""
        key = cls.resolve_shop_key(shop_hint) if shop_hint else cls.get_active_shop_key()
        cfg = cls.SHOPIFY_STORES.get(key) if key else None
        if not cls._has_admin_creds(cfg):
            raise ValueError(
                "Shopify shop is not selected or configured. Provide a valid shop (e.g. 'spark' or 'minal')."
            )
        return cfg

    @classmethod
    def get_support_contact(cls, shop_hint: str | None = None) -> dict:
        """Return per-store support details without hardcoding third-party/GRP contacts."""
        key = cls.resolve_shop_key(shop_hint) if shop_hint else cls.get_active_shop_key()
        cfg = cls.SHOPIFY_STORES.get(key) if key else None
        if not cfg:
            return {"phone": "", "email": "", "url": "", "text": "our store support page"}
        pub = (cfg.get("public_url") or "").rstrip("/")
        url = (cfg.get("support_url") or (f"{pub}/pages/contact" if pub else "")).strip()
        phone = (cfg.get("support_phone") or "").strip()
        email = (cfg.get("support_email") or "").strip()
        parts = []
        if phone:
            parts.append(f"phone {phone}")
        if email:
            parts.append(f"email {email}")
        if url:
            parts.append(f"contact page {url}")
        return {
            "phone": phone,
            "email": email,
            "url": url,
            "text": ", ".join(parts) if parts else "our store support team",
        }

    @classmethod
    def get_public_shop_urls(cls) -> dict[str, str]:
        """Return {shop_key: public_url} for all configured stores."""
        return {k: v["public_url"] for k, v in cls.SHOPIFY_STORES.items() if v.get("public_url")}

    @classmethod
    def get_all_shopify_origins(cls) -> list[str]:
        """Return unique https:// origins for every configured Shopify store."""
        origins: list[str] = []
        for cfg in cls.SHOPIFY_STORES.values():
            for raw in (
                f"https://{cfg['store']}" if cfg.get("store") else "",
                cfg.get("public_url") or "",
            ):
                if raw and raw not in origins:
                    origins.append(raw)
        return origins

    @staticmethod
    def wrap_context(fn):
        """Wrap a callable so each worker thread runs with its own context copy."""
        ctx = copy_context()
        return lambda *args, **kwargs: ctx.copy().run(fn, *args, **kwargs)

    # Database credentials
    HOST = os.getenv("HOST")
    DATABASE_USER = os.getenv("DATABASE_USER")
    DATABASE_PASSWORD = os.getenv("DATABASE_PASSWORD")
    DATABASE = os.getenv("DATABASE")
    ENCOMPASS_URL = os.getenv("ENCOMPASS_URL")
    USERNAME = os.getenv("USERNAME")
    PASSWORD = os.getenv("PASSwORD")

    BASE_URL = os.getenv("BASE_URL")

    @classmethod
    def validate(cls):
        """Validate required configuration."""
        if not cls.GENAI_API_KEY:
            raise ValueError("GENAI_API_KEY not found in environment variables.")
        return True
