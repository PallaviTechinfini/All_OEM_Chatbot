"""
Configuration module for Lenovo Chat Support application.
Centralizes all configuration settings for easy management and scalability.
"""

import json
import os
from contextvars import ContextVar, copy_context
from urllib.parse import urlparse
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

_active_shopify_store_var: ContextVar[str] = ContextVar(
    "active_shopify_store", default=""
)

_FALLBACK_PRIMARY_COLOR = "#1360C5"
_FALLBACK_ACCENT_COLOR = "#CA1C00"


def _normalize_hex(value: str | None, fallback: str) -> str:
    """Normalize a 3- or 6-digit hex color string to #RRGGBB, returning fallback if invalid."""
    raw = str(value or "").strip()
    if not raw.startswith("#"):
        raw = f"#{raw}" if raw else ""
    if len(raw) == 4:
        try:
            int(raw[1:], 16)
            raw = "#" + "".join(ch * 2 for ch in raw[1:])
        except ValueError:
            return fallback.upper()
    if len(raw) == 7:
        try:
            int(raw[1:], 16)
            return raw.upper()
        except ValueError:
            pass
    return fallback.upper()


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _mix_hex(hex_a: str, hex_b: str, weight_b: float) -> str:
    """Blend two #RRGGBB colors where weight_b in [0, 1] pulls toward hex_b."""
    ra, ga, ba = _hex_to_rgb(hex_a)
    rb, gb, bb = _hex_to_rgb(hex_b)
    w = max(0.0, min(1.0, float(weight_b)))
    r = round(ra * (1.0 - w) + rb * w)
    g = round(ga * (1.0 - w) + gb * w)
    b = round(ba * (1.0 - w) + bb * w)
    return f"#{r:02X}{g:02X}{b:02X}"


def _relative_luminance(hex_color: str) -> float:
    r, g, b = (c / 255.0 for c in _hex_to_rgb(hex_color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _build_theme_tokens(primary: str, accent: str) -> dict[str, str | bool]:
    """Build complete UI theme tokens while preserving exact Spark defaults."""
    p = _normalize_hex(primary, _FALLBACK_PRIMARY_COLOR)
    a = _normalize_hex(accent, _FALLBACK_ACCENT_COLOR)
    if p == _FALLBACK_PRIMARY_COLOR and a == _FALLBACK_ACCENT_COLOR:
        return {
            "is_default": True,
            "primary": "#1360C5",
            "primary_dark": "#0F4FA3",
            "primary_deep": "#0046BE",
            "primary_tab": "#1559C4",
            "primary_sub": "#D9E4FA",
            "primary_wash": "#EEF3FC",
            "primary_hover": "#F1F6FE",
            "primary_chip": "#F4F7FD",
            "primary_line": "#C9D7F2",
            "primary_cta_hover": "#DCE8FB",
            "primary_ring": "rgba(19, 96, 197, .15)",
            "primary_shadow": "rgba(19, 96, 197, .30)",
            "primary_ink": "#FFFFFF",
            "accent": "#CA1C00",
            "accent_dark": "#B01800",
            "accent_text": "#CA1C00",
            "accent_wash": "#FDF3F1",
            "accent_line": "#F0D3CD",
            "accent_hover_bg": "#FBE6E2",
            "accent_hover_line": "#E8BDB4",
            "accent_active_bg": "#FBE0DB",
            "accent_shadow_soft": "rgba(210, 43, 0, .12)",
            "accent_shadow": "rgba(210, 43, 0, .25)",
            "accent_ink": "#FFFFFF",
            "launcher_bg": "#0F766E",
        }

    pr, pg, pb = _hex_to_rgb(p)
    ar, ag, ab = _hex_to_rgb(a)
    p_lum = _relative_luminance(p)
    a_lum = _relative_luminance(a)
    primary_ink = "#111827" if p_lum > 0.70 else "#FFFFFF"
    accent_ink = "#111827" if a_lum > 0.65 else "#FFFFFF"
    # Keep text, borders, and tints legible even when accent is white/very bright (e.g. #FFFFFF).
    if a_lum > 0.85:
        accent_dark = "#1F2937"
        accent_text = "#1F2937"
        accent_wash = "#F3F4F6"
        accent_line = "#D1D5DB"
        accent_hover_bg = "#E5E7EB"
        accent_hover_line = "#9CA3AF"
        accent_active_bg = "#D1D5DB"
        accent_shadow_soft = "rgba(17, 24, 39, .10)"
        accent_shadow = "rgba(17, 24, 39, .22)"
    else:
        accent_dark = _mix_hex(a, "#000000", 0.14)
        accent_text = _mix_hex(a, "#000000", 0.25) if a_lum > 0.35 else a
        accent_wash = _mix_hex(a, "#FFFFFF", 0.92)
        accent_line = _mix_hex(a, "#FFFFFF", 0.72)
        accent_hover_bg = _mix_hex(a, "#FFFFFF", 0.86)
        accent_hover_line = _mix_hex(a, "#FFFFFF", 0.60)
        accent_active_bg = _mix_hex(a, "#FFFFFF", 0.80)
        accent_shadow_soft = f"rgba({ar}, {ag}, {ab}, .14)"
        accent_shadow = f"rgba({ar}, {ag}, {ab}, .28)"
    return {
        "is_default": False,
        "primary": p,
        "primary_dark": _mix_hex(p, "#000000", 0.18),
        "primary_deep": _mix_hex(p, "#000000", 0.24),
        "primary_tab": _mix_hex(p, "#000000", 0.08),
        "primary_sub": _mix_hex(p, "#FFFFFF", 0.80),
        "primary_wash": _mix_hex(p, "#FFFFFF", 0.90),
        "primary_hover": _mix_hex(p, "#FFFFFF", 0.93),
        "primary_chip": _mix_hex(p, "#FFFFFF", 0.94),
        "primary_line": _mix_hex(p, "#FFFFFF", 0.72),
        "primary_cta_hover": _mix_hex(p, "#FFFFFF", 0.82),
        "primary_ring": f"rgba({pr}, {pg}, {pb}, .15)",
        "primary_shadow": f"rgba({pr}, {pg}, {pb}, .30)",
        "primary_ink": primary_ink,
        "accent": a,
        "accent_dark": accent_dark,
        "accent_text": accent_text,
        "accent_wash": accent_wash,
        "accent_line": accent_line,
        "accent_hover_bg": accent_hover_bg,
        "accent_hover_line": accent_hover_line,
        "accent_active_bg": accent_active_bg,
        "accent_shadow_soft": accent_shadow_soft,
        "accent_shadow": accent_shadow,
        "accent_ink": accent_ink,
        "launcher_bg": p,
    }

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
    MODEL_PLATES_DIR = (os.getenv("MODEL_PLATES_DIR") or "model_plates").strip()

    # Store UI Theme Colors (from .env; defaults preserve the Spark/GRP theme)
    DEFAULT_PRIMARY_COLOR = _normalize_hex(
        os.getenv("DEFAULT_PRIMARY_COLOR"), _FALLBACK_PRIMARY_COLOR
    )
    DEFAULT_ACCENT_COLOR = _normalize_hex(
        os.getenv("DEFAULT_ACCENT_COLOR"), _FALLBACK_ACCENT_COLOR
    )
    MINAL_PRIMARY_COLOR = _normalize_hex(
        os.getenv("MINAL_PRIMARY_COLOR"), "#00A8C6"
    )
    MINAL_ACCENT_COLOR = _normalize_hex(
        os.getenv("MINAL_ACCENT_COLOR"), "#FEAF00"
    )

    # Multi-store Shopify configurations (populated from .env)
    SHOPIFY_STORES = {
        "spark": {
            "key": "spark",
            "display_name": (os.getenv("SPARK_DISPLAY_NAME") or "Spark").strip(),
            "short_name": (os.getenv("SPARK_SHORT_NAME") or os.getenv("SPARK_DISPLAY_NAME") or "Spark").strip(),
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
            "order_url": (os.getenv("SPARK_ORDER_URL") or "").strip(),
            "brand_label": (os.getenv("SPARK_DEFAULT_BRAND") or "").strip(),
            "default_brand": (os.getenv("SPARK_DEFAULT_BRAND") or "").strip().lower(),
            "model_plate_file": (os.getenv("SPARK_MODEL_PLATE_FILE") or "").strip(),
            "theme": {
                "primary": DEFAULT_PRIMARY_COLOR,
                "accent": DEFAULT_ACCENT_COLOR,
            },
            "aliases": ("spark", "spark236", "spark236.myshopify.com"),
        },
        "minal": {
            "key": "minal",
            "display_name": (os.getenv("MINAL_DISPLAY_NAME") or "Minal").strip(),
            "short_name": (os.getenv("MINAL_SHORT_NAME") or os.getenv("MINAL_DISPLAY_NAME") or "Minal").strip(),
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
            "order_url": (os.getenv("MINAL_ORDER_URL") or "").strip(),
            "brand_label": (os.getenv("MINAL_DEFAULT_BRAND") or "").strip(),
            "default_brand": (os.getenv("MINAL_DEFAULT_BRAND") or "").strip().lower(),
            "model_plate_file": (os.getenv("MINAL_MODEL_PLATE_FILE") or "").strip(),
            "theme": {
                "primary": MINAL_PRIMARY_COLOR,
                "accent": MINAL_ACCENT_COLOR,
            },
            "aliases": (
                "minal",
                "minaltest",
                "minal test store",
                "minaltest-store",
                "minaltest-store.myshopify.com",
            ),
        },
        "sony": {
            "key": "sony",
            "display_name": (os.getenv("SONY_DISPLAY_NAME") or "Sony").strip(),
            "short_name": (os.getenv("SONY_SHORT_NAME") or os.getenv("SONY_DISPLAY_NAME") or "Sony").strip(),
            "store": (os.getenv("SONY_SHOPIFY_STORE") or "").strip(),
            "access_token": (os.getenv("SONY_ACCESS_TOKEN") or "").strip(),
            "client_id": (os.getenv("SONY_CLIENT_ID") or "").strip(),
            "client_secret": (os.getenv("SONY_CLIENT_SECRET") or "").strip(),
            "storefront_token": (os.getenv("SONY_STOREFRONT_ACCESS_TOKEN") or "").strip(),
            "api_version": (os.getenv("SONY_API_VERSION") or "2025-01").strip(),
            "public_url": (
                os.getenv("SONY_PUBLIC_URL")
                or (
                    f"https://{(os.getenv('SONY_SHOPIFY_STORE') or '').strip()}"
                    if (os.getenv("SONY_SHOPIFY_STORE") or "").strip()
                    else ""
                )
            )
            .strip()
            .rstrip("/"),
            "support_email": (os.getenv("SONY_SUPPORT_EMAIL") or "").strip(),
            "support_phone": (os.getenv("SONY_SUPPORT_PHONE") or "").strip(),
            "support_url": (os.getenv("SONY_SUPPORT_URL") or "").strip(),
            "order_url": (os.getenv("SONY_ORDER_URL") or "").strip(),
            "brand_label": (os.getenv("SONY_DEFAULT_BRAND") or "").strip(),
            "default_brand": (os.getenv("SONY_DEFAULT_BRAND") or "").strip().lower(),
            "model_plate_file": (os.getenv("SONY_MODEL_PLATE_FILE") or "").strip(),
            "theme": {
                "primary": _normalize_hex(
                    os.getenv("SONY_PRIMARY_COLOR"), DEFAULT_PRIMARY_COLOR
                ),
                "accent": _normalize_hex(
                    os.getenv("SONY_ACCENT_COLOR"), DEFAULT_ACCENT_COLOR
                ),
            },
            "aliases": tuple(
                x
                for x in (
                    "sony",
                    (os.getenv("SONY_SHOPIFY_STORE") or "").strip().lower(),
                    (os.getenv("SONY_SHOPIFY_STORE") or "").strip().lower().split(".")[0],
                )
                if x
            ),
        },
        "lenovo": {
            "key": "lenovo",
            "display_name": (os.getenv("LENOVO_DISPLAY_NAME") or "Lenovo").strip(),
            "short_name": (os.getenv("LENOVO_SHORT_NAME") or os.getenv("LENOVO_DISPLAY_NAME") or "Lenovo").strip(),
            "store": (os.getenv("LENOVO_SHOPIFY_STORE") or "").strip(),
            "access_token": (os.getenv("LENOVO_ACCESS_TOKEN") or "").strip(),
            "client_id": (os.getenv("LENOVO_CLIENT_ID") or "").strip(),
            "client_secret": (os.getenv("LENOVO_CLIENT_SECRET") or "").strip(),
            "storefront_token": (os.getenv("LENOVO_STOREFRONT_ACCESS_TOKEN") or "").strip(),
            "api_version": (os.getenv("LENOVO_API_VERSION") or "2025-01").strip(),
            "public_url": (
                os.getenv("LENOVO_PUBLIC_URL")
                or (
                    f"https://{(os.getenv('LENOVO_SHOPIFY_STORE') or '').strip()}"
                    if (os.getenv("LENOVO_SHOPIFY_STORE") or "").strip()
                    else ""
                )
            )
            .strip()
            .rstrip("/"),
            "support_email": (os.getenv("LENOVO_SUPPORT_EMAIL") or "").strip(),
            "support_phone": (os.getenv("LENOVO_SUPPORT_PHONE") or "").strip(),
            "support_url": (os.getenv("LENOVO_SUPPORT_URL") or "").strip(),
            "order_url": (os.getenv("LENOVO_ORDER_URL") or "").strip(),
            "brand_label": (os.getenv("LENOVO_DEFAULT_BRAND") or "").strip(),
            "default_brand": (os.getenv("LENOVO_DEFAULT_BRAND") or "").strip().lower(),
            "model_plate_file": (os.getenv("LENOVO_MODEL_PLATE_FILE") or "").strip(),
            "theme": {
                "primary": _normalize_hex(
                    os.getenv("LENOVO_PRIMARY_COLOR"), DEFAULT_PRIMARY_COLOR
                ),
                "accent": _normalize_hex(
                    os.getenv("LENOVO_ACCENT_COLOR"), DEFAULT_ACCENT_COLOR
                ),
            },
            "aliases": tuple(
                x
                for x in (
                    "lenovo",
                    (os.getenv("LENOVO_SHOPIFY_STORE") or "").strip().lower(),
                    (os.getenv("LENOVO_SHOPIFY_STORE") or "").strip().lower().split(".")[0],
                )
                if x
            ),
        },
        "bertazzoni": {
            "key": "bertazzoni",
            "display_name": (os.getenv("BERTAZZONI_DISPLAY_NAME") or "Bertazzoni Parts").strip(),
            "short_name": (os.getenv("BERTAZZONI_SHORT_NAME") or os.getenv("BERTAZZONI_DISPLAY_NAME") or "Bertazzoni").strip(),
            "store": (os.getenv("BERTAZZONI_SHOPIFY_STORE") or "").strip(),
            "access_token": (os.getenv("BERTAZZONI_ACCESS_TOKEN") or "").strip(),
            "client_id": (os.getenv("BERTAZZONI_CLIENT_ID") or "").strip(),
            "client_secret": (os.getenv("BERTAZZONI_CLIENT_SECRET") or "").strip(),
            "storefront_token": (os.getenv("BERTAZZONI_STOREFRONT_ACCESS_TOKEN") or "").strip(),
            "api_version": (os.getenv("BERTAZZONI_API_VERSION") or "2025-01").strip(),
            "public_url": (
                os.getenv("BERTAZZONI_PUBLIC_URL")
                or (
                    f"https://{(os.getenv('BERTAZZONI_SHOPIFY_STORE') or '').strip()}"
                    if (os.getenv("BERTAZZONI_SHOPIFY_STORE") or "").strip()
                    else ""
                )
            )
            .strip()
            .rstrip("/"),
            "support_email": (os.getenv("BERTAZZONI_SUPPORT_EMAIL") or "").strip(),
            "support_phone": (os.getenv("BERTAZZONI_SUPPORT_PHONE") or "").strip(),
            "support_url": (os.getenv("BERTAZZONI_SUPPORT_URL") or "").strip(),
            "order_url": (os.getenv("BERTAZZONI_ORDER_URL") or "").strip(),
            "brand_label": (os.getenv("BERTAZZONI_DEFAULT_BRAND") or "").strip(),
            "default_brand": (os.getenv("BERTAZZONI_DEFAULT_BRAND") or "").strip().lower(),
            "model_plate_file": (os.getenv("BERTAZZONI_MODEL_PLATE_FILE") or "").strip(),
            "theme": {
                "primary": _normalize_hex(
                    os.getenv("BERTAZZONI_PRIMARY_COLOR"), DEFAULT_PRIMARY_COLOR
                ),
                "accent": _normalize_hex(
                    os.getenv("BERTAZZONI_ACCENT_COLOR"), DEFAULT_ACCENT_COLOR
                ),
            },
            "aliases": tuple(
                x
                for x in (
                    "bertazzoni",
                    "bertazzoni parts",
                    (os.getenv("BERTAZZONI_SHOPIFY_STORE") or "").strip().lower(),
                    (os.getenv("BERTAZZONI_SHOPIFY_STORE") or "").strip().lower().split(".")[0],
                )
                if x
            ),
        },
    }

    @classmethod
    def get_shop_overrides(cls) -> dict[str, str]:
        """Return active {source_shop: target_shop} test overrides from env.

        Example: SPARK_SHOP_OVERRIDE=sony, MINAL_SHOP_OVERRIDE=lenovo.
        Only applies when the target store exists and has admin credentials.
        """
        overrides: dict[str, str] = {}
        for key in cls.SHOPIFY_STORES:
            env_name = f"{key.upper()}_SHOP_OVERRIDE"
            target = (os.getenv(env_name) or "").strip().lower()
            if (
                target
                and target != key
                and target in cls.SHOPIFY_STORES
                and cls._has_admin_creds(cls.SHOPIFY_STORES.get(target))
            ):
                overrides[key] = target
        return overrides

    @classmethod
    def resolve_shop_key(cls, shop_hint: str | None, apply_override: bool = True) -> str:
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

        matched = ""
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
                matched = key
                break
        if matched and apply_override:
            return cls.get_shop_overrides().get(matched, matched)
        return matched

    @classmethod
    def set_active_shop(cls, shop_hint: str | None, apply_override: bool = True) -> str:
        """Bind the active Shopify store key for the current request/context (or '')."""
        key = cls.resolve_shop_key(shop_hint, apply_override=apply_override)
        _active_shopify_store_var.set(key)
        return key

    @classmethod
    def get_active_shop_key(cls) -> str:
        """Return the active Shopify store key (or '' if no shop is selected)."""
        return _active_shopify_store_var.get() or ""

    @classmethod
    def get_store_brand(cls, shop_hint: str | None = None) -> str:
        """Return fixed default brand (lowercase) for single-brand stores from .env, else ''."""
        key = cls.resolve_shop_key(shop_hint) if shop_hint else cls.get_active_shop_key()
        cfg = cls.SHOPIFY_STORES.get(key) if key else None
        return str((cfg or {}).get("default_brand") or "").strip().lower()

    @classmethod
    def get_store_brand_label(cls, shop_hint: str | None = None) -> str:
        """Return display-cased fixed brand label (e.g. 'Sony', 'Lenovo') for single-brand stores, else ''."""
        key = cls.resolve_shop_key(shop_hint) if shop_hint else cls.get_active_shop_key()
        cfg = cls.SHOPIFY_STORES.get(key) if key else None
        raw = str((cfg or {}).get("brand_label") or (cfg or {}).get("default_brand") or "").strip()
        if not raw:
            return ""
        return raw.title() if raw.islower() else raw

    @classmethod
    def get_store_model_plates(cls, shop_hint: str | None = None) -> list[dict]:
        """Load per-store model-plate category/image items from JSON configured via .env."""
        key = cls.resolve_shop_key(shop_hint) if shop_hint else cls.get_active_shop_key()
        cfg = cls.SHOPIFY_STORES.get(key) if key else None
        filename = os.path.basename(str((cfg or {}).get("model_plate_file") or "").strip())
        if not filename:
            return []
        base_dir = os.path.dirname(os.path.abspath(__file__))
        plates_dir = os.path.join(base_dir, cls.MODEL_PLATES_DIR or "model_plates")
        fpath = os.path.join(plates_dir, filename)
        if not os.path.isfile(fpath):
            return []
        try:
            with open(fpath, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception:
            return []
        items = raw.get("items") if isinstance(raw, dict) else raw
        if not isinstance(items, list):
            return []
        out: list[dict] = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            cat = str(entry.get("category") or entry.get("Category") or entry.get("id") or "").strip()
            img = str(entry.get("image") or entry.get("Image") or "").strip()
            item_id = str(entry.get("id") or "").strip()
            if cat and img:
                out.append({"id": item_id, "Category": cat, "Image": img})
        return out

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
            return {"phone": "", "email": "", "url": "", "order_url": "", "text": "our store support page"}
        pub = (cfg.get("public_url") or "").rstrip("/")
        url = (cfg.get("support_url") or (f"{pub}/pages/contact" if pub else "")).strip()
        raw_order = (cfg.get("order_url") or "").strip()
        if raw_order.lower().startswith(("http://", "https://")):
            order_url = raw_order
        elif raw_order.startswith("/") and pub:
            order_url = f"{pub}{raw_order}"
        else:
            order_url = ""
        phone = (cfg.get("support_phone") or "").strip()
        email = (cfg.get("support_email") or "").strip()
        parts = []
        if phone:
            parts.append(f"phone {phone}")
        if email:
            parts.append(f"email {email}")
        if url:
            parts.append(f"contact page {url}")
        if order_url:
            parts.append(f"order tracking {order_url}")
        return {
            "phone": phone,
            "email": email,
            "url": url,
            "order_url": order_url,
            "text": ", ".join(parts) if parts else "our store support team",
        }

    @classmethod
    def get_store_theme(
        cls, shop_hint: str | None = None, apply_override: bool = True
    ) -> dict[str, str | bool]:
        """Resolve UI theme tokens for the active/hinted store (or default theme)."""
        key = (
            cls.resolve_shop_key(shop_hint, apply_override=apply_override)
            if shop_hint
            else cls.get_active_shop_key()
        )
        cfg = cls.SHOPIFY_STORES.get(key) if key else None
        raw_theme = (cfg or {}).get("theme") or {}
        return _build_theme_tokens(
            raw_theme.get("primary") or cls.DEFAULT_PRIMARY_COLOR,
            raw_theme.get("accent") or cls.DEFAULT_ACCENT_COLOR,
        )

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
