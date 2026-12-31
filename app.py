"""
OEM Appliance Assistant — app.py
Flask backend powering three intents: troubleshooting, product_search, fallback.

This is the thin Flask/routing layer. Business logic lives in:
  - algolia.py            → Algolia search/catalog helpers
  - encompass_service.py  → Encompass availability lookups
  - shopify_service.py    → Shopify order lookup + cart operations
  - entities.py           → session-memory defaults, brand/appliance
                             constants, entity extraction + context switching
  - ai_services.py        → OpenAI-powered intent detection & conversational
                             flows + AI product suggestions
  - product_search.py     → orchestrates Algolia + availability + AI
                             suggestions into a single product search

OPTIMIZATIONS APPLIED (no functionality changed):
  1. enrich_with_availability   → parallel Encompass calls via ThreadPoolExecutor
  2. generate_ai_product_suggestions → catalog + web-search calls run in parallel
  3. detect_intent + extract_entities_ai → merged into ONE OpenAI call per turn
  4. verify_with_algolia        → parallel part/model lookups
  5. Production WSGI hint       → use gunicorn/waitress instead of app.run(debug=True)
"""

import base64
import copy
import io
import json
import logging
import re
import html as _html
import sys
import time
import uuid
from urllib.parse import unquote_plus
from datetime import datetime, timedelta, timezone
from flask import (
    Flask,
    jsonify,
    render_template,
    request,
    session,
    Response,
    stream_with_context,
    url_for,
)
from flask_cors import CORS
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from config import Config
import database as db
import os
from dotenv import load_dotenv

load_dotenv()
from encompass_service import enrich_with_availability
from shopify_service import (
    lookup_shopify_orders_graphql,
    format_order_response,
    _create_cart,
    _add_item_to_cart,
    resolve_nla_substitutes,
    inspect_shopify_catalog,
    get_sample_model_numbers,
    verify_with_shopify,
    _parse_models_from_meta,
    prefetch_parts_for_model,
    get_parts_for_model_blocking,
    get_model_appliance,
    get_model_brand,
    get_model_page_info,
    get_part_page_info,
    get_shop_display_name,
    get_store_catalog_snapshot,
    get_cached_store_appliance,
    set_cached_store_appliance,
    search_store_category_evidence,
    is_code_verified_in_catalog,
    _norm_sku,
    check_part_model_compatibility,
    search_by_part_number,
    is_generic_part_type,
    clean_real_part_type,
)
from entities import (
    DEFAULT_MEMORY,
    SKIP_ANSWER,
    validate_brand,
    detect_appliance_mention,
    detect_alphanumeric_codes,
    merge_entities,
    detect_context_switch,
    apply_context_switch,
    filter_parts_by_appliance,
    handle_entity_change_request,
    track_pending_question,
    check_part_appliance_compatibility,
    ensure_default_memory_fields,
    apply_controlled_entity_updates,
    detect_no_model_number,
    model_number_unavailable,
    mark_model_number_unavailable,
    clear_model_number_unavailable,
    is_same_part_type,
)
from ai_services import (
    openai_client,
    log_ai_usage,
    detect_intent_and_entities,
    troubleshoot_ai,
    likely_causes_preview,
    product_search_ai,
    generate_ai_product_suggestions,
    generate_ai_part_testing_guide,
    verify_chat_response,
    order_flow_still_answering,
    order_support_reply,
    is_support_request_ai,
    support_redirect_reply,
    short_reply,
    compose_search_reply,
    compatibility_reply,
    suggest_other_parts,
    generate_store_starter_queries,
    out_of_scope_store_reply,
    plan_store_category_search,
    verify_store_category_match,
    unverified_model_reply,
    match_part_request,
    disambiguate_model_or_part,
    context_switch_reply,
    identifier_switch_reply,
    resolve_part_choice,
    generate_howto_answer,
    detect_howto_ai,
    detect_part_type_ai,
)
from openai import OpenAI
from product_search import (
    execute_product_search,
    build_final_recommendations,
    clean_part_type_display,
    _expand_part_types,
)
from generic_product import handle_generic_product, suggest_parts_without_model

# ---------------------------------------------------------------------------
# "User does not have the model number" flow
# ---------------------------------------------------------------------------
# Set to False to show only the written causes/parts (no product/AI-suggestion
# cards) while the model number is unknown.
NO_MODEL_SHOW_GENERIC_PARTS = True

NO_MODEL_BRAND_OPTIONS = ["Whirlpool", "GE", "Samsung", "LG", "Frigidaire", "Other"]
NO_MODEL_APPLIANCE_OPTIONS = [
    "Refrigerator",
    "Washer",
    "Dryer",
    "Dishwasher",
    "Oven",
    "Range",
    "Microwave",
    "Other",
]
NO_MODEL_ACK_TEXT = (
    "No issue at all! 😊 You don't need the model number to get started — "
    "I can still help you find the right part. Just a quick detail or two first."
)
NO_MODEL_PARTS_NOTE = (
    "\n\nℹ️ **Please check before you buy:** since I don't have your model number, "
    "these are the most likely parts for your symptoms and I can't confirm they fit "
    "your appliance. Check your model number before ordering, or tap **📷 Scan** to "
    "photograph the label and I'll match the exact parts."
)
# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(level=logging.INFO, format="%(levelname)s | %(name)s | %(message)s")
logger = logging.getLogger(__name__)

if hasattr(sys.stdout, "buffer"):
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")
if hasattr(sys.stderr, "buffer"):
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8")

# ---------------------------------------------------------------------------
# App bootstrap
# ---------------------------------------------------------------------------
app = Flask(__name__)
app.secret_key = "chatbot_secret_key"

# Sessions (and the conversation memory carried in them) auto-reset after
# 1 hour of inactivity — see setup_session() below.
SESSION_TIMEOUT = timedelta(hours=1)
app.config["PERMANENT_SESSION_LIFETIME"] = SESSION_TIMEOUT

app.config.update(
    SESSION_COOKIE_SAMESITE="None",
    SESSION_COOKIE_SECURE=True,  # your site is https, so this works
    SESSION_COOKIE_PARTITIONED=True,  # Flask/Werkzeug 3.1+, survives Chrome's third-party cookie phase-out
)


db.init_db()  # create tables on startup if they don't exist
_CORS_ORIGINS = [
    "https://d18d-150-129-146-122.ngrok-free.app",
    "http://127.0.0.1:5000",
    "http://localhost:5000",
    "http://127.0.0.1:4040",
]
for _shop_origin in Config.get_all_shopify_origins():
    if _shop_origin not in _CORS_ORIGINS:
        _CORS_ORIGINS.append(_shop_origin)

CORS(
    app,
    supports_credentials=True,
    origins=_CORS_ORIGINS,
)
BASE_URL = os.getenv("BASE_URL", " ")
label_scan_client = OpenAI(api_key=Config.LABEL_SCAN_OPENAI_KEY)


# ---------------------------------------------------------------------------
# Session middleware (with signed JSON fallback when cookies are blocked)
# ---------------------------------------------------------------------------
_CHAT_STATE_KEYS = (
    "session_id",
    "memory",
    "last_reply_text",
    "last_message_id",
    "cart_id",
    "shop_key",
    "no_override",
    "last_active",
)


def _chat_state_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(app.secret_key, salt="chat-state-v1")


def _mint_tab_chat_state(shop_key: str | None = None, no_override: bool = False) -> str:
    """Create a fresh, signed per-tab chat_state token so concurrent tabs never share state."""
    state: dict = {
        "session_id": str(uuid.uuid4()),
        "memory": copy.deepcopy(DEFAULT_MEMORY),
        "last_active": datetime.now(timezone.utc).isoformat(),
    }
    if shop_key:
        state["shop_key"] = shop_key
    if no_override:
        state["no_override"] = True
    return _chat_state_serializer().dumps(state)


def _dump_chat_state() -> str:
    state = {k: session.get(k) for k in _CHAT_STATE_KEYS if session.get(k) is not None}
    return _chat_state_serializer().dumps(state)


def _load_chat_state(token: str) -> dict | None:
    if not token or not isinstance(token, str):
        return None
    try:
        data = _chat_state_serializer().loads(
            token, max_age=int(SESSION_TIMEOUT.total_seconds())
        )
        return data if isinstance(data, dict) else None
    except (BadSignature, SignatureExpired, TypeError, ValueError):
        return None


def _attach_chat_state(inner):
    resp_obj, status_code = inner if isinstance(inner, tuple) else (inner, 200)
    if status_code != 200:
        return inner
    try:
        data = resp_obj.get_json()
    except Exception:
        return inner
    if not isinstance(data, dict):
        return inner
    if "memory" not in data and isinstance(session.get("memory"), dict):
        data["memory"] = session.get("memory")
    if Config.has_active_shop():
        active_cfg = Config.get_shopify_config()
        data["shop"] = active_cfg["key"]
        data["store_url"] = active_cfg["public_url"]
        data["shop_name"] = get_shop_display_name()
        data["support"] = Config.get_support_contact()
        ents = data.get("entities") if isinstance(data.get("entities"), dict) else None
        if ents is None:
            mem = data.get("memory") if isinstance(data.get("memory"), dict) else (session.get("memory") or {})
            ents = mem.get("entities") if isinstance(mem, dict) else {}
        model_num = str((ents or {}).get("model_number") or "").strip()
        model_page = None
        if model_num:
            mp = get_model_page_info(model_num)
            handle = str((mp or {}).get("handle") or "").strip()
            brand_val = str((mp or {}).get("vendor") or (ents or {}).get("brand") or "").strip()
            if mp and handle and brand_val:
                pub = (active_cfg.get("public_url") or "").rstrip("/")
                if pub:
                    model_page = {
                        "model_number": model_num,
                        "title": mp.get("title") or f"{brand_val} {model_num}".strip(),
                        "handle": handle,
                        "url": f"{pub}/products/{handle}?pf",
                        "product_id": mp.get("product_id") or model_num,
                    }
        data["model_page"] = model_page
    data["chat_state"] = _dump_chat_state()
    return jsonify(data), status_code


def _require_active_shop():
    """Return a 400 JSON response when no valid configured shop is active."""
    if Config.has_active_shop():
        return None
    return (
        jsonify(
            {
                "error": (
                    "Shop is required to start chat. Open the assistant from a "
                    "configured Shopify store (e.g. ?shop=spark or ?shop=minal)."
                ),
                "shop_required": True,
            }
        ),
        400,
    )


def _resolve_request_shop_hint() -> str | None:
    payload = request.get_json(silent=True)
    if isinstance(payload, dict) and payload.get("shop"):
        return str(payload.get("shop"))
    for explicit in (
        request.args.get("shop"),
        request.form.get("shop"),
        request.headers.get("X-Shopify-Shop"),
    ):
        if explicit:
            return str(explicit)
    for header_val in (
        request.headers.get("Origin"),
        request.headers.get("Referer"),
        request.host,
    ):
        if not header_val:
            continue
        low = str(header_val).lower()
        for cfg in Config.SHOPIFY_STORES.values():
            store_dom = (cfg.get("store") or "").lower()
            if (store_dom and store_dom in low) or any(
                alias in low for alias in (cfg.get("aliases") or ()) if "." in alias
            ):
                return str(header_val)
    return None


_PAGE_ENTRY_ENDPOINTS = {
    "partfinder_page",
    "home",
    "compatibility_page",
    "home_with_url_context",
    "label_scanner_page",
}


@app.before_request
def setup_session() -> None:
    now = datetime.now(timezone.utc)
    payload = (
        request.get_json(silent=True)
        if request.method in ("POST", "PUT", "PATCH")
        else None
    )

    # Guarantee a clean session when the client explicitly flags a post-reset turn,
    # even if the browser retained a stale session cookie across proxy/iframe layers.
    def _truthy_flag(val) -> bool:
        return val in (True, 1, "1", "true", "True")

    forced_reset = isinstance(payload, dict) and payload.get("reset_session") is True
    restored_from_token = False
    restored_no_override = False
    if forced_reset:
        hint_shop = _resolve_request_shop_hint() or session.get("shop_key")
        for k in _CHAT_STATE_KEYS:
            session.pop(k, None)
        raw_state = payload.get("chat_state")
        restored = _load_chat_state(raw_state) if raw_state else None
        if restored and restored.get("session_id"):
            for key in _CHAT_STATE_KEYS:
                if key in restored and restored[key] is not None:
                    session[key] = restored[key]
            restored_no_override = bool(restored.get("no_override"))
        else:
            session["session_id"] = str(uuid.uuid4())
            session["memory"] = copy.deepcopy(DEFAULT_MEMORY)
        if hint_shop and "shop_key" not in session:
            _no_ov_hint = (
                _truthy_flag(request.args.get("no_override"))
                or _truthy_flag(payload.get("no_override"))
            )
            resolved_hint = Config.resolve_shop_key(
                hint_shop, apply_override=not _no_ov_hint
            )
            if resolved_hint:
                session["shop_key"] = resolved_hint
        restored_from_token = True

    # Always restore per-tab signed chat_state when present on POST/PUT/PATCH so
    # multiple tabs in the same browser stay completely isolated from each other.
    if not forced_reset and request.method in ("POST", "PUT", "PATCH"):
        raw_state = None
        if isinstance(payload, dict):
            raw_state = payload.get("chat_state")
        if not raw_state:
            raw_state = request.form.get("chat_state")
        restored = _load_chat_state(raw_state) if raw_state else None
        if restored and restored.get("session_id"):
            for k in _CHAT_STATE_KEYS:
                session.pop(k, None)
            for key in _CHAT_STATE_KEYS:
                if key in restored and restored[key] is not None:
                    session[key] = restored[key]
            restored_from_token = True
            restored_no_override = bool(restored.get("no_override"))
        elif raw_state:
            # Token invalid/expired -> reset only chat state keys for this turn
            for k in _CHAT_STATE_KEYS:
                session.pop(k, None)

    # Reset cookie-backed chat state if the last request was over SESSION_TIMEOUT ago.
    last_active_raw = None if restored_from_token else session.get("last_active")
    if last_active_raw:
        try:
            last_active = datetime.fromisoformat(last_active_raw)
            if now - last_active > SESSION_TIMEOUT:
                logger.info(
                    f"Session inactive for over {SESSION_TIMEOUT} — resetting session."
                )
                for k in _CHAT_STATE_KEYS:
                    session.pop(k, None)
        except (ValueError, TypeError) as exc:
            logger.warning(
                f"Could not parse last_active timestamp ({exc}) — resetting session."
            )
            for k in _CHAT_STATE_KEYS:
                session.pop(k, None)

    is_new_session = "session_id" not in session
    if is_new_session:
        session["session_id"] = str(uuid.uuid4())
    if "memory" not in session:
        session["memory"] = copy.deepcopy(DEFAULT_MEMORY)

    shop_hint = _resolve_request_shop_hint()
    # Page loads must require an explicit shop hint (?shop=... or Shopify origin/referer);
    # never revive a previous tab's shop cookie when opening bare '/'.
    effective_hint = (
        shop_hint
        if request.endpoint in _PAGE_ENTRY_ENDPOINTS
        else (shop_hint or session.get("shop_key"))
    )
    no_override = bool(
        _truthy_flag(request.args.get("no_override"))
        or _truthy_flag(request.form.get("no_override"))
        or (isinstance(payload, dict) and _truthy_flag(payload.get("no_override")))
        or restored_no_override
        or (
            request.endpoint not in _PAGE_ENTRY_ENDPOINTS
            and session.get("no_override")
        )
    )
    active_shop = Config.set_active_shop(effective_hint, apply_override=not no_override)
    if session.get("shop_key") and session.get("shop_key") != active_shop:
        session.pop("cart_id", None)
    if active_shop:
        session["shop_key"] = active_shop
        if no_override:
            session["no_override"] = True
        else:
            session.pop("no_override", None)
    else:
        session.pop("shop_key", None)
        session.pop("no_override", None)

    if (is_new_session or forced_reset) and not request.path.startswith("/static/"):
        label = "Session started" if is_new_session else "Session reset on chat"
        logger.info(
            f"{label}: {session['session_id']} | shop={_shop_log_label(active_shop)}"
        )

    session["last_active"] = now.isoformat()
    session.permanent = True


def _shop_log_label(active_shop: str | None = None) -> str:
    """Format the active shop key and display name for session logs."""
    key = active_shop if active_shop is not None else Config.get_active_shop_key()
    if not key:
        return "none"
    if Config.has_active_shop(key):
        shop_name = get_shop_display_name(key)
        if shop_name and shop_name.lower() != key.lower():
            return f"{key} ({shop_name})"
    return key


# ---------------------------------------------------------------------------
# Routes — pages
# ---------------------------------------------------------------------------
@app.route("/previous_one")
def home():
    return render_template(
        "ai_assistant/index.html",
        BASE_URL=BASE_URL,
        DEFAULT_SHOP=Config.get_active_shop_key(),
        ACTIVE_SHOP_NAME=(get_shop_display_name() if Config.has_active_shop() else ""),
        SHOP_PUBLIC_URLS=Config.get_public_shop_urls(),
    )


PAGE_CONTEXT_FIELDS = {
    "part": "part_number",
    "model": "model_number",
    "brand": "brand",
    "appliance": "appliance",
}


def _clean_ctx_value(v) -> str:
    v = re.sub(r"\s+", " ", str(v or "")).strip()
    v = re.sub(r"[^\w\s\-/.&+()#]", "", v)
    return v[:80]


def parse_page_context(source) -> dict:
    ctx = {}
    for key in PAGE_CONTEXT_FIELDS:
        val = _clean_ctx_value(source.get(key))
        if val:
            ctx[key] = val
    return ctx


def _normalize_page_context_with_shopify(ctx: dict) -> dict:
    """Reclassify ?part=<sku> as model when Shopify shows that SKU is a Model product."""
    if not ctx or not ctx.get("part") or ctx.get("model") or not Config.has_active_shop():
        return ctx
    code = ctx["part"]
    try:
        verified = verify_with_shopify({"part_number": code})
        if (
            verified.get("model_number")
            and not verified.get("part_number")
            and is_code_verified_in_catalog(code)
        ):
            out = dict(ctx)
            out["model"] = out.pop("part")
            if not out.get("brand"):
                b = get_model_brand(code)
                if b:
                    out["brand"] = b
            if not out.get("appliance"):
                a = get_model_appliance(code)
                if a:
                    out["appliance"] = a
            logger.info(
                f"page_context reclassified '{code}' from part -> model via Shopify catalog"
            )
            return out
    except Exception as exc:
        logger.debug(f"_normalize_page_context_with_shopify failed for {code}: {exc}")
    return ctx


def apply_page_context(memory: dict, ctx: dict) -> dict:
    memory.clear()
    memory.update(copy.deepcopy(DEFAULT_MEMORY))
    ents = memory["entities"]
    status = memory["entity_status"]
    for key, ent in PAGE_CONTEXT_FIELDS.items():
        val = ctx.get(key)
        if not val:
            continue
        if ent in ("part_number", "model_number"):
            val = val.upper()
        ents[ent] = val
        status[ent] = "provided"
    memory["page_context"] = dict(ctx)
    return memory


HIDE_PRICING_BRANDS = {"brandsmarttech"}


_WELCOME_STARTERS_CACHE: dict[str, dict] = {}


def _store_domain_cache_key() -> str:
    """Return a unique cache key combining active shop key and resolved Shopify domain."""
    if not Config.has_active_shop():
        return ""
    cfg = Config.get_shopify_config()
    return f"{cfg.get('key', '')}|{cfg.get('store', '')}".lower()


def _build_welcome_starters(
    avoid_queries: list[str] | None = None,
    *,
    force_refresh: bool = False,
) -> dict:
    """Build or reuse store-specific AI starter queries keyed by (shop_key, shop_domain)."""
    domain_key = _store_domain_cache_key()
    if not domain_key:
        return {}
    if not force_refresh and domain_key in _WELCOME_STARTERS_CACHE:
        return _WELCOME_STARTERS_CACHE[domain_key]

    try:
        snapshot = get_store_catalog_snapshot() if Config.has_active_shop() else {}
    except Exception as exc:
        logger.warning(f"_build_welcome_starters snapshot failed: {exc}")
        snapshot = {}

    if avoid_queries is None:
        avoid_queries = list(session.get("last_welcome_queries") or [])

    data = generate_store_starter_queries(
        snapshot,
        avoid_queries=avoid_queries,
        session_id=session.get("session_id"),
    )
    if Config.has_active_shop():
        data["plate_categories"] = [
            p["Category"] for p in Config.get_store_model_plates() if p.get("Category")
        ]
    else:
        data["plate_categories"] = None
    data["domain_key"] = domain_key
    _WELCOME_STARTERS_CACHE[domain_key] = data

    queries = list(data.get("queries") or [])
    if queries:
        merged = list(dict.fromkeys(list(avoid_queries or []) + queries))
        session["last_welcome_queries"] = merged[-12:]
        session.modified = True
    return data


_STORE_BACKGROUND_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "static", "background"
)
_STORE_LAUNCHER_POS = {
    "spark": "left:50%;top:88.8%;",
    "minal": "left:50%;top:96.2%;",
    "sony": "left:50%;top:92.8%;",
    "lenovo": "left:50%;top:90.5%;",
}


def _resolve_store_background_url(shop_key: str) -> str:
    """Return URL to a store's static screenshot in static/background/ if present."""
    clean = re.sub(r"[^a-z0-9_-]+", "", (shop_key or "").strip().lower())
    if not clean or not os.path.isdir(_STORE_BACKGROUND_DIR):
        return ""
    for ext in (".webp", ".png", ".jpg", ".jpeg"):
        fname = f"{clean}{ext}"
        fpath = os.path.join(_STORE_BACKGROUND_DIR, fname)
        if os.path.isfile(fpath):
            try:
                ver = int(os.path.getmtime(fpath))
            except OSError:
                ver = 1
            return url_for("static", filename=f"background/{fname}", v=ver)
    return ""


def _build_store_launcher_cards() -> list[dict]:
    """Build metadata for the storefront preview UI from Config/env store definitions."""
    overrides = Config.get_shop_overrides()
    cards: list[dict] = []
    for key, cfg in Config.SHOPIFY_STORES.items():
        name = (cfg.get("display_name") or key.title()).strip()
        short_name = (cfg.get("short_name") or name.split()[0]).strip()
        theme = Config.get_store_theme(key, apply_override=False)
        cards.append(
            {
                "key": key,
                "name": name,
                "short_name": short_name,
                "store": cfg.get("store") or "",
                "public_url": cfg.get("public_url") or "",
                "has_creds": Config._has_admin_creds(cfg),
                "override_target": overrides.get(key) or "",
                "theme": theme,
                "launcher_bg": theme.get("primary") or theme.get("launcher_bg") or "#1360C5",
                "launcher_pos": _STORE_LAUNCHER_POS.get(key, "left:50%;top:90%;"),
                "bg_url": _resolve_store_background_url(key),
            }
        )
    return cards


@app.route("/")
@app.route("/<path:raw_text>")
def partfinder_page(raw_text=None):
    seeded_message = ""
    hide_pricing = False
    if raw_text:
        decoded_text = unquote_plus(raw_text).strip().strip("/")
        first, _, rest = decoded_text.partition("/")
        if first.lower() in HIDE_PRICING_BRANDS:
            hide_pricing = True
            decoded_text = rest.strip()  # message is whatever follows the brand
        if len(decoded_text) >= 3:
            seeded_message = decoded_text
    elif request.args.get("q"):
        seeded_message = request.args.get("q").strip()
    elif request.args.get("query"):
        seeded_message = request.args.get("query").strip()
    page_context = _normalize_page_context_with_shopify(
        parse_page_context(request.args)
    )
    if page_context and not seeded_message:
        _bits = []
        if page_context.get("brand"):
            _bits.append(page_context["brand"])
        if page_context.get("appliance"):
            _bits.append(page_context["appliance"])
        if page_context.get("part"):
            _bits.append(f"part number {page_context['part']}")
        if page_context.get("model"):
            _bits.append(f"model number {page_context['model']}")
        seeded_message = " ".join(_bits)

    explicit_shop_param = (request.args.get("shop") or "").strip()
    if (
        not raw_text
        and not seeded_message
        and not page_context
        and not explicit_shop_param
        and not Config.has_active_shop()
    ):
        raw_preview = (request.args.get("preview") or "").strip().lower()
        cards = _build_store_launcher_cards()
        card_map = {c["key"]: c for c in cards}
        preview_shop = (
            card_map.get(Config.resolve_shop_key(raw_preview, apply_override=False))
            if raw_preview
            else None
        )
        return render_template(
            "ai_assistant/store_launcher.html",
            STORES=cards,
            PREVIEW_SHOP=preview_shop,
            CHAT_ROOT_URL=url_for("partfinder_page"),
        )

    _domain_key = _store_domain_cache_key()
    _no_override = bool(session.get("no_override"))
    return render_template(
        "ai_assistant/partfinder.html",
        BASE_URL=BASE_URL,
        seeded_message=seeded_message,
        hide_pricing=hide_pricing,
        page_context=page_context,
        DEFAULT_SHOP=Config.get_active_shop_key(),
        ACTIVE_SHOP_NAME=(get_shop_display_name() if Config.has_active_shop() else ""),
        SINGLE_STORE_BRAND=(Config.get_store_brand_label() if Config.has_active_shop() else ""),
        STORE_MODEL_PLATES=(Config.get_store_model_plates() if Config.has_active_shop() else []),
        SUPPORT_CONTACT_INFO=(Config.get_support_contact() if Config.has_active_shop() else {}),
        SHOP_PUBLIC_URLS=Config.get_public_shop_urls(),
        SHOP_OVERRIDES=({} if _no_override else Config.get_shop_overrides()),
        NO_OVERRIDE_SHOP=_no_override,
        STORE_THEME=Config.get_store_theme(),
        STORE_DOMAIN_KEY=_domain_key,
        WELCOME_STARTERS=(_WELCOME_STARTERS_CACHE.get(_domain_key) if _domain_key else None),
        INITIAL_CHAT_STATE=(
            _mint_tab_chat_state(Config.get_active_shop_key(), no_override=_no_override)
            if Config.has_active_shop()
            else None
        ),
    )


@app.route("/compatibility-check")
def compatibility_page():
    return render_template(
        "ai_assistant/compatibility.html",
        BASE_URL=BASE_URL,
        DEFAULT_SHOP=Config.get_active_shop_key(),
        ACTIVE_SHOP_NAME=(get_shop_display_name() if Config.has_active_shop() else ""),
        SHOP_PUBLIC_URLS=Config.get_public_shop_urls(),
    )


# =====================================================================
# PASTE THIS into app.py, directly ABOVE this existing line (~line 4182):
#
#     @app.route("/part-guide")
#     def part_guide():
#
# Nothing else in app.py needs to change. `jsonify` and `request` are
# already imported there (they are used by /part-guide).
#
# Appliance names MUST match the buttons in partfinder.html:
#   Refrigerator, Dishwasher, Washer, Dryer, Oven & range, Microwave
# =====================================================================

MODEL_PLATE_LOCATIONS = {
    "refrigerator": {
        "appliance": "Refrigerator",
        "locations": [
            {
                "title": "Inside the fresh-food section, upper side wall",
                "detail": "Open the door and check the top left or right inner wall.",
            },
            {
                "title": "Behind the crisper drawers or on the ceiling",
                "detail": "Pull out the drawers or look up at the inside ceiling of the compartment.",
            },
            {
                "title": "Inside the freezer door frame",
                "detail": "Look along the frame edge or the wall just inside the freezer door.",
            },
            {
                "title": "Back of the unit, near the top",
                "detail": "Only on some models. Pull the fridge forward and check the back panel.",
            },
        ],
        "tip": "Use the model number, not the serial number. It is often labeled MODEL or MOD.",
    },
    "dishwasher": {
        "appliance": "Dishwasher",
        "locations": [
            {
                "title": "Edge of the door or inner door panel",
                "detail": "Open the door and check the right, left or top edge.",
            },
            {
                "title": "Inside the tub, along the side rim",
                "detail": "Look on the rim of the tub on either side.",
            },
            {
                "title": "Under the top of the tub or on the door frame",
                "detail": "Check the front frame of the tub, just inside the opening.",
            },
            {
                "title": "Side of the unit (built-in models)",
                "detail": "Only visible if the dishwasher is pulled out of the cabinet.",
            },
        ],
        "tip": "On a built-in dishwasher, check the door edge first. You do not need to pull it out.",
    },
    "washer": {
        "appliance": "Washer",
        "locations": [
            {
                "title": "Inside the door frame or door opening",
                "detail": "Front-load: open the door and check the frame around the opening.",
            },
            {
                "title": "Back of the control panel or top rim",
                "detail": "Top-load: lift the lid and check under the lid or along the top rim.",
            },
            {
                "title": "Back panel of the machine",
                "detail": "Look on the rear panel, near the top, behind the water hoses.",
            },
            {
                "title": "Side or front lower panel",
                "detail": "Some models have the plate on a lower side or the front panel.",
            },
        ],
        "tip": "Top-load washers often have the label under the lid. Front-loaders usually have it on the door frame.",
    },
    "dryer": {
        "appliance": "Dryer",
        "locations": [
            {
                "title": "Inside the door opening",
                "detail": "Open the door and check the frame or the top edge of the opening.",
            },
            {
                "title": "Under the lid or on the top rim",
                "detail": "Lift the top and check the rim or the front lip of the cabinet.",
            },
            {
                "title": "Back panel near the top",
                "detail": "Look at the rear panel, near the exhaust vent.",
            },
            {
                "title": "Inside the lint filter housing",
                "detail": "Pull out the lint filter and look in the slot.",
            },
        ],
        "tip": "If the label is worn out, check the back panel. Do not confuse the model number with the serial number.",
    },
    "oven & range": {
        "appliance": "Oven & range",
        "locations": [
            {
                "title": "Oven door frame (open the door)",
                "detail": "Check the right or left edge of the frame, or the front lip.",
            },
            {
                "title": "Inside the storage or broiler drawer",
                "detail": "Pull out the bottom drawer and look on the frame behind it.",
            },
            {
                "title": "Back of the control panel",
                "detail": "On slide-in ranges, look on the rear of the cooktop control area.",
            },
            {
                "title": "Rear of the oven",
                "detail": "Look on the back panel, near the bottom or on the side.",
            },
        ],
        "tip": "Turn the power off at the breaker before pulling the range away from the wall.",
    },
    "microwave": {
        "appliance": "Microwave",
        "locations": [
            {
                "title": "Inside the door frame",
                "detail": "Open the door and check the frame or the inner edge of the door.",
            },
            {
                "title": "Back panel",
                "detail": "Look at the rear of the unit, near the top or the lower edge.",
            },
            {
                "title": "Side or bottom of the cabinet",
                "detail": "Look on the outer side or the underside. For over-the-range models, check the underside.",
            },
            {
                "title": "Inside the cabinet wall",
                "detail": "Look on the interior side wall, behind the turntable.",
            },
        ],
        "tip": "Unplug it before moving it. Over-the-range models usually have the label on the inside of the door frame.",
    },
}


@app.route("/model-plate-locations")
def model_plate_locations():
    key = (request.args.get("appliance") or "").strip().lower()
    data = MODEL_PLATE_LOCATIONS.get(key)
    if not data:
        return jsonify({"error": "Unknown appliance", "locations": []}), 400
    return jsonify(data)


@app.route("/part-guide")
def part_guide():
    pt = (request.args.get("part_type") or "").strip()
    if not pt or is_generic_part_type(pt):
        return jsonify({"description": "", "steps": []}), 400 if not pt else 200
    # The conversation's detected entities live server-side in the session, so use
    # them when the client didn't send (or sent an empty) appliance/brand/model.
    ent = (session.get("memory") or {}).get("entities") or {}

    def _pick(arg, key):
        v = (request.args.get(arg) or "").strip()
        if not v:
            raw = ent.get(key)
            v = (raw if isinstance(raw, str) else "").strip()
        return v

    appliance = _pick("appliance", "appliance")
    model_number = _pick("model", "model_number")
    brand = _pick("brand", "brand")
    if (
        brand.lower() == model_number.lower()
    ):  # brand slot sometimes holds the model no.
        brand = ""

    # Priority: appliance in memory (user-stated, or derived from the model's
    # `subcate` and stored) > live `subcate` lookup as a fallback > generic guide.
    appliance_source = "user" if appliance else "none"
    if not appliance and model_number:
        appliance = get_model_appliance(model_number) or ""
        if appliance:
            appliance_source = "model-subcate"
    logger.info(
        f"/part-guide part={pt} appliance='{appliance}' (source={appliance_source}) model={model_number}"
    )

    if not appliance:
        # No user appliance and no model subcate: generic guide for this part type only.
        # Hide model/brand so the AI cannot guess an appliance from them.
        brand, model_number = "", ""

    desc, steps = generate_part_guide(
        pt, appliance=appliance, brand=brand, model_number=model_number
    )
    return jsonify({"description": desc, "steps": steps})


@app.route("/label-scanner")
def label_scanner_page():
    return render_template("ai_assistant/scanlabel.html", BASE_URL=BASE_URL)


@app.route("/<path:raw_text>")
def home_with_url_context(raw_text):
    """
    Same page as home(), but lets a link pass raw product text directly in
    the URL path (e.g. copied off a product listing). The decoded text is
    handed to the frontend as SEEDED_MESSAGE, which auto-sends it through
    the normal /chat pipeline on load — the exact same path a pasted chat
    message takes (brand/appliance/model detection, intent routing, etc.),
    so the assistant actually opens the conversation already knowing it
    instead of silently stashing it in session memory with no visible result.

    Example:
        https://<ngrok-host>/LG%20S3RFBN%20...%20Appliance%20Type%20%3A%20Washer

    Any path Flask doesn't already have a more specific route for lands
    here (static routes always take priority over this catch-all), so this
    never shadows /chat, /compatibility-check, etc.
    """
    decoded_text = unquote_plus(raw_text)
    # Don't treat something too short to be real pasted content (e.g. a
    # stray one-word path) as a seed message.
    seeded_message = decoded_text if len(decoded_text) >= 5 else ""

    return render_template(
        "ai_assistant/index.html", BASE_URL=BASE_URL, seeded_message=seeded_message
    )


# ===========================================================================
# Helper: run a product search and make sure the user gets a clear
# "nothing found" message when BOTH Algolia products and the AI
# web-search suggestions come back empty.
#
# Re-running the *exact same* model/part-number/part-type search will
# obviously return the exact same "nothing found" result every time, so if
# we just parrot the same canned sentence back it looks like the bot is
# broken/stuck in a loop. Instead, once we've already told the user we
# found nothing for a given (part_number, model_number, part_type) combo,
# the next time that same combo comes up empty we switch to a follow-up
# message that pushes the conversation forward instead of repeating itself.
# ===========================================================================
def _support_contact_text() -> str:
    """Return dynamic support contact details for the currently active store."""
    if Config.has_active_shop():
        return Config.get_support_contact().get("text") or "our store support page"
    return "our store support page"


def _support_contact_block() -> str:
    """Format multi-line markdown support info for the active store."""
    sc = Config.get_support_contact() if Config.has_active_shop() else {}
    lines = []
    if sc.get("phone"):
        lines.append(f"📞 **Phone:** {sc['phone']}")
    if sc.get("email"):
        lines.append(f"📧 **Email:** {sc['email']}")
    if sc.get("url"):
        lines.append(f"🔗 **Contact Us:** {sc['url']}")
    if sc.get("order_url"):
        lines.append(f"📦 **Track Order:** {sc['order_url']}")
    return "\n".join(lines) or "Please reach out through our store contact page."


def _support_was_mentioned(ai_text: str, support_fact: str) -> bool:
    if not support_fact or not ai_text:
        return False
    sc = Config.get_support_contact() if Config.has_active_shop() else {}
    needles = [
        sc.get("phone"),
        sc.get("email"),
        sc.get("url"),
        "contact",
        "support",
    ]
    low = ai_text.lower()
    return any(n and str(n).lower() in low for n in needles)


def _build_unverified_model_response(
    code: str,
    entities: dict,
    memory: dict,
    save_turn_fn,
    *,
    user_message: str = "",
    session_id: str | None = None,
    selected_model: str = "gpt-4o",
):
    """Build a friendly AI store-miss response when a model code is not in this store's catalog."""
    entities["model_number"] = None
    (memory.get("entity_status") or {}).pop("model_number", None)
    store_label = get_shop_display_name() if Config.has_active_shop() else "our store"
    store_brand = Config.get_store_brand()
    has_plate_guide = False
    try:
        if Config.has_active_shop():
            has_plate_guide = bool(Config.get_store_model_plates())
        else:
            has_plate_guide = True
    except Exception:
        has_plate_guide = False

    ai_copy = unverified_model_reply(
        code,
        store_name=store_label,
        store_brand=store_brand,
        appliance=str(entities.get("appliance") or ""),
        symptom=", ".join(memory.get("symptoms") or []),
        user_message=user_message,
        session_id=session_id or session.get("session_id"),
        model=selected_model or "gpt-4o-mini",
    )
    opts = []
    if has_plate_guide:
        opts.append("Where to find my model number?")
    opts.append("I don't know my model number")
    sugs = [{"question": ai_copy["question"], "options": opts}]
    text = ai_copy["message"]
    track_pending_question(memory, sugs)
    session["memory"] = memory
    save_turn_fn(text, memory.get("intent") or "product_search", [], [], suggestions=sugs)
    return jsonify(
        {
            "response": text,
            "intent": memory.get("intent") or "product_search",
            "stage": memory.get("stage") or "refine",
            "suggestions": sugs,
            "products": [],
            "ai_suggestions": [],
            "final_products": [],
            "causes_grouped": [],
            "preview_causes": memory.get("preview_causes") or [],
            "entities": entities,
            "no_match_reply": True,
        }
    )


def _unverified_model_reply_if_missing(entities: dict, memory: dict, save_turn_fn):
    """Return a clear store-miss response if only an unknown model code was given."""
    code = (entities.get("model_number") or "").strip()
    if (
        not code
        or entities.get("part_type")
        or entities.get("appliance")
        or memory.get("symptoms")
        or is_code_verified_in_catalog(code)
        or get_parts_for_model_blocking(code)
        or get_model_page_info(code)
    ):
        return None
    return _build_unverified_model_response(code, entities, memory, save_turn_fn)


def _product_search_key(entities: dict) -> tuple:
    """Build a hashable fingerprint of the fields that actually drive a
    product search, so we can tell whether this turn is re-running the
    same failed search as the previous turn."""
    part_type = entities.get("part_type") or []
    if isinstance(part_type, str):
        part_type = [part_type]
    return (
        (entities.get("part_number") or "").strip().lower(),
        (entities.get("model_number") or "").strip().lower(),
        tuple(sorted(p.strip().lower() for p in part_type)),
    )


def _is_same_reply(a: str, b: str, threshold: float = 0.85) -> bool:
    """True when two bot replies are the same / nearly the same text."""
    import difflib

    def _n(t: str) -> str:
        return re.sub(
            r"[^a-z0-9]+", " ", re.sub(r"<[^>]+>", "", str(t or "")).lower()
        ).strip()

    na, nb = _n(a), _n(b)
    if not na or not nb:
        return False
    return na == nb or difflib.SequenceMatcher(None, na, nb).ratio() >= threshold


def _other_part_types(parts: list, exclude: list | None = None, limit: int = 5) -> list:
    """Other part types this model has in our catalog (excluding the one asked for)."""
    skip = {str(x).strip().lower() for x in (exclude or [])}
    out: list = []
    for p in parts or []:
        pt = clean_real_part_type(p.get("part_type"))
        if pt and pt.lower() not in skip and pt not in out:
            out.append(pt)
    return out[:limit]


def md_to_html(text: str) -> str:
    """Convert the AI's markdown-ish diagnosis text into safe HTML blocks."""
    raw = (text or "").strip()
    if not raw:
        return ""
    # The AI often sends everything on one line: split into real blocks
    raw = re.sub(r"(?<![-*•\s])\s+(\*\*[^*\n]+:\*\*)", r"\n\n\1", raw)
    raw = re.sub(r"(\*\*[^*\n]+:\*\*)[ \t]+(?=-\s)", r"\1\n", raw)
    raw = re.sub(r"[ \t]+-[ \t]+(?=\*\*)", "\n- ", raw)

    def inline(s: str) -> str:
        return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", _html.escape(s))

    out, para, in_list = [], [], False

    def flush_para():
        nonlocal para
        if para:
            out.append("<p>" + "<br>".join(para) + "</p>")
            para = []

    for line in raw.split("\n"):
        t = line.strip()
        m = re.match(r"^[-*•]\s+(.+)$", t)
        if m:
            flush_para()
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline(m.group(1))}</li>")
        elif not t:
            flush_para()
            if in_list:
                out.append("</ul>")
                in_list = False
        else:
            if in_list:
                out.append("</ul>")
                in_list = False
            para.append(inline(t))
    flush_para()
    if in_list:
        out.append("</ul>")
    return "".join(out)


def _summarize_part_coverage(
    raw_part_types, catalog_items: list | None, ai_items: list | None
) -> dict:
    """Summarize which requested part types matched in catalog, AI suggestions, or neither."""
    raw_list = (
        [raw_part_types]
        if isinstance(raw_part_types, str)
        else list(raw_part_types or [])
    )
    expanded = _expand_part_types(raw_list)
    requested: list[str] = []
    seen_req: set[str] = set()
    for pt in expanded:
        disp = clean_part_type_display(pt)
        key = disp.lower()
        if disp and key not in seen_req:
            seen_req.add(key)
            requested.append(disp)

    def _item_part_keys(item: dict) -> set[str]:
        keys: set[str] = set()
        raw_pts = item.get("matched_part_types")
        if isinstance(raw_pts, str):
            raw_pts = [raw_pts]
        candidates = list(raw_pts or [])
        if item.get("matched_part_type"):
            candidates.append(item.get("matched_part_type"))
        for c in candidates:
            if c:
                keys.add(str(c).strip().lower())
                keys.add(clean_part_type_display(str(c)).lower())
        return keys

    catalog_list = list(catalog_items or [])
    ai_list = list(ai_items or [])
    catalog_matched: set[str] = set()
    for item in catalog_list:
        catalog_matched.update(_item_part_keys(item))
    if len(requested) == 1 and catalog_list and not catalog_matched:
        catalog_matched.add(requested[0].lower())

    ai_matched: set[str] = set()
    for item in ai_list:
        ai_matched.update(_item_part_keys(item))
    if len(requested) == 1 and ai_list and not ai_matched and not catalog_matched:
        ai_matched.add(requested[0].lower())

    parts_found_in_catalog: list[str] = []
    parts_ai_suggested_only: list[str] = []
    parts_not_found: list[str] = []
    for pt in requested:
        k = pt.lower()
        if k in catalog_matched:
            parts_found_in_catalog.append(pt)
        elif k in ai_matched:
            parts_ai_suggested_only.append(pt)
        else:
            parts_not_found.append(pt)

    shown_parts: list[dict] = []
    for kind, items in (("catalog", catalog_list), ("ai_suggestion", ai_list)):
        for item in items:
            if len(shown_parts) >= 6:
                break
            shown_parts.append(
                {
                    "title": str(
                        item.get("title") or item.get("name") or item.get("sku") or ""
                    ).strip()[:90],
                    "sku": str(
                        item.get("sku") or item.get("part_number") or ""
                    ).strip(),
                    "matched_part_type": clean_part_type_display(
                        str(item.get("matched_part_type") or "")
                    ),
                    "kind": kind,
                }
            )

    return {
        "requested_parts": requested,
        "parts_found_in_catalog": parts_found_in_catalog,
        "parts_ai_suggested_only": parts_ai_suggested_only,
        "parts_not_found": parts_not_found,
        "shown_parts": shown_parts,
    }


def _build_search_outcome(
    catalog_items: list | None, ai_items: list | None, coverage: dict
) -> str:
    """Choose the search reply outcome label matching exact per-part coverage."""
    has_missing = bool(coverage.get("parts_not_found"))
    has_ai_only = bool(coverage.get("parts_ai_suggested_only"))
    if catalog_items:
        return "partial_products_found" if (has_missing or has_ai_only) else "products_found"
    if ai_items:
        return "partial_web_leads" if has_missing else "web_leads_only"
    return "nothing_found"


def _compose_with_retry(facts: dict, *, session_id: str | None) -> str:
    """Call compose_search_reply with one retry so replies stay AI-generated."""
    for _ in range(2):
        try:
            text = compose_search_reply(facts, session_id=session_id)
        except Exception as _cs_exc:
            logger.warning(f"compose_search_reply failed: {_cs_exc}")
            text = ""
        if text:
            return text
    return ""


def _reconcile_and_prune(
    entities: dict,
    products: list,
    ai_suggestions: list,
    how_to_fix: list | None = None,
) -> tuple[list, list, list]:
    """Build causes_grouped + final_products and drop AI suggestions rejected against the model."""
    products_list = list(products or [])
    ai_list = list(ai_suggestions or [])

    def _collect_distinct_pts(prods: list, ais: list) -> list[str]:
        pts: list[str] = []
        for p in prods:
            pt = p.get("matched_part_type") or (
                p.get("matched_part_types")[0] if p.get("matched_part_types") else ""
            )
            if pt and pt not in pts:
                pts.append(pt)
        for s in ais:
            pt = s.get("matched_part_type") or ""
            if pt and pt not in pts:
                pts.append(pt)
        if not pts and entities.get("part_type") and not entities.get("part_number"):
            fallback_pts = entities.get("part_type")
            pts.extend([fallback_pts] if isinstance(fallback_pts, str) else fallback_pts)
        return pts

    distinct_pts = _collect_distinct_pts(products_list, ai_list)
    causes_raw = [
        f"**{pt.title()}** — Replacement component for your appliance."
        for pt in distinct_pts
    ]
    causes_grouped = build_causes_with_products(
        causes_raw, products_list, ai_list, how_to_fix
    )
    final_products = build_final_recommendations(
        entities, products_list, ai_list, causes_grouped, how_to_fix
    )

    if entities.get("model_number") and ai_list:
        kept_skus = {
            _norm_sku(item.get("sku") or item.get("part_number"))
            for item in (products_list + final_products)
            if item.get("sku") or item.get("part_number")
        }
        kept_names = {
            str(item.get("title") or item.get("name") or "").strip().lower()
            for item in (products_list + final_products)
            if item.get("title") or item.get("name")
        }
        pruned_ai = [
            s
            for s in ai_list
            if (
                _norm_sku(s.get("part_number")) in kept_skus
                or str(s.get("name") or "").strip().lower() in kept_names
            )
        ]
        if len(pruned_ai) != len(ai_list):
            ai_list = pruned_ai
            if products_list or ai_list:
                distinct_pts = _collect_distinct_pts(products_list, ai_list)
                causes_raw = [
                    f"**{pt.title()}** — Replacement component for your appliance."
                    for pt in distinct_pts
                ]
                causes_grouped = build_causes_with_products(
                    causes_raw, products_list, ai_list, how_to_fix
                )
            else:
                causes_grouped = []

    return causes_grouped, final_products, ai_list


def _finalize_product_response(
    response_text: str,
    entities: dict,
    memory: dict | None,
    products: list,
    ai_suggestions: list,
    *,
    session_id: str | None,
    update_db: bool = True,
) -> tuple[list, list, list, str]:
    """Reconcile final cards, prune rejected AI suggestions, and refresh the reply from the true outcome."""
    raw_ai = list(ai_suggestions or [])
    causes_grouped, final_products, pruned_ai = _reconcile_and_prune(
        entities, products, raw_ai
    )
    updated_reply = refresh_reply_from_final(
        response_text,
        entities,
        memory,
        products,
        raw_ai,
        final_products,
        session_id=session_id,
        update_db=update_db,
    )
    return causes_grouped, final_products, pruned_ai, updated_reply


def _handle_other_model_parts(
    entities: dict,
    memory: dict,
    excluded_pts: list,
    *,
    session_id: str | None,
) -> tuple[list, list, list, str]:
    """Return other verified catalog parts for the model, excluding previously asked part types."""
    model_number = (entities.get("model_number") or "").strip()
    fetched = get_parts_for_model_blocking(model_number) if model_number else []
    excl_clean = [clean_part_type_display(str(x)).lower() for x in (excluded_pts or []) if x]

    def _matches_excluded(part: dict) -> bool:
        if not excl_clean:
            return False
        hay = " ".join(
            [
                str(part.get("part_type") or ""),
                str(part.get("title") or ""),
                " ".join(str(t) for t in (part.get("tags") or [])),
            ]
        ).lower()
        return any(
            re.search(rf"\b{re.escape(term)}\b", hay) is not None
            for term in excl_clean
        )

    other_raw = [dict(p) for p in fetched if not _matches_excluded(p)][:20]
    enriched = resolve_nla_substitutes(enrich_with_availability(other_raw)) if other_raw else []
    real_pts = [clean_real_part_type(p.get("part_type")) for p in enriched]
    has_real_categories = any(real_pts)
    for p, real_pt in zip(enriched, real_pts):
        if has_real_categories:
            pt = real_pt or "Other Compatible Parts"
            p["matched_part_type"] = pt
            p["matched_part_types"] = [pt]
        else:
            # Store has no real part categories (only Shopify labels like "Part With Model"):
            # leave ungrouped so the UI renders clean flat cards instead of fake section headers.
            p["matched_part_type"] = ""
            p["matched_part_types"] = []

    causes_grouped, final_products, _ = _reconcile_and_prune(entities, enriched, [])
    available_types = list(
        dict.fromkeys(
            str(p.get("matched_part_type") or "").strip()
            for p in final_products
            if p.get("matched_part_type")
        )
    )
    shown_summary = [
        {
            "title": str(p.get("title") or p.get("name") or p.get("sku") or "")[:90],
            "sku": str(p.get("sku") or p.get("part_number") or ""),
            "matched_part_type": str(p.get("matched_part_type") or ""),
            "kind": "catalog",
        }
        for p in final_products[:6]
    ]
    facts = {
        "outcome": "other_model_parts_found" if final_products else "no_other_model_parts",
        "brand": (entities.get("brand") or "").title(),
        "appliance": entities.get("appliance") or "",
        "model_number": model_number,
        "excluded_parts": [clean_part_type_display(str(x)) for x in (excluded_pts or []) if x],
        "available_part_types": available_types,
        "shown_parts": shown_summary,
        "catalog_match_count": len(final_products),
        "other_parts_for_model": [],
        "previous_reply": (session.get("last_reply_text") or "")[:300],
        "support_contact": "",
    }
    reply = _compose_with_retry(facts, session_id=session_id)
    if not reply:
        if final_products:
            reply = f"Here are the other compatible parts in our catalog for model <b>{model_number}</b>."
        else:
            reply = f"There are no other compatible parts in our catalog for model <b>{model_number}</b>."
    _remember_shown_parts(memory, enriched)
    return enriched, causes_grouped, final_products, reply


def _remember_shown_parts(memory: dict | None, items: list | None) -> None:
    """Keep a tiny summary of recently displayed parts in session memory."""
    if memory is None:
        return
    summary = []
    seen = set()
    for p in items or []:
        sku = str(p.get("sku") or p.get("part_number") or "").strip()
        if not sku or _norm_sku(sku) in seen:
            continue
        seen.add(_norm_sku(sku))
        summary.append(
            {
                "sku": sku,
                "title": str(p.get("title") or p.get("name") or "").strip()[:80],
                "vendor": str(p.get("vendor") or "").strip(),
            }
        )
        if len(summary) >= 5:
            break
    if summary:
        memory["last_shown_parts"] = summary
    else:
        memory.pop("last_shown_parts", None)


def run_product_search(
    entities: dict,
    *,
    session_id: str,
    selected_model: str,
    memory: dict | None = None,
    symptom_context: str = "",
    user_message: str = "",
):
    """Thin wrapper around execute_product_search that swaps in a clear
    'no results' message when there are zero products AND zero AI suggestions,
    and avoids repeating that exact same message verbatim if the user's next
    message re-triggers the identical failed search.

    Model→parts resolution now lives in a PROCESS-WIDE cache (algolia.py),
    not per-session memory. By the time this function runs, the moment the
    model_number was first verified (see verify_with_algolia() call site in
    chat()) should have already kicked off a background prefetch for it —
    so the call below usually just reads an already-warm cache. If that
    prefetch is still running, this blocks on the SAME fetch instead of
    duplicating it; if no prefetch ever ran for this model (e.g. a model
    number that arrived through some other path), it falls back to a plain
    blocking fetch. Either way the result is identical to before — only the
    typical wait time at this point changes."""

    # Safely grab user_message if not passed explicitly
    if not user_message:
        try:
            user_message = (request.json or {}).get("message", "").strip()
        except Exception:
            user_message = ""

    part_number = (entities.get("part_number") or "").strip()
    model_number = (entities.get("model_number") or "").strip()
    model_parts_cache = None
    if (
        part_number
        and model_number
        and (
            model_number.upper() == part_number.upper()
            or model_number.upper().startswith(part_number.upper()[:8])
        )
    ):
        model_number = ""
        entities["model_number"] = None

    selected_route = "PART" if part_number else ("MODEL" if model_number else "GENERAL")
    logger.info(
        f"Original identifier: {entities.get('raw_identifier') or part_number or model_number}\n"
        f"Verified field: {'part_number' if part_number else ('model_number' if model_number else 'none')}\n"
        f"Verified value: {part_number or model_number}\n"
        f"Normalized part number: {part_number or 'None'}\n"
        f"Final model_number: {model_number or 'None'}\n"
        f"Final part_number: {part_number or 'None'}\n"
        f"Selected route: {selected_route}"
    )

    model_parts_cache = None
    fetched = []
    if model_number and not part_number:
        fetched = get_parts_for_model_blocking(model_number)
        norm_key = _norm_sku(model_number)
        model_parts_cache = {model_number: fetched, norm_key: fetched}
        logger.info(
            f"run_product_search: using {len(fetched)} cached part(s) for "
            f"model={model_number} (norm_key={norm_key})"
        )

    products, response_text, ai_suggestions = execute_product_search(
        entities,
        session_id=session_id,
        selected_model=selected_model,
        symptom_context=symptom_context,
        model_parts_cache=model_parts_cache,
    )
    _remember_shown_parts(memory, products)
    if not products and not ai_suggestions:
        search_key = _product_search_key(entities)
        repeat = memory is not None and memory.get("last_no_results_key") == search_key
        times = 1
        if memory is not None:
            times = (memory.get("no_results_count", 0) + 1) if repeat else 1
            memory["last_no_results_key"] = search_key
            memory["no_results_count"] = times
        pts = entities.get("part_type") or []
        pts = [pts] if isinstance(pts, str) else pts
        _model_exists = bool(fetched) or bool(
            model_number
            and (get_model_brand(model_number) or get_model_appliance(model_number))
        )
        _model_missing = bool(model_number) and not _model_exists
        support_fact = (
            _support_contact_text()
            if (
                times >= 2
                and memory is not None
                and not memory.get("support_shown")
                and not _model_missing
            )
            else ""
        )

        # Resilient match for repeated input:
        user_norm = _norm_sku(user_message)
        model_norm = _norm_sku(model_number)
        is_repeat_input = repeat or bool(
            model_norm
            and user_norm
            and (user_norm == model_norm or model_norm in user_norm)
        )

        facts = {
            "outcome": "nothing_found",
            "user_message": user_message,
            "user_repeated_input": is_repeat_input,
            "brand": (entities.get("brand") or "").title(),
            "appliance": entities.get("appliance") or "",
            "model_number": model_number,
            "part_number": part_number,
            "part_wanted": ", ".join(clean_part_type_display(p) for p in pts),
            "model_found_in_catalog": bool(fetched),
            "model_exists_in_catalog": _model_exists if model_number else None,
            "other_parts_for_model": _other_part_types(fetched, exclude=pts),
            "times_nothing_found": times,
            "previous_reply": (session.get("last_reply_text") or "")[:300],
            "support_contact": support_fact,
        }
        ai_text = ""
        for _attempt in range(2):  # one retry, no hardcoded text
            try:
                ai_text = compose_search_reply(facts, session_id=session_id)
            except Exception as _cs_exc:
                logger.warning(f"compose_search_reply failed: {_cs_exc}")
                ai_text = ""
            if ai_text:
                break
        # --- anti-repeat guard -------------------------------------------
        # If the new reply is (nearly) the same as the last one, the user is
        # looping: escalate instead of repeating. First time = no support text;
        # support contact is only given once the same answer would repeat.
        _prev = str(session.get("last_reply_text") or "")
        if ai_text and _prev and _is_same_reply(ai_text, _prev):
            times = max(times, 2)
            if memory is not None:
                memory["no_results_count"] = times
            support_fact = (
                _support_contact_text()
                if (
                    memory is not None
                    and not memory.get("support_shown")
                    and not _model_missing
                )
                else ""
            )
            facts.update(
                {
                    "times_nothing_found": times,
                    "user_repeated_input": True,
                    "same_reply_as_before": True,
                    "support_contact": support_fact,
                }
            )
            try:
                _retry = compose_search_reply(facts, session_id=session_id)
            except Exception as _cs_exc:
                logger.warning(f"compose_search_reply retry failed: {_cs_exc}")
                _retry = ""
            if _retry and not _is_same_reply(_retry, _prev):
                ai_text = _retry
            elif not _model_missing:
                _p = facts.get("part_wanted") or "this part"
                _m = facts.get("model_number") or "that model"
                if support_fact:
                    ai_text = (
                        f"I still can't find a separate <b>{_p}</b> for <b>{_m}</b>. "
                        f"Our support team can help: {support_fact}."
                    )
                else:
                    ai_text = (
                        f"Still no separate <b>{_p}</b> for <b>{_m}</b>. "
                        "If you have a part number, send it and I'll check it, "
                        "or pick one of the other parts for this model."
                    )
        if ai_text:
            response_text = ai_text
            if _support_was_mentioned(ai_text, support_fact) and memory is not None:
                memory["support_shown"] = True
    else:
        if memory is not None:
            memory.pop("last_no_results_key", None)
            memory.pop("no_results_count", None)
        pts = entities.get("part_type") or []
        pts = [pts] if isinstance(pts, str) else pts
        coverage = _summarize_part_coverage(pts, products, ai_suggestions)
        outcome = _build_search_outcome(products, ai_suggestions, coverage)
        other_parts = _other_part_types(fetched, exclude=pts) if fetched else []
        facts = {
            "outcome": outcome,
            "brand": (entities.get("brand") or "").title(),
            "appliance": entities.get("appliance") or "",
            "model_number": model_number,
            "part_number": part_number,
            "part_wanted": ", ".join(coverage["requested_parts"]),
            "requested_parts": coverage["requested_parts"],
            "parts_found_in_catalog": coverage["parts_found_in_catalog"],
            "parts_ai_suggested_only": coverage["parts_ai_suggested_only"],
            "parts_not_found": coverage["parts_not_found"],
            "shown_parts": coverage["shown_parts"],
            "catalog_match_count": len(products),
            "ai_suggestion_count": len(ai_suggestions),
            "other_parts_for_model": other_parts,
            "previous_reply": (session.get("last_reply_text") or "")[:300],
            "support_contact": "",
        }
        ai_text = _compose_with_retry(facts, session_id=session_id)
        if ai_text:
            response_text = ai_text
    return products, response_text, ai_suggestions


def refresh_reply_from_final(
    response_text: str,
    entities: dict,
    memory: dict | None,
    products: list,
    ai_suggestions: list,
    final_products: list,
    *,
    session_id: str | None,
    update_db: bool = True,
) -> str:
    """The first reply is written BEFORE the AI web picks pass the relevance check.
    Re-write it from the FINAL cards whenever outcome or per-part coverage changes."""
    shown = [
        p
        for p in (final_products or [])
        if str(p.get("source") or "") != "reconciled_ai"
    ]
    shown_ai = [
        p
        for p in (final_products or [])
        if str(p.get("source") or "") == "reconciled_ai"
    ]
    pts = entities.get("part_type") or []
    pts = [pts] if isinstance(pts, str) else pts

    first_cov = _summarize_part_coverage(pts, products, ai_suggestions)
    first_outcome = _build_search_outcome(products, ai_suggestions, first_cov)
    final_cov = _summarize_part_coverage(pts, shown, shown_ai)
    outcome = _build_search_outcome(shown, shown_ai, final_cov)

    first_sig = (
        first_outcome,
        tuple(first_cov["parts_found_in_catalog"]),
        tuple(first_cov["parts_ai_suggested_only"]),
        tuple(first_cov["parts_not_found"]),
    )
    final_sig = (
        outcome,
        tuple(final_cov["parts_found_in_catalog"]),
        tuple(final_cov["parts_ai_suggested_only"]),
        tuple(final_cov["parts_not_found"]),
    )
    if final_sig == first_sig:
        return response_text

    model_number = (entities.get("model_number") or "").strip()
    part_number = (entities.get("part_number") or "").strip()
    times, support_fact = 1, ""
    if outcome == "nothing_found" and memory is not None:
        key = _product_search_key(entities)
        repeat = memory.get("last_no_results_key") == key
        times = (memory.get("no_results_count", 0) + 1) if repeat else 1
        memory["last_no_results_key"] = key
        memory["no_results_count"] = times
        if times >= 2 and not memory.get("support_shown"):
            support_fact = _support_contact_text()
    elif memory is not None:
        memory.pop("last_no_results_key", None)
        memory.pop("no_results_count", None)

    try:
        _model_parts = (
            get_parts_for_model_blocking(model_number) if model_number else []
        )
    except Exception:
        _model_parts = []
    model_known = bool(_model_parts)
    facts = {
        "outcome": outcome,
        "brand": (entities.get("brand") or "").title(),
        "appliance": entities.get("appliance") or "",
        "model_number": model_number,
        "part_number": part_number,
        "part_wanted": ", ".join(final_cov["requested_parts"]),
        "requested_parts": final_cov["requested_parts"],
        "parts_found_in_catalog": final_cov["parts_found_in_catalog"],
        "parts_ai_suggested_only": final_cov["parts_ai_suggested_only"],
        "parts_not_found": final_cov["parts_not_found"],
        "shown_parts": final_cov["shown_parts"],
        "catalog_match_count": len(shown),
        "ai_suggestion_count": len(shown_ai),
        "model_found_in_catalog": model_known,
        "model_exists_in_catalog": (
            (
                model_known
                or bool(
                    get_model_brand(model_number) or get_model_appliance(model_number)
                )
            )
            if model_number
            else None
        ),
        "other_parts_for_model": _other_part_types(_model_parts, exclude=pts),
        "times_nothing_found": times,
        "previous_reply": (session.get("last_reply_text") or "")[:300],
        "support_contact": support_fact,
    }
    text = _compose_with_retry(facts, session_id=session_id)
    if not text:
        return response_text
    if _support_was_mentioned(text, support_fact) and memory is not None:
        memory["support_shown"] = True
    if update_db:
        try:
            db.update_ai_message(session.get("last_message_id"), text)
        except Exception as exc:
            logger.warning(f"update_ai_message failed: {exc}")
    return text


# ===========================================================================
# CAUSES ↔ PRODUCTS GROUPING
# ===========================================================================
_CAUSE_TITLE_RE = re.compile(r"^\*\*(.+?)\*\*\s*[—\-:]*\s*(.*)$")


_PART_GUIDE_CACHE: dict = {}


def generate_part_guide(
    part_type: str, appliance: str = "", brand: str = "", model_number: str = ""
) -> tuple[str, list[str]]:
    """AI-generated, part-specific (description, steps). Nothing hardcoded.
    Cached per part type + appliance (or model when the appliance is unknown)."""
    part_type = (part_type or "").strip()
    if not part_type or is_generic_part_type(part_type):
        return "", []

    appliance = (appliance or "").strip()
    model_number = (model_number or "").strip()
    key = f"{part_type}|{appliance or model_number}".lower()
    if key in _PART_GUIDE_CACHE:
        return _PART_GUIDE_CACHE[key]

    context = f"Part type: {part_type}"
    if appliance:
        context += f"\nAppliance: {appliance}"
    if brand:
        context += f"\nBrand: {brand}"
    if model_number:
        context += f"\nModel: {model_number}"
    if not appliance:
        context += (
            "\nAppliance type: NOT KNOWN. Write a GENERIC guide for this part type only. "
            "Do not name or assume any appliance type (no refrigerator, washer, dryer, "
            'dishwasher, oven, etc.) and do not guess one; say "the appliance" instead. '
            "Only use steps that apply to this part type on any appliance."
        )

    system_prompt = (
        "You are a home-appliance repair technician. Give a homeowner a short, accurate "
        "inspect-and-fix guide for ONE part on ONE appliance.\n"
        "Rules:\n"
        "- Steps must be specific to this exact part and appliance. Nothing that would fit any part.\n"
        "- Write for the appliance given in the input ONLY. Never mention any other appliance type. "
        "If the appliance type is not known, write a generic guide and never name an appliance type.\n"
        "- Order: safety (only if relevant), then how to inspect and what failure looks like, "
        "then a simple test if one exists, then fix or replace.\n"
        "- 4 to 5 steps for a simple part. Up to 7 only if the job genuinely needs it.\n"
        "- Each step is one short sentence (about 25 words max) in plain words: what to do "
        "and what to look for.\n"
        "- Include only facts you are confident are true for this part. Do not invent "
        "specs, voltages, measurements, part numbers, brands or prices.\n"
        'Return JSON only: {"description": "one sentence on what the part does and how it '
        'usually fails", "steps": ["..."]}'
    )

    try:
        res = openai_client.chat.completions.create(
            model="gpt-4o-mini",
            temperature=0.2,
            max_tokens=600,
            timeout=20,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": context},
            ],
        )
        log_ai_usage(
            res,
            model="gpt-4o-mini",
            call_type="part_guide",
            prompt=context,
            response=res.choices[0].message.content or "",
        )
        data = json.loads(res.choices[0].message.content)
        desc = str(data.get("description", "")).strip()
        steps = [str(s).strip() for s in (data.get("steps") or []) if str(s).strip()]
        if desc and 3 <= len(steps) <= 10:
            _PART_GUIDE_CACHE[key] = (desc, steps)
            return desc, steps
    except Exception as e:
        logger.warning(f"generate_part_guide failed for '{part_type}': {e}")

    return "", []


def get_part_type_info(
    part_type: str, raw_desc: str = "", raw_steps: list = None
) -> tuple[str, list[str]]:
    """Cleans whatever description/steps the AI already produced for this cause.
    Nothing is hardcoded here. If steps are missing, the frontend requests them
    from /part-guide, which asks the AI for part-specific guidance."""
    pt = (part_type or "").strip()

    desc = (raw_desc or "").strip()
    if desc.lower() == pt.lower():  # cause text was only the title
        desc = ""

    if isinstance(raw_steps, list):
        steps = [str(st).strip() for st in raw_steps if str(st).strip()]
    elif isinstance(raw_steps, str):
        steps = [st.strip() for st in raw_steps.split("\n") if st.strip()]
    else:
        steps = []

    return desc, steps


def is_asking_how_to_test_parts(message: str, memory: dict) -> bool:
    """Detects if the user is asking how to test/inspect/figure out which candidate part is faulty."""
    msg = (message or "").lower().strip()
    if not msg:
        return False

    test_keywords = [
        "figure out",
        "which part",
        "how to test",
        "how can i test",
        "how do i test",
        "how to inspect",
        "how to check",
        "which one is faulty",
        "how to know which",
        "find out which",
        "how do i know",
        "test the",
        "check the",
        "which part is faulty",
    ]
    has_keyword = any(kw in msg for kw in test_keywords)
    if not has_keyword:
        return False

    entities = memory.get("entities", {})
    pts = entities.get("part_type") or memory.get("likely_parts") or []
    if isinstance(pts, str):
        pts = [pts]

    return len(pts) > 0


def generate_part_testing_guide(
    message: str,
    memory: dict,
    *,
    session_id: str | None = None,
    selected_model: str = "gpt-4o",
) -> str:
    """Generates clear step-by-step diagnostic instructions for testing each candidate part dynamically via AI."""
    entities = memory.get("entities", {})
    pts = (
        entities.get("part_type")
        or memory.get("likely_parts")
        or ["heating element", "control board"]
    )
    if isinstance(pts, str):
        pts = [pts]

    return generate_ai_part_testing_guide(
        memory,
        pts,
        session_id=session_id,
        model=selected_model,
        user_message=message,
    )


def detect_faulty_part_confirmation(message: str, memory: dict) -> tuple:
    """
    Detects when the user states which part is working and which part is faulty.
    Handles partial/single-word part names like 'seal' for 'door seal'.
    Returns (confirmed_faulty_part_type, working_part_type) or (None, None).
    """
    msg = (message or "").lower().strip()
    if not msg:
        return (None, None)

    entities = memory.get("entities", {})
    candidate_pts = entities.get("part_type") or memory.get("likely_parts") or []
    if isinstance(candidate_pts, str):
        candidate_pts = [candidate_pts]

    if not candidate_pts:
        return (None, None)

    working_words = [
        "working",
        "works",
        "fine",
        "good",
        "okay",
        "ok",
        "intact",
        "passed",
        "not broken",
        "not faulty",
    ]
    faulty_words = [
        "not working",
        "is not working",
        "isn't working",
        "isnt working",
        "broken",
        "faulty",
        "dead",
        "bad",
        "failed",
        "damaged",
        "replacement needed",
    ]

    working_parts = []
    faulty_parts = []

    def get_part_keywords(part_name: str) -> list[str]:
        pn = part_name.lower().strip()
        kw = [pn]
        generic = {
            "door",
            "part",
            "assembly",
            "unit",
            "main",
            "valve",
            "kit",
            "board",
            "water",
            "inlet",
        }
        words = [w for w in pn.split() if w not in generic and len(w) > 2]
        kw.extend(words)
        return list(dict.fromkeys(kw))

    for pt in candidate_pts:
        keywords = get_part_keywords(pt)
        matched_kw = None
        for kw in keywords:
            if kw in msg:
                matched_kw = kw
                break

        if matched_kw:
            pos = msg.find(matched_kw)
            snippet = msg[max(0, pos - 35) : min(len(msg), pos + len(matched_kw) + 35)]

            is_w = any(w in snippet for w in working_words)
            is_f = any(f in snippet for f in faulty_words)

            if is_f and not is_w:
                faulty_parts.append(pt)
            elif is_w and not is_f:
                working_parts.append(pt)

    # 1. If user explicitly named a faulty part
    if faulty_parts:
        faulty_p = faulty_parts[0]
        working_p = working_parts[0] if working_parts else None
        if working_p == faulty_p:
            working_p = None
        return (faulty_p, working_p)

    # 2. If user confirmed one part IS WORKING (e.g. "seal is working fine") and there are candidate parts,
    # then the OTHER candidate part MUST be the faulty one!
    if working_parts:
        working_p = working_parts[0]
        remaining = [
            p for p in candidate_pts if p.lower().strip() != working_p.lower().strip()
        ]
        if remaining:
            faulty_p = remaining[0]
            return (faulty_p, working_p)

    # 3. If in testing_guide stage and user mentioned a candidate part that wasn't marked as working
    if memory.get("stage") == "testing_guide":
        for pt in candidate_pts:
            keywords = get_part_keywords(pt)
            if pt not in working_parts and any(kw in msg for kw in keywords):
                return (pt, working_parts[0] if working_parts else None)

    return (None, None)


def _split_cause_text(cause_text: str) -> tuple[str, str]:
    """Split a cause string into (part_title, description)."""
    text = (cause_text or "").strip()
    m = _CAUSE_TITLE_RE.match(text)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    if " — " in text:
        parts = text.split(" — ", 1)
        return parts[0].strip(), parts[1].strip()
    if " - " in text:
        parts = text.split(" - ", 1)
        return parts[0].strip(), parts[1].strip()
    if ": " in text:
        parts = text.split(": ", 1)
        return parts[0].strip(), parts[1].strip()
    return text, text


def build_causes_with_products(
    causes_raw: list,
    products: list,
    ai_suggestions: list,
    how_to_fix: list | None = None,
) -> list:
    how_to_fix = how_to_fix or []
    grouped = []
    for i, cause_text in enumerate(causes_raw or []):
        title, description = _split_cause_text(cause_text)
        title_lower = title.lower()

        matched_products = [
            p
            for p in (products or [])
            if title_lower
            in [
                t.lower()
                for t in (
                    p.get("matched_part_types") or [p.get("matched_part_type", "")]
                )
            ]
        ]
        matched_ai = [
            s
            for s in (ai_suggestions or [])
            if (s.get("matched_part_type") or "").lower() == title_lower
        ]
        raw_steps = how_to_fix[i] if i < len(how_to_fix) else None
        final_desc, steps = get_part_type_info(title, description, raw_steps)

        grouped.append(
            {
                "part_type": title,
                "description": final_desc,
                "raw_cause": cause_text,
                "products": matched_products,
                "ai_suggestions": matched_ai,
                "steps": steps,
            }
        )
    return grouped


def generate_causes_ai_suggestions(
    entities: dict,
    causes_raw: list,
    likely_parts: list,
    *,
    session_id: str | None,
    message_id: int | None,
    selected_model: str,
    symptom_context: str = "",
    how_to_fix: list | None = None,
) -> tuple[list, list]:
    """Generic (web-search-only) AI suggestions per likely part, used when
    we have enough to diagnose likely causes but not yet enough (e.g. no
    model_number) to run a full Algolia catalog search. Keeps the AI
    Suggested tab populated with generic OEM part leads while the user
    finishes answering diagnostic questions, instead of sitting empty."""
    all_ai_suggestions: list = []
    for pt in likely_parts:
        pt_entities = {**entities, "part_type": pt}
        # products=[] → generate_ai_product_suggestions skips the catalog
        # ranking call (nothing to rank) and only runs the web-search branch.
        pt_suggestions = generate_ai_product_suggestions(
            pt_entities,
            [],
            session_id=session_id,
            message_id=message_id,
            selected_model=selected_model,
            symptom_context=symptom_context,
        )
        for s in pt_suggestions:
            s["matched_part_type"] = pt
        all_ai_suggestions.extend(pt_suggestions)

    causes_grouped = build_causes_with_products(
        causes_raw, [], all_ai_suggestions, how_to_fix
    )
    return all_ai_suggestions, causes_grouped


_COMPAT_Q_RE = re.compile(
    r"\b(compatible|compatibility|fit|fits|fitting|work with|works with|match|matches)\b",
    re.IGNORECASE,
)


def reset_if_appliance_changed(
    memory: dict, extracted: dict, user_message: str
) -> bool:
    """Appliance type changed (held 'refrigerator', user now says 'dryer') ->
    forget everything stored (model, brand, part#, part_type, pending question,
    symptoms...) and start over with the new appliance. Same appliance or nothing
    held -> do nothing and the flow continues. Mutates `memory` in place."""
    new_app = (extracted.get("appliance") or "").strip()
    old_app = ((memory.get("entities") or {}).get("appliance") or "").strip()
    # same normalization the model-subcate lookup uses: lowercase, first segment
    new_key = new_app.split("|")[0].strip().lower()
    old_key = old_app.split("|")[0].strip().lower()
    if not new_key or not old_key or new_key == old_key:
        return False
    # "does this dryer belt fit RO500?" is one question about both -> keep state
    if _COMPAT_Q_RE.search(user_message or ""):
        return False

    logger.info(f"Appliance changed '{old_app}' -> '{new_app}': resetting memory.")
    intent = memory.get("intent")
    memory.clear()
    memory.update(copy.deepcopy(DEFAULT_MEMORY))
    if intent:
        memory["intent"] = intent
    memory["entities"]["appliance"] = new_app
    return True


def reset_if_model_appliance_differs(
    memory: dict, extracted: dict, verified_codes: dict, user_message: str
) -> bool:
    """Reverse case: the user stated an appliance first ("i want dryer"), then
    gives a model number whose catalog appliance is different. The model is the
    newest input, so the held state belongs to the wrong appliance -> forget it
    and leave `appliance` blank; the normal derivation below then fills it from
    the new model's subcate (or leaves it blank if the catalog has none)."""
    new_model = ((verified_codes or {}).get("model_number") or "").strip()
    ents = memory.get("entities") or {}
    old_key = (ents.get("appliance") or "").split("|")[0].strip().lower()
    if not new_model or not old_key or new_model == (ents.get("model_number") or ""):
        return False
    if (extracted.get("appliance") or "").strip():  # stated this turn -> theirs wins
        return False
    if _COMPAT_Q_RE.search(user_message or ""):
        return False

    model_key = (get_model_appliance(new_model) or "").split("|")[0].strip().lower()
    if not model_key:
        return False  # catalog can't tell -> never wipe what the user told us
    if model_key == old_key:
        return False

    logger.info(
        f"Model {new_model} is '{model_key or 'unknown'}' but held appliance is "
        f"'{old_key}': resetting memory, appliance left blank."
    )
    intent = memory.get("intent")
    memory.clear()
    memory.update(copy.deepcopy(DEFAULT_MEMORY))
    if intent:
        memory["intent"] = intent
    memory["entities"]["appliance"] = None
    return True


def _apply_single_store_brand(memory: dict) -> None:
    """Pre-fill entities.brand when running on a single-brand store (e.g. sony, lenovo)."""
    if not isinstance(memory, dict):
        return
    store_brand = Config.get_store_brand()
    if not store_brand:
        return
    ents = memory.setdefault("entities", {})
    if not (ents.get("brand") or "").strip():
        ents["brand"] = store_brand
        memory["brand_from_store"] = store_brand
        status = memory.get("entity_status")
        if isinstance(status, dict):
            status["brand"] = "provided"


def _store_appliance_options() -> list[str]:
    """Dynamically extract store appliance/category options from its Shopify catalog."""
    if Config.has_active_shop():
        try:
            snap = get_store_catalog_snapshot()
        except Exception:
            snap = {}
        raw_cats = list((snap or {}).get("collections") or []) + list(
            (snap or {}).get("appliances") or []
        )
        cleaned: list[str] = []
        seen_low: set[str] = set()
        for c in raw_cats:
            val = str(c or "").strip()
            low = val.lower()
            if not val or low in ("part", "parts", "other", "all", "nla") or low in seen_low:
                continue
            seen_low.add(low)
            cleaned.append(val)
            if len(cleaned) >= 5:
                break
        if cleaned:
            cleaned.append("Other")
            return cleaned
    return list(NO_MODEL_APPLIANCE_OPTIONS)


def _match_store_category_in_message(user_message: str) -> str | None:
    """Match a dynamic store category/collection (e.g. 'Accessories', 'OLED TVs') in user text."""
    if not Config.has_active_shop():
        return None
    msg = re.sub(
        r"^(?:for|about|in|on|with|my|the|a|an)\s+",
        "",
        (user_message or "").strip(),
        flags=re.IGNORECASE,
    )
    msg_clean = re.sub(r"[^\w\s\-/]+", " ", msg).strip().lower()
    if not msg_clean or len(msg_clean) < 2:
        return None
    if re.search(r"\b(don'?t\s+know|not\s+sure|no\s+idea|unknown|other|skip)\b", msg_clean):
        return None
    try:
        snap = get_store_catalog_snapshot() or {}
    except Exception:
        return None
    raw_cats = list(snap.get("collections") or []) + list(snap.get("appliances") or [])
    for c in raw_cats:
        val = str(c or "").strip()
        low = val.lower()
        if not val or low in ("part", "parts", "other", "all", "nla"):
            continue
        if msg_clean == low or msg_clean.rstrip("s") == low.rstrip("s"):
            return val
    for c in raw_cats:
        val = str(c or "").strip()
        low = val.lower()
        if not val or low in ("part", "parts", "other", "all", "nla") or len(low) < 4:
            continue
        if re.search(rf"\b{re.escape(low)}\b", msg_clean):
            return val
    return None


def _check_store_category_dynamic(
    requested_app: str,
    user_message: str,
    *,
    symptom: str = "",
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> str:
    """Classify `requested_app` against the active store's Shopify collections +
    product title search + AI verification: returns 'appliance', 'part_only', or 'not_sold'."""
    raw = str(requested_app or "").split("|")[0].strip().lower()
    if not raw or not Config.has_active_shop():
        return "appliance"

    sym_norm = re.sub(r"\s+", " ", str(symptom or "").strip().lower())
    cache_key = f"{raw}|{sym_norm[:40]}"
    cached = get_cached_store_appliance(cache_key)
    if cached in ("appliance", "part_only", "not_sold"):
        return str(cached)

    snap = get_store_catalog_snapshot()
    store_collections = list(snap.get("collections") or [])
    snapshot_cats = list(snap.get("appliances") or []) + list(snap.get("part_types") or [])
    store_name = get_shop_display_name() or snap.get("store_name") or Config.get_active_shop_key()

    plan = plan_store_category_search(
        user_message,
        raw,
        store_name=store_name,
        store_collections=store_collections,
        snapshot_categories=snapshot_cats,
        session_id=session_id,
        model=model,
    )
    if plan.get("direct_match"):
        set_cached_store_appliance(cache_key, "appliance")
        return "appliance"

    search_terms = list(plan.get("search_terms") or [raw])
    hits = search_store_category_evidence(search_terms, limit=12)
    if hits is None:
        return "appliance"  # fail open on transient Shopify outage
    if not hits:
        set_cached_store_appliance(cache_key, "not_sold")
        return "not_sold"

    role = verify_store_category_match(
        user_message,
        raw,
        store_name=store_name,
        store_collections=store_collections,
        matched_products=hits,
        session_id=session_id,
        model=model,
    )
    set_cached_store_appliance(cache_key, role)
    return role


def reset_if_model_brand_differs(
    memory: dict, extracted: dict, verified_codes: dict, user_message: str
) -> bool:
    """Same-appliance case the two resets above miss: held LG refrigerator, user
    now gives a Whirlpool refrigerator model. The appliance matches, but the
    model belongs to a different brand, so the held brand/part_type/pending
    question describe the wrong product -> forget them and let the normal
    derivation below refill brand + appliance from the new model.

    Kept untouched when: no brand is held, the same model is re-sent, the user
    states a brand or appliance this turn, it is a 'does X fit Y?' question, or
    the new model's vendor matches the held brand."""
    new_model = ((verified_codes or {}).get("model_number") or "").strip()
    ents = memory.get("entities") or {}
    held_brand = (ents.get("brand") or "").strip().lower()
    if not new_model or not held_brand or new_model == (ents.get("model_number") or ""):
        return False
    if memory.get("brand_from_store"):
        return False
    if (extracted.get("brand") or "").strip() or (
        extracted.get("appliance") or ""
    ).strip():
        return False  # stated this turn -> theirs wins
    if _COMPAT_Q_RE.search(user_message or ""):
        return False

    vendor = (get_model_brand(new_model) or "").strip().lower()
    if not vendor:
        return False  # catalog has no vendor -> can't judge, leave state alone
    if vendor in held_brand or held_brand in vendor:  # "ge" vs "ge appliances"
        return False

    logger.info(
        f"Model {new_model} is brand '{vendor}' but held brand is "
        f"'{held_brand}': resetting memory, brand/appliance re-derived from model."
    )
    intent = memory.get("intent")
    memory.clear()
    memory.update(copy.deepcopy(DEFAULT_MEMORY))
    if intent:
        memory["intent"] = intent
    return True


def check_model_appliance_mismatch(
    memory: dict, verified_codes: dict, user_message: str
) -> dict | None:
    """Mid-chat model whose catalog appliance differs from the appliance held
    in the chat. First time: nothing in memory is changed, the model is parked
    in memory['model_mismatch_pending'] and a payload for the UI is returned.
    Same model sent again (or user states an appliance): returns None so the
    existing flow runs unchanged."""
    new_model = ((verified_codes or {}).get("model_number") or "").strip()
    if not new_model:
        return None
    ents = memory.get("entities") or {}
    held_key = _appliance_key(ents.get("appliance"))
    pending = memory.get("model_mismatch_pending") or {}

    mismatch = None
    if (
        held_key
        and _norm_sku(new_model) != _norm_sku(ents.get("model_number") or "")
        and not detect_appliance_mention(user_message or "")
        and not _COMPAT_Q_RE.search(user_message or "")
    ):
        model_key = _appliance_key(get_model_appliance(new_model))
        if model_key and model_key != held_key:
            mismatch = {
                "model": new_model,
                "model_appliance": model_key,
                "model_brand": get_model_brand(new_model) or "",
                "held_appliance": held_key,
                "held_problem": str(ents.get("symptom") or "").strip(),
            }

    if _norm_sku(pending.get("model") or "") == _norm_sku(new_model):
        memory.pop(
            "model_mismatch_pending", None
        )  # user confirmed/repeated model -> accept without asking a second time
        memory["identifier_switch_confirmed"] = True
        return None
    if not mismatch:
        memory.pop(
            "model_mismatch_pending", None
        )  # new model fits -> nothing to confirm
        return None
    memory["model_mismatch_pending"] = mismatch
    return mismatch


def reset_for_new_part_number(
    memory: dict, extracted: dict, verified_codes: dict, user_message: str
) -> bool:
    """A NEW part number arriving on its own (no model in the same message) is a
    context switch: forget the held appliance/brand/part_type/pending question
    and seed appliance + brand from the part's own catalog product (left blank
    if the catalog has none). Otherwise the previous conversation's appliance
    (e.g. a 'dryer' the user mentioned earlier) leaks into the new part's reply.

    Kept untouched when: the same part is re-sent, a model is given in the same
    message, the user states an appliance this turn, it is a 'does X fit Y?'
    question, or the held model is compatible with the new part."""
    new_part = ((verified_codes or {}).get("part_number") or "").strip()
    ents = memory.get("entities") or {}
    if not new_part or new_part == (ents.get("part_number") or ""):
        return False
    if (verified_codes or {}).get("model_number"):
        return False
    if (extracted.get("appliance") or "").strip():  # stated this turn -> theirs wins
        return False
    if _COMPAT_Q_RE.search(user_message or ""):
        return False

    held_model = (ents.get("model_number") or "").strip()
    if held_model:
        verdict = check_part_model_compatibility(new_part, held_model)
        if verdict["status"] == "compatible":
            return False

    info = get_part_page_info(new_part) or {}
    logger.info(
        f"New part {new_part}: resetting memory, seeding from part page "
        f"(appliance='{info.get('appliance') or ''}', brand='{info.get('vendor') or ''}')."
    )
    intent = memory.get("intent")
    memory.clear()
    memory.update(copy.deepcopy(DEFAULT_MEMORY))
    if intent:
        memory["intent"] = intent

    appliance = info.get("appliance") or None
    vendor = info.get("vendor") or None
    memory["entities"]["appliance"] = appliance
    memory["entities"]["brand"] = vendor
    # Same soft-value markers the model flow uses: a later model number (or a
    # user-stated appliance/brand) replaces these instead of being blocked by them.
    if appliance:
        memory["appliance_from_model"] = new_part
    if vendor:
        memory["brand_from_model"] = new_part
    return True


def check_identifier_switch(
    memory: dict, verified_codes: dict, user_message: str, is_label_scan: bool = False
) -> dict | None:
    """Newly entered model/part number that doesn't match what the chat holds
    (different appliance/brand, or part and model not compatible). Changes
    nothing: returns the facts for a confirm card, or None if no ask is needed."""
    if memory.pop("identifier_switch_confirmed", None):
        return None  # user already said yes / repeated it
    if is_label_scan or _COMPAT_Q_RE.search(user_message or ""):
        return None
    if (
        (memory.get("compat_check_part") and (verified_codes or {}).get("model_number"))
        or (memory.get("compat_check_model") and (verified_codes or {}).get("part_number"))
        or (
            memory.get("compat_pending_code")
            and (
                (verified_codes or {}).get("model_number")
                or (verified_codes or {}).get("part_number")
            )
        )
    ):
        return None  # completing a pending compatibility check from the previous turn
    new_part = ((verified_codes or {}).get("part_number") or "").strip()
    new_model = ((verified_codes or {}).get("model_number") or "").strip()
    if bool(new_part) == bool(new_model):  # nothing new, or both in one message
        return None
    ents = memory.get("entities") or {}
    held_part = (ents.get("part_number") or "").strip()
    held_model = (ents.get("model_number") or "").strip()
    if not (held_part or held_model):
        return None  # empty chat: nothing to lose

    if new_model:
        if _norm_sku(new_model) == _norm_sku(held_model):
            return None
        new_id, new_kind = new_model, "model"
        new_app = _appliance_key(get_model_appliance(new_model))
        new_brand = (get_model_brand(new_model) or "").strip().lower()
    else:
        if _norm_sku(new_part) == _norm_sku(held_part):
            return None
        new_id, new_kind = new_part, "part"
        _ninfo = get_part_page_info(new_part) or {}
        new_app = _appliance_key(_ninfo.get("appliance"))
        new_brand = (_ninfo.get("vendor") or "").strip().lower()

    if held_model:
        held_id, held_kind = held_model, "model"
        held_app = _appliance_key(ents.get("appliance")) or _appliance_key(
            get_model_appliance(held_model)
        )
        held_brand = (
            ents.get("brand") or get_model_brand(held_model) or ""
        ).strip().lower()
    else:
        held_id, held_kind = held_part, "part"
        held_app = _appliance_key(ents.get("appliance"))
        held_brand = (ents.get("brand") or "").strip().lower()
        if not (held_app and held_brand):
            _hinfo = get_part_page_info(held_part) or {}
            held_app = held_app or _appliance_key(_hinfo.get("appliance"))
            held_brand = held_brand or (_hinfo.get("vendor") or "").strip().lower()

    if new_part and held_model:
        changed = check_part_model_compatibility(new_part, held_model)["status"] != "compatible"
    elif new_model and held_part and not held_model:
        changed = check_part_model_compatibility(held_part, new_model)["status"] != "compatible"
    else:
        changed = bool(new_app and held_app and new_app != held_app) or bool(
            new_brand and held_brand and new_brand != held_brand
        )
    if not changed:
        return None
    return {
        "held_kind": held_kind,
        "held_id": held_id,
        "held_appliance": held_app,
        "held_brand": held_brand,
        "new_kind": new_kind,
        "new_id": new_id,
        "new_appliance": new_app,
        "new_brand": new_brand,
    }



def resolve_identifier_conflict(
    memory: dict, verified_codes: dict, user_message: str
) -> bool:
    """A new part# arrives while a model# is held (or vice versa) and the two
    don't belong together per the catalog -> newest identifier wins, stale
    state is cleared. Returns True if a switch was applied."""
    ents = memory.setdefault("entities", {})
    new_part = verified_codes.get("part_number")
    new_model = verified_codes.get("model_number")
    old_part = ents.get("part_number")
    old_model = ents.get("model_number")

    if new_model and old_part and not new_part and new_model != old_model:
        part, model, stale_field = old_part, new_model, "part_number"
    elif new_part and old_model and not new_model and new_part != old_part:
        part, model, stale_field = new_part, old_model, "model_number"
    else:
        return False

    # "does X fit Y?" or completing a pending compatibility check -> keep BOTH
    if _COMPAT_Q_RE.search(user_message or "") or (
        (memory.get("compat_check_part") and (verified_codes or {}).get("model_number"))
        or (memory.get("compat_check_model") and (verified_codes or {}).get("part_number"))
    ):
        return False

    verdict = check_part_model_compatibility(part, model)
    if verdict["status"] == "compatible":
        return False

    logger.info(
        f"Identifier switch: dropping stale {stale_field} ({ents.get(stale_field)}) "
        f"- {part} vs {model} -> {verdict['status']}"
    )
    ents[stale_field] = None
    ents["part_type"] = []
    if memory.get("brand_from_model"):
        ents["brand"] = None
        memory.pop("brand_from_model", None)
    if stale_field == "model_number" and memory.get("appliance_from_model"):
        ents["appliance"] = None
        memory.pop("appliance_from_model", None)
    for k in (
        "last_no_results_key",
        "awaiting_field",
        "pending_question",
        "pending_options",
    ):
        memory.pop(k, None)
    memory["pending_options"] = []
    return True


# ===========================================================================
# MAIN CHAT ROUTE
# ===========================================================================


def apply_compat_verdict(memory, entities, products, response_text, ai_suggestions):
    """
    "Will part X fit model Y?" -> clear Yes/No decided from the catalog
    (model's parts field / part's models field), worded from the PART's own
    record (not the model's brand), and only that part is shown as a card.
    """
    p_num = entities.get("part_number")
    m_num = entities.get("model_number")
    if not (memory.get("is_compatibility_question") and p_num and m_num):
        return products, response_text, ai_suggestions
    memory["is_compatibility_question"] = False  # consumed

    v = check_part_model_compatibility(p_num, m_num)
    status = v.get("status")
    part_found = bool(v.get("part_found"))
    title = v.get("part_title") or ""
    part_vendor = v.get("part_vendor") or ""
    part_label = f"**{p_num}**" + (f" ({title})" if title else "")
    next_step = (
        f" If you tell me what you're trying to fix, I can show you parts "
        f"that do fit model **{m_num}**."
    )

    if status == "compatible":
        text = f"Yes — part {part_label} is compatible with model **{m_num}**."
    elif status == "not_compatible":
        text = (
            f"No — part {part_label} is not compatible with model **{m_num}**; "
            f"it isn't in that model's parts list."
        )
        if not part_found:
            text += (
                " I also couldn't find that part number in our catalog, "
                "so please double-check it."
            )
        text += next_step
    else:
        text = (
            f"No — I couldn't verify that part {part_label} fits model "
            f"**{m_num}**, so I wouldn't order it for that model." + next_step
        )

    try:
        model_vendor = (get_model_brand(m_num) or "").strip()
    except Exception:
        model_vendor = ""
    if part_vendor and model_vendor and part_vendor.lower() != model_vendor.lower():
        text += (
            f" Note: this is a {part_vendor} part, but model {m_num} "
            f"is a {model_vendor}."
        )

    key = _norm_sku(p_num)
    only_part = [p for p in (products or []) if _norm_sku(p.get("sku")) == key]
    return only_part, text, []


# ===========================================================================
# SEPARATE COMPATIBILITY FLOW  ("Will part X fit model Y?")
# ===========================================================================
# Runs ONLY when the AI intent call flags the message as a compatibility
# question (is_compatibility_question). It never runs product search or AI
# product suggestions - it just answers Yes/No from the catalog and returns.
# Everything else (troubleshooting / product_search / order) is untouched.
#
# Decision rule (same ground truth as check_part_model_compatibility):
#   part is in the model page's 'parts' field (or the part's 'models' field)
#   -> Yes. Otherwise -> No, and the part is NOT stored in session memory.
COMPAT_SHOW_PART_ON_NO = False  # True = still show that one part's card on a "No"


def _compat_part_cards(part_hits: list) -> list:
    """Only the asked-about part (exact SKU hits, de-duplicated), with stock."""
    seen, cards = set(), []
    for h in part_hits or []:
        pid = h.get("objectID") or h.get("handle")
        if pid in seen:
            continue
        seen.add(pid)
        cards.append(dict(h))
    return resolve_nla_substitutes(enrich_with_availability(cards)) if cards else []


def _seed_brand_appliance_from_part(memory: dict, part: str, model: str) -> None:
    """Compatibility check: brand = vendor of the PART's catalog product and
    appliance = its subcate; the model number itself is kept as is. If the part
    has no catalog page (or no vendor/subcate), that field falls back to the
    model's own value. Soft values like the model seed: a value the user already
    stated is never overwritten. The *_from_model markers hold the model number,
    so the normal flow does not re-derive them from the model on the next turn."""
    ents = memory.setdefault("entities", {})
    info = get_part_page_info(part) or {}
    vendor = (info.get("vendor") or "").strip()
    appliance = (info.get("appliance") or "").strip()
    if not vendor:
        try:
            vendor = (get_model_brand(model) or "").strip()
        except Exception:
            vendor = ""
    if not appliance:
        try:
            appliance = (get_model_appliance(model) or "").strip()
        except Exception:
            appliance = ""
    if vendor and (not ents.get("brand") or memory.get("brand_from_model")):
        ents["brand"] = vendor
        memory["brand_from_model"] = model
    if appliance and (not ents.get("appliance") or memory.get("appliance_from_model")):
        ents["appliance"] = appliance
        memory["appliance_from_model"] = model
    status = memory.get("entity_status")
    if isinstance(status, dict):
        for k in ("brand", "appliance", "model_number"):
            if ents.get(k):
                status[k] = "provided"


def _apply_stated_brand_appliance(memory: dict, extracted: dict | None) -> None:
    """Brand/appliance the user stated in THIS message (already sanitised in step 4)
    win over anything derived from the part or model page."""
    ents = memory.setdefault("entities", {})
    brand = ((extracted or {}).get("brand") or "").strip()
    appliance = ((extracted or {}).get("appliance") or "").strip()
    if brand:
        ents["brand"] = brand
        memory.pop("brand_from_model", None)
    if appliance:
        ents["appliance"] = appliance
        memory.pop("appliance_from_model", None)
    status = memory.get("entity_status")
    if isinstance(status, dict):
        for k in ("brand", "appliance"):
            if ents.get(k):
                status[k] = "provided"



def _seed_brand_appliance_from_model(memory: dict, model: str) -> None:
    """Same as the existing flow when a model number arrives: brand = vendor of
    the model's catalog page, appliance = its subcate. Soft values (marked
    *_from_model) so a later user-stated brand/appliance replaces them, and a
    value the user already stated is never overwritten."""
    ents = memory.setdefault("entities", {})
    try:
        vendor = (get_model_brand(model) or "").strip()
    except Exception:
        vendor = ""
    try:
        appliance = (get_model_appliance(model) or "").strip()
    except Exception:
        appliance = ""
    if vendor and (not ents.get("brand") or memory.get("brand_from_model")):
        ents["brand"] = vendor
        memory["brand_from_model"] = model
    if appliance and (not ents.get("appliance") or memory.get("appliance_from_model")):
        ents["appliance"] = appliance
        memory["appliance_from_model"] = model
    status = memory.get("entity_status")
    if isinstance(status, dict):
        for k in ("brand", "appliance", "model_number"):
            if ents.get(k):
                status[k] = "provided"


def run_compatibility_flow(
    memory: dict,
    verified_codes: dict,
    extracted: dict | None = None,
    *,
    user_message: str = "",
    session_id: str | None = None,
) -> dict | None:
    """Returns {"text", "products", "final_products", "entities", "stage"} or
    None when the message asks to search for a part type rather than verify fit.
    Uses AI-written responses grounded in verified catalog compatibility facts."""
    ents = memory.setdefault("entities", {})
    explicit_part = (
        (verified_codes or {}).get("part_number") or ents.get("part_number") or ""
    ).strip()
    model = (
        (verified_codes or {}).get("model_number") or ents.get("model_number") or ""
    ).strip()
    shown_parts = list(memory.get("last_shown_parts") or [])
    ext_pts = (extracted or {}).get("part_type") or []
    if isinstance(ext_pts, str):
        ext_pts = [ext_pts]
    # Ignore generic placeholder words ("part", "this part") extracted by mistake
    ext_pts = [
        p for p in ext_pts if str(p).strip().lower() not in ("", "part", "parts", "this part")
    ]

    # If the user asked for a specific part type (e.g. "which filter fits RK220?")
    # without naming a part number or referring to already-shown parts -> search flow.
    if not explicit_part and ext_pts:
        return None

    from_shown = False
    part = explicit_part
    if not part and shown_parts:
        part = str(shown_parts[0].get("sku") or "").strip()
        from_shown = bool(part)

    memory["is_compatibility_question"] = (
        False  # consumed; legacy path must not re-fire
    )

    # --- neither part nor shown cards ------------------------------------------
    if not part:
        memory["intent"] = "product_search"
        track_pending_question(memory, [])
        if model:
            _model_verified = bool(
                is_code_verified_in_catalog(model) or get_model_page_info(model)
            )
            if not _model_verified:
                _part_hits_chk = [
                    h
                    for h in search_by_part_number(model)
                    if _norm_sku(h.get("sku")) == _norm_sku(model)
                ]
                if _part_hits_chk:
                    part = model
                    model = ""
                    ents["model_number"] = None
            if model and not _model_verified:
                ents["model_number"] = None
                memory["stage"] = "intake"
                memory["compat_pending_code"] = model
                text = compatibility_reply(
                    user_message or f"is {model} compatible",
                    "unverified_code",
                    {"code": model},
                    session_id=session_id,
                    fallback=(
                        f"I couldn't confirm whether **{model}** is a model or part number "
                        "in our catalog yet. Could you share your appliance model number "
                        f"(if **{model}** is the part), or the part number/name to check?"
                    ),
                )
                return {
                    "text": text,
                    "products": [],
                    "final_products": [],
                    "entities": ents,
                    "stage": "intake",
                }
        if model and not part:
            ents["model_number"] = model
            _seed_brand_appliance_from_model(memory, model)
            _apply_stated_brand_appliance(memory, extracted)
            prefetch_parts_for_model(model)
            memory["stage"] = "intake"
            memory["compat_check_model"] = model
            text = compatibility_reply(
                user_message or f"is this compatible with {model}",
                "need_part",
                {
                    "model_number": model,
                    "model_brand": ents.get("brand") or "",
                    "model_appliance": ents.get("appliance") or "",
                },
                session_id=session_id,
                fallback=(
                    f"I have your model **{model}** — which part number or part name "
                    "would you like me to check for compatibility?"
                ),
            )
            return {
                "text": text,
                "products": [],
                "final_products": [],
                "entities": ents,
                "stage": "intake",
            }
        if not part:
            text = compatibility_reply(
                user_message or "is this compatible",
                "need_part_or_model",
                {"model_number": None},
                session_id=session_id,
                fallback=(
                    "Please share the part number (or part name) and your appliance "
                    "model number so I can check compatibility."
                ),
            )
            return {
                "text": text,
                "products": [],
                "final_products": [],
                "entities": ents,
                "stage": memory.get("stage", "intake"),
            }

    memory["intent"] = "product_search"

    # --- part only: identify it, ask for the model -----------------------------
    if part and not model:
        hits = [
            h
            for h in search_by_part_number(part)
            if _norm_sku(h.get("sku")) == _norm_sku(part)
        ]
        if not hits:
            _held = (ents.get("part_number") or "").strip()
            if not _held or _norm_sku(_held) == _norm_sku(part):
                ents["part_number"] = None
            memory["stage"] = "intake"
            track_pending_question(memory, [])
            text = compatibility_reply(
                user_message or f"is {part} compatible",
                "part_not_found",
                {"part_number": part},
                session_id=session_id,
                fallback=(
                    f"I couldn't find part **{part}** in our catalog. "
                    f"Could you double-check the part number?"
                ),
            )
            return {
                "text": text,
                "products": [],
                "final_products": [],
                "entities": ents,
                "stage": "intake",
            }
        h = hits[0]
        ents["part_number"] = part
        fill_part_type_from_part(memory)
        memory["stage"] = "intake"
        memory["compat_check_part"] = part
        track_pending_question(memory, [])
        text = compatibility_reply(
            user_message or f"is {part} compatible with my model",
            "need_model",
            {
                "part_number": part,
                "part_title": h.get("title") or "",
                "part_vendor": h.get("vendor") or "",
                "shown_parts": shown_parts if from_shown else [],
            },
            session_id=session_id,
            fallback=(
                f"I found **{part}** ({h.get('title') or 'part'}). "
                "What is your appliance model number so I can check compatibility?"
            ),
        )
        return {
            "text": text,
            "products": [],
            "final_products": [],
            "entities": ents,
            "stage": "intake",
        }

    # --- both part(s) and model: verify in catalog and let AI reply ------------
    check_skus = (
        [str(sp.get("sku")).strip() for sp in shown_parts[:3] if sp.get("sku")]
        if from_shown
        else [part]
    )
    verdicts = [check_part_model_compatibility(sku, model) for sku in check_skus]
    compat_hits: list = []
    compat_parts_info: list = []
    for sku, ver in zip(check_skus, verdicts):
        if ver.get("status") == "compatible":
            compat_hits.extend(ver.get("part_hits") or [])
            compat_parts_info.append(
                {
                    "sku": sku,
                    "title": ver.get("part_title") or "",
                    "vendor": ver.get("part_vendor") or "",
                }
            )

    v = verdicts[0]
    status = "compatible" if compat_parts_info else v.get("status")
    part_found = bool(v.get("part_found"))
    title = v.get("part_title") or ""
    part_vendor = v.get("part_vendor") or ""
    try:
        model_vendor = (get_model_brand(model) or "").strip()
    except Exception:
        model_vendor = ""
    brand_note = ""
    if (
        v.get("source") != "model_parts_field"
        and part_vendor
        and model_vendor
        and part_vendor.lower() != model_vendor.lower()
    ):
        brand_note = f"Note: this is a {part_vendor} part, while model {model} is {model_vendor}."

    if status == "compatible":
        if not from_shown:
            ents["part_number"] = part
        ents["model_number"] = model
        _seed_brand_appliance_from_part(memory, part, model)
        _apply_stated_brand_appliance(memory, extracted)
        if not from_shown:
            fill_part_type_from_part(memory)
        memory["stage"] = "show_products"
        cards = _compat_part_cards(compat_hits or v.get("part_hits"))
        _remember_shown_parts(memory, cards)
        track_pending_question(memory, [])
        text = compatibility_reply(
            user_message or f"is {part} compatible with {model}",
            "compatible",
            {
                "part_number": part,
                "part_title": title,
                "part_vendor": part_vendor,
                "model_number": model,
                "model_vendor": model_vendor,
                "brand_note": brand_note,
                "shown_parts": compat_parts_info if from_shown else [],
                "cards_shown": bool(cards),
            },
            session_id=session_id,
            fallback=(
                f"Yes — part **{part}** ({title}) is compatible with model **{model}**."
                if title
                else f"Yes — part **{part}** is compatible with model **{model}**."
            ),
        )
        return {
            "text": text,
            "products": cards,
            "final_products": build_final_recommendations(ents, cards, [], []),
            "entities": ents,
            "stage": "show_products",
        }

    # NOT compatible (or could not be verified): do NOT keep the part.
    ents["part_number"] = None
    ents["part_type"] = []
    ents["model_number"] = model
    _seed_brand_appliance_from_model(
        memory, model
    )  # brand + appliance, like the normal flow
    _apply_stated_brand_appliance(memory, extracted)  # what the user said wins
    memory["stage"] = "intake"
    for k in ("last_products", "last_shown_parts", "last_ai_suggestions", "last_no_results_key"):
        memory.pop(k, None)
    track_pending_question(memory, [])  # next reply is read as "which part?"

    outcome = "not_compatible" if status == "not_compatible" else "unknown"
    text = compatibility_reply(
        user_message or f"is {part} compatible with {model}",
        outcome,
        {
            "part_number": part,
            "part_title": title,
            "part_vendor": part_vendor,
            "part_found": part_found,
            "model_number": model,
            "model_vendor": model_vendor,
            "brand_note": brand_note,
        },
        session_id=session_id,
        fallback=(
            f"No — part **{part}** is not compatible with model **{model}**. Tell me which part you need for **{model}** and I'll find compatible options."
            if outcome == "not_compatible"
            else f"I couldn't verify whether part **{part}** fits model **{model}**, so I wouldn't order it without confirming. Tell me which part you're looking for and I'll check options for **{model}**."
        ),
    )
    cards = _compat_part_cards(v.get("part_hits")) if COMPAT_SHOW_PART_ON_NO else []
    return {
        "text": text,
        "products": cards,
        "final_products": [],
        "entities": ents,
        "stage": "intake",
    }


def fill_part_type_from_part(memory: dict) -> None:
    """Part number known -> detect its part type (catalog first, AI second) and store
    it in entities['part_type'], so asking for a different part triggers the normal
    context switch. A part type the user stated is never overwritten."""
    ents = memory.get("entities") or {}
    pn = (ents.get("part_number") or "").strip()
    if not pn:
        return
    marker = memory.get("part_type_from_part")
    if ents.get("part_type") and (not marker or _norm_sku(marker) == _norm_sku(pn)):
        return  # user-stated type, or already derived for this part
    info = get_part_page_info(pn) or {}
    pt = (info.get("part_type") or "").strip()
    if not pt:
        pt = detect_part_type_ai(
            pn,
            brand=ents.get("brand") or info.get("vendor") or "",
            appliance=ents.get("appliance") or info.get("appliance") or "",
        )
    if pt:
        ents["part_type"] = [pt]
        memory["part_type_from_part"] = pn



def _appliance_key(value: str | None) -> str:
    """'Refrigerator' / 'refrigerator|fridge' / 'my fridge' -> canonical key."""
    raw = (value or "").split("|")[0].strip().lower()
    return detect_appliance_mention(raw) or raw


def _parse_scanned_label(user_message: str) -> dict:
    """Pull brand / appliance / model out of the auto-sent scan message built by
    buildScannedLabelMessage() in index.html. Missing brand/appliance are filled
    from the model's catalog product (vendor / subcate)."""
    m = re.search(
        r"model number is\s+(\S+?)\.?$|model number\s+(\S+?)\.?$", user_message, re.I
    )
    model = ((m.group(1) or m.group(2)) if m else "") or ""
    brand = validate_brand(user_message) or ""
    if not brand:
        bm = re.search(r"brand is\s+(.+?)(?:\s+and\b|\.$)", user_message, re.I)
        brand = bm.group(1).strip() if bm else ""
    appliance = detect_appliance_mention(user_message) or ""
    if model:
        brand = brand or (get_model_brand(model) or "")
        appliance = appliance or (get_model_appliance(model) or "")
    return {
        "brand": brand.strip(),
        "appliance": _appliance_key(appliance),
        "model_number": model.strip(),
    }


def _scan_matches_prior_context(memory: dict, scanned: dict) -> bool:
    """True when the conversation before a mid-chat label scan was about the SAME
    appliance (and brand, when both are known) and holds something reusable
    (symptoms / part type / part number). Then the scan just supplies the model
    and we answer from that context instead of re-asking common problems."""
    ents = memory.get("entities") or {}
    has_reusable = bool(
        memory.get("symptoms") or ents.get("part_type") or ents.get("part_number")
    )
    if not has_reusable or not scanned.get("model_number"):
        return False
    old_app = _appliance_key(ents.get("appliance"))
    if not old_app or not scanned.get("appliance") or old_app != scanned["appliance"]:
        return False
    old_brand = (ents.get("brand") or "").strip().lower()
    new_brand = (scanned.get("brand") or "").strip().lower()
    if (
        old_brand
        and new_brand
        and old_brand not in new_brand
        and new_brand not in old_brand
    ):
        return False
    return True


def _chat_core():
    shop_err = _require_active_shop()
    if shop_err:
        return shop_err

    user_message: str = (request.json or {}).get("message", "").strip()
    selected_model: str = (request.json or {}).get(
        "model", "gpt-4o"
    ).strip() or "gpt-4o"
    if not user_message:
        return jsonify({"error": "Empty message."}), 400

    # -----------------------------------------------------------------------
    # 0. Grab (or create) session ID and ensure a DB row exists
    # -----------------------------------------------------------------------
    session_id: str = session.get("session_id") or str(uuid.uuid4())
    session["session_id"] = session_id
    try:
        db.ensure_session(session_id)
    except Exception as _db_exc:
        logger.warning(f"DB ensure_session failed: {_db_exc}")

    # -----------------------------------------------------------------------
    # 1. Load session memory
    # -----------------------------------------------------------------------
    memory: dict = session.get("memory") or copy.deepcopy(DEFAULT_MEMORY)
    _apply_single_store_brand(memory)
    _page_ctx_turn = False  # True only on the turn that carried query-param values
    # 1a. Page context from the website (part / model / brand / appliance).
    _pc = (request.json or {}).get("page_context")
    if isinstance(_pc, dict) and _pc:
        _pc_norm = _normalize_page_context_with_shopify(parse_page_context(_pc))
        memory = apply_page_context(memory, _pc_norm)
        session["memory"] = memory
        _page_ctx_turn = True
        fill_part_type_from_part(memory)
        _pc_model = memory["entities"].get("model_number")
        if _pc_model:
            prefetch_parts_for_model(_pc_model)

    # -----------------------------------------------------------------------
    # 1b. Label-scan re-identification.
    #     The frontend auto-sends a "I scanned the label..." message after a
    #     photo upload. Treat that as a fresh device identification and drop
    #     any part_type left over from earlier in this session — otherwise
    #     the 3c short-circuit below silently reuses the stale part_type and
    #     jumps straight to product results instead of asking the user again.
    #     Exception: if the earlier conversation was about the same appliance
    #     (and brand), its symptoms / part_type are kept and reused.
    # -----------------------------------------------------------------------
    _is_label_scan_message = bool(
        re.match(r"^\s*i scanned the label\b", user_message, re.IGNORECASE)
    )
    _scanned = _parse_scanned_label(user_message) if _is_label_scan_message else {}
    if _is_label_scan_message and _scan_matches_prior_context(memory, _scanned):
        # Mid-chat scan of the SAME appliance the user was already discussing:
        # keep symptoms / part_type / causes and just plug in the scanned
        # identity. Pre-seeding model_number here means the model-change resets
        # and detect_context_switch below see "same model" and leave the
        # context alone, so the normal flow answers (products / diagnosis)
        # instead of asking the common-problems question again.
        logger.info(
            f"Label scan matches prior context ({_scanned}) — reusing "
            f"symptoms={memory.get('symptoms')} part_type={memory['entities'].get('part_type')}."
        )
        _ents = memory["entities"]
        _ents["model_number"] = _scanned["model_number"]
        if _scanned.get("brand"):
            _ents["brand"] = _scanned["brand"]
        memory.pop("brand_from_model", None)
        memory.pop("appliance_from_model", None)
        memory["pending_context_switch"] = None
        memory["pending_options"] = []
        memory["pending_question"] = None
        memory["awaiting_field"] = None
        memory.pop("last_no_results_key", None)
        if not memory.get("intent") or memory.get("intent") == "fallback":
            memory["intent"] = "troubleshooting"
        clear_model_number_unavailable(memory)
    elif _is_label_scan_message:
        logger.info("Label scan detected — initiating AI troubleshooting scan flow.")
        memory["entities"] = copy.deepcopy(DEFAULT_MEMORY["entities"])
        memory["pending_context_switch"] = None
        memory["symptoms"] = []
        memory["causes"] = []
        memory["intent"] = "troubleshooting"
        memory["stage"] = "diagnose"
        clear_model_number_unavailable(memory)  # a scanned label replaces "no model"

    # -----------------------------------------------------------------------
    # Helper: persist a completed turn to DB
    # -----------------------------------------------------------------------
    def _save_turn(
        ai_response_text: str,
        intent: str,
        products: list,
        ai_suggestions: list,
        suggestions: list | None = None,
    ) -> int:
        """Save message + products. Returns message_id (0 on failure)."""
        combined_products = []
        for p in products or []:
            combined_products.append(
                {
                    "source": "shopify",
                    "product_id": p.get("objectID") or p.get("id"),
                    "title": p.get("title"),
                    "sku": p.get("sku"),
                    "price": str(p.get("price", "")),
                    "vendor": p.get("vendor"),
                    "image": p.get("image"),
                    "availability": p.get("availability") or {},
                    "variant_id": p.get("variant_id"),
                    "handle": p.get("handle"),
                    "product_type": p.get("product_type"),
                    "is_nla": p.get("is_nla", False),
                    "substitute_for": p.get("substitute_for"),
                }
            )
        for s in ai_suggestions or []:
            full = s.get("full_product") or {}
            combined_products.append(
                {
                    "source": s.get("source", "ai_suggestion"),
                    "product_id": s.get("part_number") or full.get("objectID"),
                    "title": s.get("name") or full.get("title"),
                    "sku": s.get("part_number") or full.get("sku"),
                    "price": str(full.get("price", "")),
                    "vendor": s.get("vendor") or full.get("vendor"),
                    "image": full.get("image"),
                    "availability": full.get("availability") or {},
                    "variant_id": full.get("variant_id"),
                    "handle": full.get("handle"),
                    "short_reason": s.get("short_reason"),
                    "search_url": s.get("search_url"),
                }
            )
        try:
            msg_id = db.save_message(
                session_id=session_id,
                user_message=user_message,
                ai_message=ai_response_text,
                intent=intent,
                stage=memory.get("stage", ""),
                entities=memory.get("entities", {}),
                suggestions=suggestions or [],
                products=combined_products,
            )
            db.save_products(
                session_id=session_id,
                message_id=msg_id,
                catalog_products=products,
                ai_suggestions=ai_suggestions,
            )
            session["last_message_id"] = msg_id
            return msg_id
        except Exception as db_exc:
            logger.warning(f"DB save_turn failed: {db_exc}")
            return 0


    # -----------------------------------------------------------------------
    # 1c. Support / contact request — AI-checked BEFORE every other flow
    #     (pending questions, diagnosis, context switch ...) so the user is never
    #     pulled back into troubleshooting. Replies with the contact-page URL and
    #     leaves memory untouched, so the earlier conversation can carry on.
    # -----------------------------------------------------------------------
    _sup_store_name = get_shop_display_name() if Config.has_active_shop() else ""
    if not _is_label_scan_message and is_support_request_ai(
        user_message,
        previous_reply=(session.get("last_reply_text") or "")[:250],
        store_name=_sup_store_name,
        session_id=session_id,
    ):
        logger.info("Support request detected — sending store support contact details.")
        _sup_contact = Config.get_support_contact() if Config.has_active_shop() else {}
        _sup_text = support_redirect_reply(
            user_message,
            store_name=_sup_store_name,
            support_contact=_sup_contact,
            session_id=session_id,
        )
        session["last_reply_text"] = _sup_text[:600]
        _save_turn(_sup_text, "support_request", [], [], suggestions=[])
        return jsonify(
            {
                "response": _sup_text,
                "intent": "support_request",
                "stage": memory.get("stage", "intake"),
                "suggestions": [],
                "products": [],
                "ai_suggestions": [],
                "entities": memory.get("entities") or {},
                "support_url": _sup_contact.get("url") or "",
            }
        )


    # -----------------------------------------------------------------------
    # 2. Determine if we are mid order-inquiry flow.
    # -----------------------------------------------------------------------
    order_in_progress = memory.get("intent") == "order_inquiry" and memory.get(
        "stage"
    ) in ("order_ask_email", "order_ask_price")

    # Exit: the user is not answering the email/price question any more
    # (new part request, symptom, model number...). Leave the order flow and
    # let normal intent detection handle this message.
    if order_in_progress:
        _is_email = bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", user_message))
        _is_price = bool(re.search(r"\d", user_message)) and len(user_message) < 20
        if not (_is_email or _is_price):
            try:
                _still = order_flow_still_answering(
                    user_message,
                    memory.get("stage"),
                    session_id=session.get("session_id"),
                )
            except Exception as _oe:
                logger.warning(f"order_flow check failed, staying in flow: {_oe}")
                _still = True
            if not _still:
                logger.info("Leaving order flow — user moved to a new request.")
                memory["intent"] = "fallback"
                memory["stage"] = "intake"
                memory["order_customer_email"] = None
                memory["order_price"] = None
                session["memory"] = memory
                order_in_progress = False

    # -----------------------------------------------------------------------
    # 2a. Handle pending model-vs-part disambiguation (when one SKU is both).
    # -----------------------------------------------------------------------
    _preverified_ambiguous_codes = None
    _ps_pre = memory.get("pending_context_switch")
    if (
        _ps_pre
        and not order_in_progress
        and _ps_pre.get("type") == "model_or_part_disambiguation"
    ):
        _amb_code = str(_ps_pre.get("code") or "").strip()
        _amb_detected = detect_alphanumeric_codes(user_message) or {}
        _amb_other_code = any(
            _amb_detected.get(k)
            and _norm_sku(_amb_detected.get(k)) != _norm_sku(_amb_code)
            for k in ("part_number", "model_number")
        )
        memory["pending_context_switch"] = None
        if not _amb_other_code and _amb_code:
            _res = disambiguate_model_or_part(
                _amb_code,
                user_message,
                memory,
                model_title=_ps_pre.get("model_title") or "",
                part_title=_ps_pre.get("part_title") or "",
                awaiting_clarification=True,
                session_id=session_id,
                model=selected_model,
            )
            if _res["decision"] == "part":
                _preverified_ambiguous_codes = {"part_number": _amb_code}
            elif _res["decision"] == "model":
                _preverified_ambiguous_codes = {"model_number": _amb_code}

    # -----------------------------------------------------------------------
    # 2b. Handle pending context-switch handshake FIRST.
    # -----------------------------------------------------------------------
    pending_switch = memory.get("pending_context_switch")
    if pending_switch and not order_in_progress:
        msg_lower = user_message.lower().strip()

        if pending_switch.get("type") == "part_type_addition":
            _held_pts = pending_switch.get("held_part_types") or []
            _new_pts = pending_switch.get("new_part_types") or []
            memory["pending_context_switch"] = None

            _both_kw = (
                "both",
                "keep both",
                "show both",
                "all",
                "together",
                "plus",
                "and",
                "yes",
                "keep all",
                "add",
                "include both",
            )
            _only_new_kw = (
                "only",
                "just",
                "switch",
                "instead",
                "replace",
                "drop",
                "no",
            )

            def _has_word(words, text):
                return any(re.search(rf"\b{re.escape(w)}\b", text) for w in words)

            if re.search(r"\b(both|keep all|all of them|together)\b", msg_lower):
                wants_both, wants_only_new = True, False
            elif _has_word(_only_new_kw, msg_lower):
                wants_both, wants_only_new = False, True
            else:
                wants_both = _has_word(_both_kw, msg_lower)
                wants_only_new = False
            wants_only_held = False

            if not wants_both and not wants_only_new:
                matches_new = any(p.lower() in msg_lower for p in _new_pts)
                matches_held = any(p.lower() in msg_lower for p in _held_pts)
                if matches_new and matches_held:
                    wants_both = True
                elif matches_new:
                    wants_only_new = True
                elif matches_held:
                    wants_only_held = True
                else:
                    wants_both = True

            if wants_both:
                chosen_pts = list(dict.fromkeys(_held_pts + _new_pts))
            elif wants_only_held:
                chosen_pts = _held_pts
            else:
                chosen_pts = _new_pts

            _ai_choice = resolve_part_choice(
                _held_pts, _new_pts, user_message, session_id=session_id
            )
            if _ai_choice:
                chosen_pts = _ai_choice
            memory["entities"]["part_type"] = chosen_pts
            memory["entities"]["part_number"] = None
            session["memory"] = memory

            _ents_current = memory.get("entities") or {}
            if _ents_current.get("model_number"):
                products, response_text, ai_suggestions = run_product_search(
                    _ents_current,
                    session_id=session_id,
                    selected_model=selected_model,
                    memory=memory,
                )
                products, response_text, ai_suggestions = apply_compat_verdict(
                    memory, _ents_current, products, response_text, ai_suggestions
                )
                session["memory"] = memory
                memory["stage"] = "show_products"
                memory["intent"] = "product_search"

                causes_grouped, final_products, ai_suggestions, response_text = (
                    _finalize_product_response(
                        response_text,
                        _ents_current,
                        memory,
                        products,
                        ai_suggestions,
                        session_id=session_id,
                        update_db=False,
                    )
                )

                _save_turn(
                    response_text,
                    "product_search",
                    products,
                    ai_suggestions,
                    suggestions=[],
                )
                return jsonify(
                    {
                        "response": response_text,
                        "intent": "product_search",
                        "stage": "show_products",
                        "context_switch_applied": True,
                        "suggestions": [],
                        "products": products,
                        "ai_suggestions": ai_suggestions,
                        "causes_grouped": causes_grouped,
                        "final_products": final_products,
                        "entities": memory["entities"],
                    }
                )
            elif model_number_unavailable(memory):
                _nm_parts = list(dict.fromkeys(chosen_pts))
                _nm_causes = [
                    f"**{pt.title()}** — Replacement component for your appliance."
                    for pt in _nm_parts
                ]
                _nm_ai: list = []
                _nm_grouped = build_causes_with_products(_nm_causes, [], [])
                _nm_store: list = []
                try:
                    _nm_store = suggest_parts_without_model(
                        _ents_current.get("appliance") or "",
                        _ents_current.get("brand") or "",
                        _nm_parts,
                        ", ".join(memory.get("symptoms") or [])
                        or (_ents_current.get("symptom") or ""),
                    )
                except Exception as _nm_exc:
                    logger.warning(f"suggest_parts_without_model failed: {_nm_exc}")
                if not _nm_store:
                    _nm_ai, _nm_grouped = generate_causes_ai_suggestions(
                        _ents_current,
                        _nm_causes,
                        _nm_parts,
                        session_id=session_id,
                        message_id=None,
                        selected_model=selected_model,
                    )
                _nm_final = _nm_store or build_final_recommendations(
                    _ents_current, [], _nm_ai, _nm_grouped
                )
                if _nm_store:
                    _nm_grouped = []
                _nm_txt = ", ".join(clean_part_type_display(p) for p in _nm_parts)
                _nm_resp = short_reply(
                    "The customer chose which part types to keep. Say we are showing those parts "
                    "and that without a model number we cannot confirm they fit, so they should "
                    "check before ordering.",
                    {
                        "parts": _nm_txt,
                        "appliance": _ents_current.get("appliance") or "",
                    },
                    session_id=session_id,
                    fallback=f"{_nm_txt}. Please check fit before ordering.",
                )
                memory["stage"] = "show_products"
                memory["intent"] = "product_search"
                memory = track_pending_question(memory, [])
                session["memory"] = memory
                _save_turn(_nm_resp, "product_search", [], _nm_ai, suggestions=[])
                return jsonify(
                    {
                        "response": _nm_resp,
                        "intent": "product_search",
                        "stage": "show_products",
                        "context_switch_applied": True,
                        "suggestions": [],
                        "products": [],
                        "ai_suggestions": _nm_ai,
                        "causes_grouped": _nm_grouped,
                        "final_products": _nm_final,
                        "entities": memory["entities"],
                        "no_model_flow": True,
                    }
                )
            else:
                _chosen_txt = " and ".join([p.title() for p in chosen_pts])
                _app_txt = _ents_current.get("appliance") or "appliance"
                ask_model_text = f"Got it! Looking for **{_chosen_txt}**. What is your {_app_txt} model number?"
                sample_models = get_sample_model_numbers(
                    appliance=_ents_current.get("appliance"),
                    brand=_ents_current.get("brand"),
                    part_types=chosen_pts,
                    user_message=user_message,
                )
                _has_plate_help = (not Config.has_active_shop()) or bool(Config.get_store_model_plates())
                _m_suffix = (
                    ["Where to find my model number?", "Other"]
                    if (_ents_current.get("appliance") and _has_plate_help)
                    else ["Other"]
                )
                _suggs = [
                    {
                        "question": f"What is your {_app_txt} model number?",
                        "options": (
                            sample_models + _m_suffix
                            if sample_models
                            else _m_suffix
                        ),
                    }
                ]
                memory["stage"] = "diagnose"
                _save_turn(
                    ask_model_text,
                    "product_search",
                    [],
                    [],
                    suggestions=_suggs,
                )
                return jsonify(
                    {
                        "response": ask_model_text,
                        "intent": "product_search",
                        "stage": "diagnose",
                        "context_switch_applied": True,
                        "suggestions": _suggs,
                        "products": [],
                        "ai_suggestions": [],
                        "final_products": [],
                        "causes_grouped": [],
                        "entities": memory["entities"],
                    }
                )

        switch_keywords = {
            "yes",
            "switch",
            "new",
            "new search",
            "start over",
            "reset",
            "change",
            "different",
            "start fresh",
            "new appliance",
        }
        _pending_new = pending_switch.get("new_entities") or {}
        if _pending_new.get("appliance"):
            switch_keywords.add(_pending_new["appliance"].lower())
        if _pending_new.get("brand"):
            switch_keywords.add(_pending_new["brand"].lower())

        continue_keywords = {
            "no",
            "continue",
            "keep",
            "same",
            "ignore",
            "stay",
            "current",
            "keep going",
            "never mind",
            "nevermind",
            "nope",
        }

        wants_switch = any(k in msg_lower for k in switch_keywords)
        wants_continue = any(k in msg_lower for k in continue_keywords)

        if not wants_switch and not wants_continue:
            new_appliance = (pending_switch.get("new_entities") or {}).get(
                "appliance", ""
            )
            new_brand = (pending_switch.get("new_entities") or {}).get("brand", "")
            if new_appliance and new_appliance in msg_lower:
                wants_switch = True
            elif new_brand and new_brand in msg_lower:
                wants_switch = True
            else:
                wants_continue = True

        _replay = False
        if pending_switch.get("type") == "part_number_change" and wants_switch:
            memory["entities"]["part_type"] = []  # drop the o-ring
            memory["pending_context_switch"] = None
            user_message = pending_switch.get("original_message") or user_message
            _replay = True

        # Identifier switch confirmed: re-run the original message. The flag stops
        # the gate from asking again, so the existing resets now apply as before.
        if (
            not _replay
            and pending_switch.get("type") == "identifier_change"
            and wants_switch
        ):
            memory["pending_context_switch"] = None
            memory["identifier_switch_confirmed"] = True
            session["memory"] = memory
            user_message = pending_switch.get("original_message") or user_message
            _replay = True

        # Appliance switch confirmed: reset exactly as before, then re-run the
        # message that triggered the question instead of asking "what part?".
        if (
            not _replay
            and wants_switch
            and pending_switch.get("type") == "appliance_change"
            and pending_switch.get("custom_ask")
            and (pending_switch.get("original_message") or "").strip()
        ):
            reset_if_appliance_changed(
                memory,
                {
                    "appliance": (pending_switch.get("new_entities") or {}).get(
                        "appliance", ""
                    )
                },
                "",
            )
            clear_model_number_unavailable(memory)
            memory["pending_context_switch"] = None
            session["memory"] = memory
            user_message = pending_switch["original_message"]
            _replay = True

        if _replay:
            pass  # fall through: the stored part number is processed normally
        elif wants_switch:
            if pending_switch.get("custom_ask"):
                reset_if_appliance_changed(
                    memory,
                    {
                        "appliance": (pending_switch.get("new_entities") or {}).get(
                            "appliance", ""
                        )
                    },
                    "",
                )
                clear_model_number_unavailable(memory)
            else:
                memory = apply_context_switch(memory, pending_switch)
            memory["pending_context_switch"] = None
            session["memory"] = memory

            new_entities = pending_switch.get("new_entities", {})
            new_appliance = new_entities.get("appliance", "")
            new_brand = new_entities.get("brand", "")
            new_ctx = (
                " ".join(
                    filter(
                        None,
                        [
                            new_brand.title() if new_brand else "",
                            new_appliance,
                        ],
                    )
                )
                or "new appliance"
            )

            confirmation_text = (
                f"Got it! I've started a fresh search for your **{new_ctx}**. "
                f"What part or issue can I help you with?"
            )
            _save_turn(
                confirmation_text,
                memory.get("intent") or "product_search",
                [],
                [],
                suggestions=[],
            )
            return jsonify(
                {
                    "response": confirmation_text,
                    "intent": memory.get("intent") or "product_search",
                    "stage": memory.get("stage", "intake"),
                    "context_switch_applied": True,
                    "suggestions": [],
                    "products": [],
                    "ai_suggestions": [],
                    "entities": memory["entities"],
                }
            )

        else:  # wants_continue
            memory["pending_context_switch"] = None
            session["memory"] = memory
            if pending_switch.get("type") == "part_number_change":
                _pe = pending_switch.get("new_entities") or {}
                _me = memory.get("entities") or {}
                continue_text = context_switch_reply(
                    "continue",
                    {
                        "held_part_types": _me.get("part_type") or [],
                        "new_part_number": _pe.get("part_number"),
                        "appliance": _me.get("appliance"),
                        "brand": _me.get("brand"),
                    },
                    session_id=session_id,
                    fallback="Okay, let's continue. What's your appliance model number?",
                )
            else:
                continue_text = (
                    "No problem! Let's continue with your current appliance. "
                    "How can I help you further?"
                )
            _save_turn(
                continue_text,
                memory.get("intent") or "product_search",
                [],
                [],
                suggestions=[],
            )
            return jsonify(
                {
                    "response": continue_text,
                    "intent": memory.get("intent") or "product_search",
                    "stage": memory.get("stage", "intake"),
                    "context_switch_applied": False,
                    "suggestions": [],
                    "products": [],
                    "ai_suggestions": [],
                    "entities": memory["entities"],
                }
            )

    # -----------------------------------------------------------------------
    # 2c. Check for explicit entity change/reset requests (e.g. "change brand",
    #     "change model", "change appliance", "start over")
    # -----------------------------------------------------------------------
    if not order_in_progress:
        # a "how do I ..." job question is not a request to change an entity,
        # unless it names brand/model/appliance/part itself ("how do I change the model")
        _howto_q = bool(
            re.match(r"\s*how\s+(do|to|can|should|would)\b", user_message, re.IGNORECASE)
            and not re.search(
                r"\b(brand|model|appliance|machine|device|part|component)\b",
                user_message,
                re.IGNORECASE,
            )
        )
        change_res = (
            None if _howto_q else handle_entity_change_request(user_message, memory)
        )
        if change_res:
            logger.info(
                f"Explicit entity change request handled: field={change_res.get('field')}"
            )
            _sb_key = Config.get_store_brand() if Config.has_active_shop() else ""
            _sb_label = Config.get_store_brand_label() if Config.has_active_shop() else ""
            if _sb_key and change_res.get("field") == "all":
                _apply_single_store_brand(memory)
                change_res["entities"] = memory["entities"]
                _reset_cats = _store_appliance_options()
                if _reset_cats:
                    change_res["suggestions"] = [
                        {
                            "question": f"What {_sb_label} product or appliance are you working with?",
                            "options": _reset_cats,
                        }
                    ]
            elif _sb_key and change_res.get("field") == "brand":
                # Single-brand store: lock brand to the configured store brand and explain warmly.
                _req_other_brand = validate_brand(user_message) or ""
                if _req_other_brand and _sb_key in _req_other_brand.lower():
                    _req_other_brand = ""
                memory["entities"]["brand"] = _sb_key
                memory["brand_from_store"] = _sb_key
                _snap = get_store_catalog_snapshot()
                _store_name = get_shop_display_name() or _snap.get("store_name") or _sb_label
                if _req_other_brand:
                    _br_reply = out_of_scope_store_reply(
                        user_message,
                        store_name=_store_name,
                        store_brand=_sb_key,
                        requested_brand=_req_other_brand,
                        requested_appliance="",
                        snapshot=_snap,
                        session_id=session_id,
                        model=selected_model,
                    )
                    _br_sugs = (
                        [{"question": _br_reply["question"], "options": _br_reply["options"]}]
                        if _br_reply.get("options")
                        else []
                    )
                    _br_text = _br_reply["message"]
                else:
                    _br_cats = _store_appliance_options()
                    _br_text = short_reply(
                        "The shopper asked to change the brand on a single-brand store. "
                        "Explain warmly that this store exclusively supports that store's brand, "
                        "and invite them to share their model number, part number, or product type.",
                        {"store_brand": _sb_label, "store_name": _store_name},
                        session_id=session_id,
                        fallback=f"This assistant is dedicated exclusively to **{_sb_label}** products and parts. Share your {_sb_label} model number, part number, or what part you need and I'll help right away!",
                    )
                    _br_sugs = (
                        [{"question": f"What {_sb_label} product or part are you looking for?", "options": _br_cats}]
                        if _br_cats
                        else []
                    )
                change_res = {
                    "response": _br_text,
                    "intent": "product_search",
                    "stage": memory.get("stage", "intake"),
                    "field": "brand",
                    "suggestions": _br_sugs,
                    "products": [],
                    "ai_suggestions": [],
                    "entities": memory["entities"],
                }
            session["memory"] = memory
            _save_turn(
                change_res["response"],
                change_res["intent"],
                [],
                [],
                suggestions=change_res.get("suggestions"),
            )
            return jsonify(change_res)

    # -----------------------------------------------------------------------
    # 3. Detect alphanumeric codes + verify against Algolia
    # -----------------------------------------------------------------------
    verified_codes = {}
    _identifier_confirmed = False  # user already confirmed a model/part switch this turn
    if not order_in_progress:
        _last_q = (
            memory.get("pending_question")
            or ((memory.get("questions_asked") or [""])[-1])
            or ""
        )
        _awaiting_model = "model number" in _last_q.lower()
        raw_detected = detect_alphanumeric_codes(
            user_message, awaiting_model=_awaiting_model
        )

        # Values from the website page (query params) are the source of truth: no
        # Algolia check for them, but only when this message actually contains them.
        # Any other code the user types is verified as usual.
        _trusted = {}
        if _page_ctx_turn:
            _pe = memory.get("entities") or {}
            _det_norm = {
                _norm_sku(x)
                for x in [
                    raw_detected.get("part_number"),
                    raw_detected.get("model_number"),
                    *(raw_detected.get("candidates") or []),
                ]
                if x
            }
            for _k in ("part_number", "model_number"):
                _v = str(_pe.get(_k) or "").strip()
                if _v and _norm_sku(_v) in _det_norm:
                    _trusted[_k] = _v
            if _trusted:
                _tn = {_norm_sku(v) for v in _trusted.values()}
                for _k in ("part_number", "model_number"):
                    if raw_detected.get(_k) and _norm_sku(raw_detected[_k]) in _tn:
                        raw_detected[_k] = None
                _cands = [
                    c for c in (raw_detected.get("candidates") or [])
                    if _norm_sku(c) not in _tn
                ]
                if len(_cands) > 1:
                    raw_detected["candidates"] = _cands
                else:
                    raw_detected.pop("candidates", None)

        if _preverified_ambiguous_codes is not None:
            raw_detected = dict(_preverified_ambiguous_codes)
            verified_codes = dict(_preverified_ambiguous_codes)
        else:
            verified_codes = verify_with_shopify(raw_detected)
        _both_codes = verified_codes.pop("both_codes", None) or []
        for _k, _v in _trusted.items():
            verified_codes.setdefault(_k, _v)  # a typed, verified code still wins

        # ONLY when Shopify finds the exact same SKU as BOTH a Model and a Part:
        # read the user's query to pick model vs part, or ask cleanly if ambiguous.
        if (
            _both_codes
            and not _is_label_scan_message
            and _preverified_ambiguous_codes is None
        ):
            _amb = _both_codes[0]
            _amb_code = str(_amb.get("code") or "").strip()
            _amb_norm = _norm_sku(_amb_code)
            if _amb_code:
                _amb_res = disambiguate_model_or_part(
                    _amb_code,
                    user_message,
                    memory,
                    model_title=_amb.get("model_title") or "",
                    part_title=_amb.get("part_title") or "",
                    awaiting_clarification=False,
                    session_id=session_id,
                    model=selected_model,
                )
                logger.info(
                    f"Dual-role SKU '{_amb_code}' (Model + Part in Shopify) -> decision={_amb_res['decision']}"
                )
                if _amb_res["decision"] == "model":
                    if _norm_sku(verified_codes.get("part_number")) == _amb_norm:
                        verified_codes.pop("part_number", None)
                    verified_codes["model_number"] = _amb_code
                elif _amb_res["decision"] == "part":
                    if _norm_sku(verified_codes.get("model_number")) == _amb_norm:
                        verified_codes.pop("model_number", None)
                    verified_codes["part_number"] = _amb_code
                else:
                    memory["pending_context_switch"] = {
                        "type": "model_or_part_disambiguation",
                        "code": _amb_code,
                        "model_title": _amb.get("model_title") or "",
                        "part_title": _amb.get("part_title") or "",
                        "original_message": user_message,
                    }
                    session["memory"] = memory
                    _q = _amb_res["question"]
                    _opts = [_amb_res["part_option"], _amb_res["model_option"]]
                    _save_turn(
                        _q,
                        memory.get("intent") or "product_search",
                        [],
                        [],
                        suggestions=[{"question": _q, "options": _opts}],
                    )
                    return jsonify(
                        {
                            "response": _q,
                            "intent": memory.get("intent") or "product_search",
                            "stage": memory.get("stage", "intake"),
                            "context_switch_pending": True,
                            "suggestions": [{"question": _q, "options": _opts}],
                            "products": [],
                            "ai_suggestions": [],
                            "final_products": [],
                            "causes_grouped": [],
                            "preview_causes": memory.get("preview_causes") or [],
                            "entities": memory["entities"],
                        }
                    )

        # Pending ambiguous code from an earlier compatibility turn (neither
        # verified as model nor part on its own) + a verified model/part now:
        _compat_pending = (memory.get("compat_pending_code") or "").strip()
        if _compat_pending:
            _in_m = (verified_codes.get("model_number") or "").strip()
            _in_p = (verified_codes.get("part_number") or "").strip()
            if _in_m and not _in_p and _norm_sku(_in_m) != _norm_sku(_compat_pending):
                verified_codes["part_number"] = _compat_pending
            elif _in_p and not _in_m and _norm_sku(_in_p) != _norm_sku(_compat_pending):
                verified_codes["model_number"] = _compat_pending

        # When we asked for a part number to check compatibility against a held model
        # (or a compat question names a single new code alongside an existing model),
        # an unconfirmed code returned under model_number is the part to check —
        # NEVER reclassify a code that Shopify actually verified as a Model product.
        _compat_model_ctx = (
            memory.get("compat_check_model")
            or (memory.get("entities") or {}).get("model_number")
            or ""
        ).strip()
        _incoming_m = (verified_codes.get("model_number") or "").strip()
        _incoming_is_verified_model = bool(
            _incoming_m
            and is_code_verified_in_catalog(_incoming_m)
            and get_model_page_info(_incoming_m)
        )
        if (
            _compat_model_ctx
            and not _compat_pending
            and not verified_codes.get("part_number")
            and _incoming_m
            and not _incoming_is_verified_model
            and _norm_sku(_incoming_m) != _norm_sku(_compat_model_ctx)
            and (
                (
                    memory.get("compat_check_model")
                    and not re.search(r"\bmodels?\b", user_message or "", re.I)
                )
                or _COMPAT_Q_RE.search(user_message or "")
            )
        ):
            verified_codes["part_number"] = verified_codes.pop("model_number")

        # A scanned label is always a MODEL number, never a part number
        if _is_label_scan_message and _scanned.get("model_number"):
            _sm = _scanned["model_number"]
            _vp = verified_codes.get("part_number")
            if _vp and _norm_sku(_vp) == _norm_sku(_sm):
                verified_codes.pop("part_number", None)
            verified_codes["model_number"] = _sm

        logger.info(f"Detected: {raw_detected} | Verified: {verified_codes}")

        # A model/part switch the user just confirmed must not trigger a second card.
        _mm = (
            None
            if memory.get("identifier_switch_confirmed")
            else check_model_appliance_mismatch(memory, verified_codes, user_message)
        )
        if _mm:
            _brand_txt = f"{_mm['model_brand']} " if _mm["model_brand"] else ""
            _mm_text = (
                f"{_mm['model']} is listed as a {_brand_txt}{_mm['model_appliance']}, "
                f"but you mentioned a {_mm['held_appliance']}. Which one needs the part?"
            )
            logger.info(
                f"Model {_mm['model']} is '{_mm['model_appliance']}' but chat is about "
                f"'{_mm['held_appliance']}': asking user to confirm (not applied yet)."
            )
            session["memory"] = memory
            _save_turn(
                _mm_text,
                memory.get("intent") or "troubleshooting",
                [],
                [],
                suggestions=[],
            )
            return jsonify(
                {
                    "response": _mm_text,
                    "intent": memory.get("intent") or "troubleshooting",
                    "stage": memory.get("stage", "diagnose"),
                    "suggestions": [],
                    "products": [],
                    "ai_suggestions": [],
                    "final_products": [],
                    "causes_grouped": [],
                    "preview_causes": memory.get("preview_causes") or [],
                    "entities": memory["entities"],
                    "model_mismatch": _mm,
                }
            )

        _identifier_confirmed = bool(memory.get("identifier_switch_confirmed"))
        _sw = check_identifier_switch(
            memory, verified_codes, user_message, _is_label_scan_message
        )
        if _sw:
            memory["pending_context_switch"] = {
                "type": "identifier_change",
                "changed_fields": [f"{_sw['new_kind']}_number"],
                "new_entities": {},
                "custom_ask": True,
                "original_message": user_message,
            }
            session["memory"] = memory
            _q = identifier_switch_reply(
                _sw,
                session_id=session_id,
                fallback=(
                    f"You were working on {_sw['held_id']}, but now sent "
                    f"{_sw['new_id']}. Start fresh with {_sw['new_id']}?"
                ),
            )
            _opts = [f"Yes, start fresh with {_sw['new_id']}", "No, keep my current search"]
            _save_turn(
                _q,
                memory.get("intent") or "troubleshooting",
                [],
                [],
                suggestions=[{"question": _q, "options": _opts}],
            )
            return jsonify(
                {
                    "response": _q,
                    "intent": memory.get("intent") or "troubleshooting",
                    "stage": memory.get("stage", "diagnose"),
                    "context_switch_pending": True,
                    "suggestions": [{"question": _q, "options": _opts}],
                    "products": [],
                    "ai_suggestions": [],
                    "final_products": [],
                    "causes_grouped": [],
                    "preview_causes": memory.get("preview_causes") or [],
                    "entities": memory["entities"],
                }
            )

        resolve_identifier_conflict(memory, verified_codes, user_message)
        # The moment a model_number is verified — this turn OR any earlier
        # turn still sitting in memory — kick off a background warm of its
        # parts list. Don't wait for part_type: by the time the user answers
        # "what part do you need?" (usually several turns / seconds later),
        # this is either already done or nearly done, so run_product_search's
        # get_parts_for_model_blocking() call barely has to wait.
        # prefetch_parts_for_model() no-ops instantly if already cached or
        # already in flight, so calling it defensively on every turn is cheap.
        model_number_for_prefetch = verified_codes.get("model_number") or memory.get(
            "entities", {}
        ).get("model_number")
        if model_number_for_prefetch:
            prefetch_parts_for_model(model_number_for_prefetch)

    else:
        logger.info("Detected: skipped (order flow) | Verified: skipped")

    # -----------------------------------------------------------------------
    # 3b. sample_models placeholder — computed after entity merge in step 4.
    #     For the is_skip path (no step 4), entities are already in memory
    #     from prior turns, so we compute it here using what's available.
    # -----------------------------------------------------------------------
    is_skip = user_message.strip().lower() == SKIP_ANSWER and not order_in_progress

    if is_skip:
        logger.info(
            "User tapped Skip — bypassing entity extraction and intent re-detection."
        )
        # Entities from prior turns are already populated in memory here
        _skip_model_known = bool(memory["entities"].get("model_number"))
        _skip_no_model = "model_number_unavailable" in (memory.get("user_constraints") or [])
        sample_models = (
            []
            if (_skip_model_known or _skip_no_model)
            else get_sample_model_numbers(
                appliance=memory["entities"].get("appliance"),
                brand=memory["entities"].get("brand"),
                part_types=memory["entities"].get("part_type"),
                user_message=user_message,
            )
        )
        logger.info(f"sample_models (skip path): {sample_models}")
        memory["diagnostic_round"] = max(memory.get("diagnostic_round", 0), 1)
        session["memory"] = memory

        current_intent = memory.get("intent") or "troubleshooting"
        skip_text = "No problem — skipping that one. Let me continue."

        if current_intent == "troubleshooting":
            ai_result = troubleshoot_ai(
                memory, "", sample_models, session_id=session_id, model=selected_model
            )
            memory = merge_entities(memory, ai_result.get("entities") or {})
            if ai_result.get("stage"):
                memory["stage"] = ai_result["stage"]
            for q in ai_result.get("questions") or []:
                q_text = q.get("question", "")
                if q_text and q_text not in memory["questions_asked"]:
                    memory["questions_asked"].append(q_text)
            session["memory"] = memory
            _save_turn(
                skip_text,
                current_intent,
                [],
                [],
                suggestions=ai_result.get("questions") or [],
            )
            return jsonify(
                {
                    "response": skip_text,
                    "intent": current_intent,
                    "stage": memory["stage"],
                    "skipped": True,
                    "suggestions": ai_result.get("questions") or [],
                    "products": [],
                    "ai_suggestions": [],
                    "entities": memory["entities"],
                    "causes": ai_result.get("causes") or [],
                    "likely_parts": ai_result.get("likely_parts") or [],
                }
            )

        else:  # product_search
            ai_result = product_search_ai(
                memory, "", sample_models, session_id=session_id, model=selected_model
            )
            memory = merge_entities(memory, ai_result.get("entities") or {})
            if ai_result.get("stage"):
                memory["stage"] = ai_result["stage"]
            entities = memory["entities"]
            if bool(entities.get("part_number")) or (
                bool(entities.get("model_number")) and bool(entities.get("part_type"))
            ):
                products, response_text, ai_suggestions = run_product_search(
                    entities,
                    session_id=session_id,
                    selected_model=selected_model,
                    memory=memory,
                )
                memory["stage"] = "show_products"
                session["memory"] = memory
                _save_turn(
                    response_text,
                    "product_search",
                    products,
                    ai_suggestions,
                    suggestions=[],
                )
                memory = track_pending_question(memory, [])
                return jsonify(
                    {
                        "response": response_text,
                        "intent": "product_search",
                        "stage": "show_products",
                        "skipped": True,
                        "suggestions": [],
                        "products": products,
                        "ai_suggestions": ai_suggestions,
                        "entities": entities,
                    }
                )
            _unverified_res = _unverified_model_reply_if_missing(
                entities, memory, _save_turn
            )
            if _unverified_res is not None:
                return _unverified_res
            memory = track_pending_question(memory, ai_result.get("suggestions") or [])
            session["memory"] = memory
            _save_turn(
                skip_text,
                current_intent,
                [],
                [],
                suggestions=ai_result.get("suggestions") or [],
            )
            return jsonify(
                {
                    "response": skip_text,
                    "intent": current_intent,
                    "stage": memory["stage"],
                    "skipped": True,
                    "suggestions": ai_result.get("suggestions") or [],
                    "products": [],
                    "ai_suggestions": [],
                    "entities": entities,
                }
            )

    # -----------------------------------------------------------------------
    # 3c. Direct-to-Algolia short-circuit.
    #     If we already have a verified part_number, or a verified
    #     model_number together with a known part_type, skip the AI entirely
    #     (no intent classification, no troubleshoot/product_search AI call)
    #     and hit Algolia directly for the products.
    # -----------------------------------------------------------------------
    if not order_in_progress and not is_skip:
        # -------------------------------------------------------------------
        # 3b. Diagnostic Follow-up Handlers: Testing Guide & Part Confirmation
        # -------------------------------------------------------------------
        # A message that brings a NEW model/part number is a new request, not a
        # follow-up about the parts already shown: let the normal flow (and the
        # context-switch question) handle it.
        _vc_model = ((verified_codes or {}).get("model_number") or "").strip()
        _vc_part = ((verified_codes or {}).get("part_number") or "").strip()
        _held_ents = memory.get("entities") or {}
        _brings_new_ctx = bool(
            (_vc_model and _vc_model != (_held_ents.get("model_number") or ""))
            or (_vc_part and _vc_part != (_held_ents.get("part_number") or ""))
        )

        if not _brings_new_ctx and is_asking_how_to_test_parts(user_message, memory):
            logger.info(
                "Diagnostic follow-up: User asking how to test suggested parts."
            )
            testing_resp = generate_part_testing_guide(
                user_message,
                memory,
                session_id=session_id,
                selected_model=selected_model,
            )
            memory["stage"] = "testing_guide"
            session["memory"] = memory
            _save_turn(testing_resp, "troubleshooting", [], [], suggestions=[])

            causes_raw = memory.get("causes") or []
            how_to_fix = memory.get("how_to_fix") or []
            products = memory.get("last_products") or []
            ai_suggestions = memory.get("last_ai_suggestions") or []
            causes_grouped = build_causes_with_products(
                causes_raw, products, ai_suggestions, how_to_fix
            )
            final_products = build_final_recommendations(
                memory["entities"], products, ai_suggestions, causes_grouped, how_to_fix
            )

            return jsonify(
                {
                    "response": testing_resp,
                    "intent": "troubleshooting",
                    "stage": "testing_guide",
                    "suggestions": [],
                    "products": products,
                    "ai_suggestions": ai_suggestions,
                    "final_products": final_products,
                    "entities": memory["entities"],
                    "causes": causes_raw,
                    "causes_grouped": causes_grouped,
                }
            )

        _can_confirm_faulty = (
            not _brings_new_ctx
            and bool((_held_ents.get("model_number") or "").strip())
            and not model_number_unavailable(memory)
            and (
                memory.get("stage") in ("recommend_part", "show_products", "testing_guide")
                or bool(memory.get("likely_parts"))
            )
        )
        confirmed_faulty, working_p = (
            detect_faulty_part_confirmation(user_message, memory)
            if _can_confirm_faulty
            else (None, None)
        )
        if confirmed_faulty:
            logger.info(
                f"Diagnostic follow-up: User confirmed faulty part '{confirmed_faulty}' (working: '{working_p}')"
            )
            memory["entities"]["part_type"] = [confirmed_faulty]
            memory["intent"] = "product_search"
            memory["stage"] = "show_products"

            symptom_context = ", ".join(memory.get("symptoms") or [])
            products, search_msg, ai_suggestions = run_product_search(
                memory["entities"],
                session_id=session_id,
                selected_model=selected_model,
                memory=memory,
                symptom_context=symptom_context,
            )

            brand = (memory["entities"].get("brand") or "").strip().title()
            appliance = (memory["entities"].get("appliance") or "").strip().lower()
            model_number = (
                (memory["entities"].get("model_number") or "").strip().upper()
            )
            device_desc = (
                f"{brand} {appliance}".strip() if (brand or appliance) else "device"
            )

            clean_faulty = clean_part_type_display(confirmed_faulty)
            clean_working = clean_part_type_display(working_p) if working_p else None
            _model_ctx = f" (Model {model_number})" if model_number else ""
            _fallback_conf = (
                f"Updated recommendations in the side panel for **{clean_faulty.title()}** "
                f"for your **{device_desc}**{_model_ctx}."
            )
            conf_text = short_reply(
                "Write ONE short, friendly conversational sentence telling the customer you've updated "
                "the side panel to show compatible replacement parts for the confirmed faulty part. "
                "Mention the working part briefly if provided, and only mention model_number if non-empty.",
                {
                    "faulty_part": clean_faulty,
                    "working_part": clean_working,
                    "device": device_desc,
                    "model_number": model_number or None,
                    "products_count": len(products),
                },
                session_id=session_id,
                fallback=_fallback_conf,
            )

            causes_raw = [f"Faulty {clean_faulty.title()}"]
            how_to_fix = [
                f"Replace the faulty {clean_faulty} with OEM compatible unit."
            ]
            causes_grouped = build_causes_with_products(
                causes_raw, products, ai_suggestions, how_to_fix
            )
            final_products = build_final_recommendations(
                memory["entities"], products, ai_suggestions, causes_grouped, how_to_fix
            )

            session["memory"] = memory
            _save_turn(
                conf_text, "product_search", products, ai_suggestions, suggestions=[]
            )

            return jsonify(
                {
                    "response": conf_text,
                    "intent": "product_search",
                    "stage": "show_products",
                    "suggestions": [],
                    "products": products,
                    "ai_suggestions": ai_suggestions,
                    "final_products": final_products,
                    "entities": memory["entities"],
                    "causes": causes_raw,
                    "causes_grouped": causes_grouped,
                }
            )

        _entities_now = memory["entities"]
        _part_types_now = _entities_now.get("part_type") or []
        if isinstance(_part_types_now, str):
            _part_types_now = [_part_types_now]
        _has_part_number = bool(_entities_now.get("part_number"))
        _has_model_and_part = bool(_entities_now.get("model_number")) and bool(
            _part_types_now
        )

        # Cheap, local (no AI call) check: does THIS message mention a brand
        # or appliance? If so, the leftover part_number/model_number in
        # memory may be stale/irrelevant to what the user is asking now —
        # don't blindly short-circuit on it. Let this fall through to the
        # full intent+entity flow below, which runs detect_context_switch
        # and can prompt the user before silently reusing an old part.
        _msg_brand = validate_brand(user_message)
        _msg_appliance = detect_appliance_mention(user_message)
        _new_brand_or_appliance_mentioned = bool(
            (_msg_brand and _msg_brand != (_entities_now.get("brand") or "").lower())
            or (
                _msg_appliance
                and _msg_appliance != (_entities_now.get("appliance") or "").lower()
            )
        )

        _is_troubleshooting_in_progress = (
            memory.get("intent") == "troubleshooting"
            and memory.get("stage") != "recommend_part"
        )

        _msg_stripped = user_message.strip()
        _known_model = (_entities_now.get("model_number") or "").strip()
        _known_part_num = (_entities_now.get("part_number") or "").strip()
        _looks_like_bare_identifier = bool(_msg_stripped) and (
            _msg_stripped.lower() == _known_model.lower()
            or (_known_part_num and _msg_stripped.lower() == _known_part_num.lower())
        )

        if (
            (_has_part_number or _has_model_and_part)
            and not _new_brand_or_appliance_mentioned
            and not _is_troubleshooting_in_progress
            and _looks_like_bare_identifier
        ):
            logger.info(
                "Direct-to-Shopify short-circuit triggered "
                f"(part_number={_entities_now.get('part_number')}, "
                f"model_number={_entities_now.get('model_number')}, "
                f"part_type={_part_types_now}) — skipping AI intent/entity detection."
            )
            memory["intent"] = "product_search"
            memory["stage"] = "show_products"
            products, response_text, ai_suggestions = run_product_search(
                _entities_now,
                session_id=session_id,
                selected_model=selected_model,
                memory=memory,
            )

            products, response_text, ai_suggestions = apply_compat_verdict(
                memory, _entities_now, products, response_text, ai_suggestions
            )

            session["memory"] = memory
            _save_turn(
                response_text,
                "product_search",
                products,
                ai_suggestions,
                suggestions=[],
            )
            # Same distinct_pts / causes_raw derivation used elsewhere (see the
            # AI-driven product_search branch below) — needed so build_causes_with_products
            # can tag these products for the "Final View" tab. Without this, this
            # short-circuit path returned "products" (Catalog tab, correct) but no
            # "final_products"/"causes_grouped", so the Final View tab (shown by
            # default in index.html) rendered empty even when Algolia found hits.
            causes_grouped, final_products, ai_suggestions, response_text = (
                _finalize_product_response(
                    response_text,
                    _entities_now,
                    memory,
                    products,
                    ai_suggestions,
                    session_id=session_id,
                )
            )

            return jsonify(
                {
                    "response": response_text,
                    "intent": "product_search",
                    "stage": "show_products",
                    "suggestions": [],
                    "products": products,
                    "ai_suggestions": ai_suggestions,
                    "causes_grouped": causes_grouped,
                    "final_products": final_products,
                    "entities": _entities_now,
                }
            )

    # -----------------------------------------------------------------------
    # 4. OPTIMIZED: Intent detection + entity extraction in ONE AI call
    #    Previously two separate OpenAI calls — now merged into one.
    # -----------------------------------------------------------------------
    if order_in_progress:
        logger.info(
            "Skipping intent+entity detection — order_inquiry flow in progress."
        )
        new_intent = memory["intent"]
        extracted = {}
    else:
        # existing flow active? (model/part/appliance/brand known, or the app is
        # waiting for an answer to its own question): then the AI is not even
        # offered the generic_product intent, so the original 4-intent behavior
        # and entity extraction are exactly as before.
        _pre_ents = memory.get("entities") or {}
        _existing_flow_pre = bool(
            any((verified_codes or {}).values())
            or any(
                _pre_ents.get(k)
                for k in ("model_number", "part_number", "appliance", "brand")
            )
            or memory.get("awaiting_field")
        )
        combined_result = detect_intent_and_entities(
            user_message,
            memory,
            model=selected_model,
            allow_generic=not _existing_flow_pre,
        )
        # A compatibility check was started last turn (missing model or missing part)
        # and this message supplies the missing piece: finish the check.
        _compat_part_followup = bool(memory.pop("compat_check_part", None))
        _compat_model_followup = bool(memory.pop("compat_check_model", None))
        _compat_pending_followup = bool(memory.pop("compat_pending_code", None))
        if (
            (_compat_part_followup and (verified_codes or {}).get("model_number"))
            or (_compat_model_followup and (verified_codes or {}).get("part_number"))
            or (
                _compat_pending_followup
                and (
                    (verified_codes or {}).get("model_number")
                    or (verified_codes or {}).get("part_number")
                )
            )
        ):
            combined_result["is_compatibility_question"] = True

        # Return-policy / order-status questions: answer with an AI-written
        # supportive message and stop. Nothing is detected or stored (no
        # entities, no intent/stage change, no context-switch question).
        if combined_result.get("intent") == "order_inquiry":
            _op_text = order_support_reply(
                user_message, _support_contact_text(), session_id=session_id
            )
            _save_turn(_op_text, "order_inquiry", [], [], suggestions=[])
            return jsonify(
                {
                    "response": _op_text,
                    "intent": "order_inquiry",
                    "stage": memory.get("stage", "intake"),
                    "suggestions": [],
                    "products": [],
                    "ai_suggestions": [],
                    "entities": {},
                }
            )


        # a how-to question is never a generic-item request: let the how-to
        # branch below answer it (generic branch is skipped as intent changes)
        if (
            combined_result.get("intent") == "generic_product"
            and combined_result.get("is_howto_question")
        ):
            combined_result["intent"] = "product_search"

        # -------------------------------------------------------------------
        # generic_product: universal items (flashlight, meter, ...) that are not
        # tied to any appliance / brand / model. SIDE BRANCH ONLY: it answers
        # from our own Shopify catalog and returns here, so entities,
        # memory["intent"], the reset rules and context switching are never
        # touched. On any failure it falls through to the existing flow.
        # -------------------------------------------------------------------
        if combined_result.get("intent") == "generic_product":
            _ents = memory.get("entities") or {}
            _existing_flow = (
                any((verified_codes or {}).values())
                or any(
                    _ents.get(k)
                    for k in ("model_number", "part_number", "appliance", "brand")
                )
                or memory.get("awaiting_field")
            )
            if _existing_flow:
                # safety net: existing flow wins. Re-classify WITHOUT the generic
                # option so entities (e.g. part_type "ring") are extracted normally.
                memory.pop("generic_pending", None)
                combined_result = detect_intent_and_entities(
                    user_message, memory, model=selected_model, allow_generic=False
                )
                if combined_result.get("intent") == "generic_product":
                    _prev = memory.get("intent")
                    combined_result["intent"] = (
                        _prev
                        if _prev in ("troubleshooting", "product_search")
                        else "product_search"
                    )
            else:
                try:
                    gp = handle_generic_product(
                        memory, user_message, selected_model=selected_model
                    )
                    session["memory"] = memory
                    _save_turn(
                        gp["response"],
                        "generic_product",
                        gp["products"],
                        [],
                        suggestions=gp["suggestions"],
                    )
                    return jsonify(
                        {
                            "response": gp["response"],
                            "intent": "generic_product",
                            "stage": memory.get("stage", "intake"),
                            "suggestions": gp["suggestions"],
                            "products": gp["products"],
                            "ai_suggestions": [],
                            "final_products": gp["final_products"],
                            "entities": memory["entities"],
                        }
                    )
                except Exception as gp_exc:
                    logger.exception(f"generic_product handler failed: {gp_exc}")
                    memory.pop("generic_pending", None)
                    combined_result["intent"] = "fallback"
        elif memory.get("generic_pending"):
            # the user moved on to something else: drop the pending generic question
            memory.pop("generic_pending", None)
        # -------------------------------------------------------------------
        # how-to question ("how do I replace a door gasket?"): SIDE BRANCH ONLY.
        # Answers with AI-written steps and returns here, so entities, intent,
        # pending questions and context-switch rules are never touched.
        # On any failure it falls through to the existing flow.
        # -------------------------------------------------------------------
        # how-to safety net: the big classifier can miss the how-to flag and return
        # "fallback". Only then, ask a small dedicated AI check.
        if (
            combined_result.get("intent") == "fallback"
            and not combined_result.get("is_howto_question")
        ):
            logger.info("howto safety net: running detect_howto_ai")
            try:
                _hd = detect_howto_ai(
                    user_message, session_id=session_id, model=selected_model
                )
            except Exception as hd_exc:
                logger.warning(f"howto detect failed: {hd_exc}")
                _hd = None
            if _hd and _hd.get("is_howto"):
                combined_result["is_howto_question"] = True
                combined_result["appliance"] = _hd.get("appliance")
                combined_result["part_type"] = _hd.get("part_type") or []

        if combined_result.get("is_howto_question"):
            try:
                ht = generate_howto_answer(
                    user_message,
                    memory,
                    combined_result,
                    session_id=session_id,
                    model=selected_model,
                )
            except Exception as ht_exc:
                logger.exception(f"howto handler failed: {ht_exc}")
                ht = None
            if ht:
                session["memory"] = memory
                _save_turn(ht["response"], "howto", [], [], suggestions=ht["suggestions"])

                # keep the parts panel as it was (same pattern as the testing-guide branch)
                _ht_products = memory.get("last_products") or []
                _ht_ai = memory.get("last_ai_suggestions") or []
                _ht_causes = memory.get("causes") or []
                _ht_how_to_fix = memory.get("how_to_fix") or []
                _ht_grouped = build_causes_with_products(
                    _ht_causes, _ht_products, _ht_ai, _ht_how_to_fix
                )
                _ht_final = build_final_recommendations(
                    memory["entities"], _ht_products, _ht_ai, _ht_grouped, _ht_how_to_fix
                )
                return jsonify(
                    {
                        "response": ht["response"],
                        "intent": "howto",
                        "stage": memory.get("stage", "intake"),
                        "suggestions": ht["suggestions"],
                        "products": _ht_products,
                        "ai_suggestions": _ht_ai,
                        "final_products": _ht_final,
                        "entities": memory["entities"],
                        "causes": _ht_causes,
                        "causes_grouped": _ht_grouped,
                    }
                )
        new_intent = combined_result.get("intent", "fallback")
        extracted = {
            "appliance": combined_result.get("appliance"),
            "brand": combined_result.get("brand"),
            "part_type": combined_result.get("part_type"),
            "symptom": combined_result.get("symptom"),
        }
        # A question ABOUT the assistant's earlier answer is not a new part request:
        # keep the flow on troubleshooting so the direct_answer rule answers it.
        if combined_result.get("is_explanation_question") and (
            memory.get("symptoms") or memory.get("qa_history")
        ):
            extracted["part_type"] = []
            new_intent = "troubleshooting"
            memory["explanation_turn"] = True
        # Carried in memory (not just a local var) so it survives into a
        # later turn's 3c short-circuit, which skips this AI call entirely.
        if combined_result.get("is_compatibility_question"):
            memory["is_compatibility_question"] = True

        # Don't downgrade or switch a troubleshooting intent while user is in active diagnostic flow
        if (
            memory.get("intent") == "troubleshooting"
            and memory.get("stage") in ("diagnose", "analyze", "intake")
            and not extracted.get("part_type")
            and not combined_result.get("wants_other_parts")
        ):
            logger.info(
                f"Intent kept as 'troubleshooting' during diagnostic flow (AI returned '{new_intent}')"
            )
        elif combined_result.get("wants_other_parts"):
            memory["intent"] = "product_search"
        elif new_intent == "fallback" and memory.get("intent") in (
            "product_search",
            "troubleshooting",
            "order_inquiry",
        ):
            logger.info(
                f"Intent kept as '{memory['intent']}' (AI returned fallback on follow-up)"
            )
        else:
            memory["intent"] = new_intent

        # If AI returned fallback but still extracted an entity, upgrade intent.
        # Handles cases where the model extracts brand/appliance/part but misclassifies intent.
        if memory["intent"] == "fallback":
            ai_extracted_entity = any(
                [
                    combined_result.get("appliance"),
                    combined_result.get("brand"),
                    combined_result.get("part_type"),
                    combined_result.get("symptom"),
                ]
            )
            if ai_extracted_entity:
                upgraded = (
                    "troubleshooting"
                    if combined_result.get("symptom")
                    else "product_search"
                )
                memory["intent"] = upgraded
                logger.info(
                    f"Intent upgraded fallback → {upgraded} (AI extracted entities despite fallback)"
                )

        # validate_brand() is authoritative — overrides the AI brand extraction
        brand = validate_brand(user_message)
        if brand:
            extracted["brand"] = brand
            # Brand detected means the user is talking about an appliance —
            # never leave the intent as fallback in this case.
            if memory["intent"] == "fallback":
                memory["intent"] = "product_search"
                logger.info(
                    f"Intent upgraded from fallback → product_search (validate_brand found: {brand})"
                )

        if not (extracted.get("appliance") or "").strip():
            _det_app = detect_appliance_mention(user_message) or _match_store_category_in_message(
                user_message
            )
            if _det_app:
                extracted["appliance"] = _det_app
                if memory["intent"] == "fallback":
                    memory["intent"] = "product_search"

        # Combine AI-extracted entities + verified alphanumeric codes for context-switch detection
        # Safety net: the LLM sometimes files a bare model/part number under "brand".
        # A real brand is a name (GE, LG, Whirlpool); a code has digits and/or equals
        # a code we just verified in Algolia or already hold as the model number.
        _b = (extracted.get("brand") or "").strip()
        if _b:
            _codes = {
                str(v).strip().upper() for v in (verified_codes or {}).values() if v
            }
            _codes.add(
                (memory.get("entities", {}).get("model_number") or "").strip().upper()
            )
            if _b.upper() in _codes or (any(c.isdigit() for c in _b) and " " not in _b):
                logger.info(
                    f"Dropped brand '{_b}' from AI extraction — it is a model/part code, not a brand."
                )
                extracted["brand"] = None
            elif not re.search(
                r"(?<![A-Za-z0-9])" + re.escape(_b) + r"(?![A-Za-z0-9])",
                user_message or "",
                re.I,
            ):
                logger.info(
                    f"Dropped brand '{_b}' from AI extraction — user did not state it."
                )
                extracted["brand"] = None

        # When a model number is in play, its catalog `subcate` tag is the source of
        # truth for appliance type. The LLM often *guesses* an appliance from a bare
        # model number; treat its appliance as user-stated only if the user's own
        # words (or an appliance option they just picked) actually support it.
        _ai_app = (extracted.get("appliance") or "").strip()
        _model_in_play = (verified_codes or {}).get("model_number") or (
            (memory.get("entities") or {}).get("model_number")
        )
        _part_in_play = (verified_codes or {}).get("part_number") or (
            (memory.get("entities") or {}).get("part_number")
        )
        _code_norms = {
            _norm_sku(c) for c in (_model_in_play, _part_in_play) if c
        }
        if _ai_app and _norm_sku(_ai_app) in _code_norms:
            logger.info(
                f"Dropped bogus appliance '{_ai_app}' matching SKU/model code."
            )
            extracted["appliance"] = None
        elif _ai_app and _model_in_play:
            _said = bool(
                detect_appliance_mention(user_message or "")
                or re.search(
                    r"\b(fridge|freezer|washing\s+machine|washer|dryer|dish\s?washer|"
                    r"stove|cooktop|oven|range|microwave|ice\s?maker|air\s?con\w*|a/?c)\b",
                    user_message or "",
                    re.I,
                )
                or memory.get("awaiting_field") == "appliance"
            )
            if not _said:
                logger.info(
                    f"Dropped AI-guessed appliance '{_ai_app}' — user did not state it; "
                    f"model {_model_in_play} subcate will decide."
                )
                extracted["appliance"] = None

        this_turn_entities = {**extracted}
        for key in ["part_number", "model_number"]:
            if verified_codes.get(key):
                this_turn_entities[key] = verified_codes[key]

        # -------------------------------------------------------------------
        # 4a. Separate compatibility flow: "Will part X fit model Y?"
        #     Only when the AI flagged THIS message as a compatibility
        #     question. Answers Yes/No from the catalog and returns; the
        #     normal flow below never runs for these messages.
        # -------------------------------------------------------------------
        if combined_result.get("is_compatibility_question"):
            _cf = run_compatibility_flow(
                memory,
                verified_codes,
                extracted,
                user_message=user_message,
                session_id=session_id,
            )
            if _cf:
                logger.info("Compatibility flow handled this turn (separate flow).")
                session["memory"] = memory
                _save_turn(
                    _cf["text"],
                    "compatibility",
                    _cf["products"],
                    [],
                    suggestions=[],
                )
                return jsonify(
                    {
                        "response": _cf["text"],
                        "intent": "product_search",
                        "stage": _cf["stage"],
                        "suggestions": [],
                        "products": _cf["products"],
                        "ai_suggestions": [],
                        "causes_grouped": [],
                        "final_products": _cf["final_products"],
                        "entities": _cf["entities"],
                    }
                )

        # -------------------------------------------------------------------
        # 4a+. Single-brand & store-catalog guard: if the user asks about a
        # brand this single-brand store doesn't sell, or an appliance/product
        # category absent from this store's Shopify catalog, respond warmly
        # with 2-3 dynamic parts/categories from this store instead of letting
        # the wrong brand/appliance enter search state.
        # -------------------------------------------------------------------
        _verified_in_cat = any(
            verified_codes.get(k) and is_code_verified_in_catalog(verified_codes[k])
            for k in ("model_number", "part_number")
        )
        if Config.has_active_shop() and not _verified_in_cat:
            _store_brand = Config.get_store_brand()
            _req_brand = (brand or extracted.get("brand") or "").strip()
            _req_app = (extracted.get("appliance") or "").strip()
            _brand_mismatch = bool(
                _store_brand
                and _req_brand
                and _store_brand.lower() not in _req_brand.lower()
            )
            _cat_role = (
                _check_store_category_dynamic(
                    _req_app,
                    user_message,
                    symptom=str(extracted.get("symptom") or ""),
                    session_id=session_id,
                    model="gpt-4o-mini",
                )
                if _req_app
                else "appliance"
            )
            if _cat_role == "part_only" and not _brand_mismatch:
                # Store sells e.g. mechanical 'WASHER' parts rather than washing-machine appliances.
                extracted["appliance"] = None
                this_turn_entities["appliance"] = None
                if isinstance(memory.get("entities"), dict):
                    _held_app_now = str(memory["entities"].get("appliance") or "").strip()
                    if _held_app_now.lower() == _req_app.lower():
                        memory["entities"]["appliance"] = None
                        memory.pop("appliance_from_model", None)
                if not combined_result.get("wants_other_parts"):
                    _cur_pts = list(extracted.get("part_type") or [])
                    if isinstance(_cur_pts, str):
                        _cur_pts = [_cur_pts]
                    if _req_app.lower() not in {str(p).strip().lower() for p in _cur_pts}:
                        _cur_pts.append(_req_app.lower())
                    extracted["part_type"] = _cur_pts
                    this_turn_entities["part_type"] = _cur_pts
                _sym_low = str(extracted.get("symptom") or "").strip().lower()
                if not _sym_low or _sym_low in (
                    "problem",
                    "issue",
                    "broken",
                    "not working",
                    "damaged",
                    "needs replacement",
                ):
                    extracted["symptom"] = None
                    this_turn_entities["symptom"] = None
                    if not combined_result.get("wants_other_parts"):
                        memory["intent"] = "product_search"
                        new_intent = "product_search"
                logger.info(
                    f"Store '{Config.get_active_shop_key()}' carries '{_req_app}' as a component part_type — "
                    f"cleared bogus appliance='{_req_app}', part_type={extracted.get('part_type')}."
                )
            _app_mismatch = bool(_req_app and _cat_role == "not_sold")
            if _brand_mismatch or _app_mismatch:
                _snap = get_store_catalog_snapshot()
                _store_name = get_shop_display_name() or _snap.get("store_name") or ""
                _oos = out_of_scope_store_reply(
                    user_message,
                    store_name=_store_name,
                    store_brand=_store_brand,
                    requested_brand=_req_brand if _brand_mismatch else "",
                    requested_appliance=_req_app if _app_mismatch else "",
                    snapshot=_snap,
                    session_id=session_id,
                    model=selected_model,
                )
                _oos_suggs = (
                    [{"question": _oos["question"], "options": _oos["options"]}]
                    if _oos.get("options")
                    else []
                )
                _save_turn(
                    _oos["message"],
                    "product_search",
                    [],
                    [],
                    suggestions=_oos_suggs,
                )
                return jsonify(
                    {
                        "response": _oos["message"],
                        "intent": "product_search",
                        "stage": memory.get("stage", "intake"),
                        "suggestions": _oos_suggs,
                        "products": [],
                        "ai_suggestions": [],
                        "final_products": [],
                        "causes_grouped": [],
                        "preview_causes": [],
                        "entities": memory["entities"],
                        "no_match_reply": True,
                    }
                )

        # -------------------------------------------------------------------
        # 4a++. Early unverified-model check: if the user just typed a model
        # code that does NOT exist in this store's Shopify catalog, stop right
        # here (do NOT store it in entities or dive deep into diagnosis) and
        # respond with a friendly AI message noting it wasn't found / may have
        # a typo. Skip for compatibility checks and label scans.
        # -------------------------------------------------------------------
        _awaiting_mdl = (
            memory.get("awaiting_field") == "model_number"
            or "model" in (memory.get("pending_question") or "").lower()
        )
        _cand_unverified_model = (verified_codes.get("model_number") or "").strip()
        if (
            not _cand_unverified_model
            and _awaiting_mdl
            and (verified_codes.get("part_number") or "").strip()
            and not is_code_verified_in_catalog(verified_codes["part_number"])
        ):
            _cand_unverified_model = verified_codes["part_number"].strip()

        _is_compat_ctx = bool(
            combined_result.get("is_compatibility_question")
            or _COMPAT_Q_RE.search(user_message or "")
            or memory.get("compat_check_model")
            or memory.get("compat_check_part")
        )
        if (
            Config.has_active_shop()
            and _cand_unverified_model
            and not _is_label_scan_message
            and not _is_compat_ctx
            and not order_in_progress
            and not is_code_verified_in_catalog(_cand_unverified_model)
            and not get_model_page_info(_cand_unverified_model)
            and not get_parts_for_model_blocking(_cand_unverified_model)
            and (
                user_message.strip() == _cand_unverified_model
                or len(_cand_unverified_model) >= 6
                or _awaiting_mdl
                or re.search(r"\bmodels?\b", user_message or "", re.I)
            )
        ):
            logger.info(
                f"Unverified model '{_cand_unverified_model}' not in {Config.get_active_shop_key()} catalog — prompting user cleanly instead of advancing flow."
            )
            return _build_unverified_model_response(
                _cand_unverified_model,
                memory["entities"],
                memory,
                _save_turn,
                user_message=user_message,
                session_id=session_id,
                selected_model=selected_model,
            )

        # -------------------------------------------------------------------
        # 4b. Context-switch detection & auto-application
        # -------------------------------------------------------------------
        # A model-derived appliance is a soft value: if the user now states a
        # (different) appliance, let theirs win quietly instead of tripping the
        # appliance_change wipe in detect_context_switch/merge_entities.
        # Appliance changed mid-chat: ask the user BEFORE the reset below wipes the old chat.
        _old_app_txt = (
            str((memory.get("entities") or {}).get("appliance") or "")
            .split("|")[0]
            .strip()
            .lower()
        )
        _new_app_txt = (
            str(extracted.get("appliance") or "").split("|")[0].strip().lower()
        )
        _has_chat_context = bool(
            memory.get("symptoms")
            or memory.get("qa_history")
            or (memory.get("entities") or {}).get("model_number")
            or (memory.get("entities") or {}).get("part_type")
            or (memory.get("entities") or {}).get("part_number")
        )
        logger.info(
            f"[SWITCH-ASK] old={_old_app_txt!r} new={_new_app_txt!r} "
            f"has_context={_has_chat_context} from_model={bool(memory.get('appliance_from_model'))}"
        )
        if (
            _old_app_txt
            and _new_app_txt
            and _old_app_txt != _new_app_txt
            and _has_chat_context
            and not memory.get("appliance_from_model")
            and not _identifier_confirmed  # model/part switch already confirmed
            and not _is_label_scan_message
            and memory.get("awaiting_field") != "appliance"
            and not (
                _COMPAT_Q_RE.search(user_message or "")
                and (verified_codes or {}).get("part_number")
            )
        ):
            memory["pending_context_switch"] = {
                "type": "appliance_change",
                "changed_fields": ["appliance"],
                "new_entities": {"appliance": _new_app_txt},
                "custom_ask": True,
                "original_message": user_message,
            }
            session["memory"] = memory
            _q = (
                f"You were working on your **{_old_app_txt}**, but now you're asking "
                f"about a **{_new_app_txt}**. Do you want to start fresh with the {_new_app_txt}?"
            )
            _opts = [
                f"Yes, start fresh with the {_new_app_txt}",
                "No, continue with the current one",
            ]
            _save_turn(
                _q,
                memory.get("intent") or "troubleshooting",
                [],
                [],
                suggestions=[{"question": _q, "options": _opts}],
            )
            return jsonify(
                {
                    "response": _q,
                    "intent": memory.get("intent") or "troubleshooting",
                    "stage": memory.get("stage", "diagnose"),
                    "context_switch_pending": True,
                    "suggestions": [{"question": _q, "options": _opts}],
                    "products": [],
                    "ai_suggestions": [],
                    "final_products": [],
                    "causes_grouped": [],
                    "preview_causes": memory.get("preview_causes") or [],
                    "entities": memory["entities"],
                }
            )

        reset_if_appliance_changed(memory, extracted, user_message)
        reset_if_model_appliance_differs(
            memory, extracted, verified_codes, user_message
        )
        reset_if_model_brand_differs(memory, extracted, verified_codes, user_message)
        # Part type requested (e.g. o-ring), no part/model held yet, bot had just
        # asked for the model number, and a part number arrives alone -> ask via
        # the same context-switch handshake instead of a silent reset.
        _ents_now = memory.get("entities") or {}
        _new_pn = ((verified_codes or {}).get("part_number") or "").strip()
        _held_types = _ents_now.get("part_type") or []
        if isinstance(_held_types, str):
            _held_types = [_held_types]
        if (
            _new_pn
            and _held_types
            and "model number" in (memory.get("pending_question") or "").lower()
            and not _ents_now.get("part_number")
            and not _ents_now.get("model_number")
            and not (verified_codes or {}).get("model_number")
            and not (extracted.get("appliance") or "").strip()
            and not _is_label_scan_message
            and not _COMPAT_Q_RE.search(user_message or "")
        ):
            _types_txt = ", ".join(_held_types)
            memory["pending_context_switch"] = {
                "type": "part_number_change",
                "changed_fields": ["part_number"],
                "new_entities": {"part_number": _new_pn},
                "custom_ask": True,
                "original_message": user_message,
            }
            session["memory"] = memory
            _q = context_switch_reply(
                "ask",
                {"held_part_types": _held_types, "new_part_number": _new_pn},
                session_id=session_id,
                fallback=f"Start fresh with part {_new_pn}, or keep looking for the {_types_txt}?",
            )
            _opts = [
                f"Yes, start fresh with {_new_pn}",
                f"No, continue with the {_types_txt}",
            ]
            _save_turn(
                _q,
                memory.get("intent") or "product_search",
                [],
                [],
                suggestions=[{"question": _q, "options": _opts}],
            )
            return jsonify(
                {
                    "response": _q,
                    "intent": memory.get("intent") or "product_search",
                    "stage": memory.get("stage", "intake"),
                    "context_switch_pending": True,
                    "suggestions": [{"question": _q, "options": _opts}],
                    "products": [],
                    "ai_suggestions": [],
                    "final_products": [],
                    "causes_grouped": [],
                    "preview_causes": memory.get("preview_causes") or [],
                    "entities": memory["entities"],
                }
            )

        reset_for_new_part_number(memory, extracted, verified_codes, user_message)

        _ext_app = (extracted.get("appliance") or "").strip().lower()
        _held_app = (
            ((memory.get("entities") or {}).get("appliance") or "").strip().lower()
        )
        if memory.get("appliance_from_model") and _ext_app and _ext_app != _held_app:
            memory["entities"]["appliance"] = None
            memory.pop("appliance_from_model", None)

        switch_info = detect_context_switch(memory, this_turn_entities, user_message)
        if switch_info and switch_info.get("type") != "part_incompatible":
            logger.info(
                f"Context switch detected: {switch_info['type']} | {switch_info['changed_fields']} — applying automatically."
            )
            memory = apply_context_switch(memory, switch_info)
            clear_model_number_unavailable(memory)  # different appliance -> ask afresh
            if new_intent and new_intent != "fallback":
                memory["intent"] = new_intent
            elif not memory.get("intent"):
                memory["intent"] = "troubleshooting"
            memory["pending_context_switch"] = None

        # -------------------------------------------------------------------
        # Part type addition/switch check:
        # User already had part_type in memory (e.g. 'door handle'), and now
        # asks for a different part_type (e.g. 'shelf'). Ask user if they want
        # to keep both or switch to only the new part type.
        # -------------------------------------------------------------------
        _ents_now = memory.get("entities") or {}
        _held_pts = _ents_now.get("part_type") or []
        if isinstance(_held_pts, str):
            _held_pts = [_held_pts]
        _held_norm = [p.strip().lower() for p in _held_pts if p and p.strip()]

        _ext_pts = extracted.get("part_type") or []
        if isinstance(_ext_pts, str):
            _ext_pts = [_ext_pts]
        _new_pts = [
            p.strip()
            for p in _ext_pts
            if p
            and p.strip()
            and not any(is_same_part_type(p.strip(), h) for h in _held_pts)
        ]

        _held_mentioned_in_ext = any(
            is_same_part_type(h, p) for h in _held_pts for p in _ext_pts
        )
        _has_search_context = bool(
            _ents_now.get("model_number")
            or _ents_now.get("appliance")
            or _ents_now.get("brand")
            or memory.get("stage") in ("show_products", "recommend_part", "results")
        )

        if (
            _held_norm
            and _new_pts
            and not _held_mentioned_in_ext
            and _has_search_context
            and not _is_label_scan_message
            and not _COMPAT_Q_RE.search(user_message or "")
            and not order_in_progress
        ):
            _held_txt = " and ".join([p.title() for p in _held_pts])
            _new_txt = " and ".join([p.title() for p in _new_pts])

            memory["pending_context_switch"] = {
                "type": "part_type_addition",
                "held_part_types": _held_pts,
                "new_part_types": _new_pts,
                "custom_ask": True,
                "original_message": user_message,
            }
            session["memory"] = memory

            _q = (
                f"You previously selected **{_held_txt}**, and now asked about **{_new_txt}**. "
                f"Would you like to keep both, or switch to only the {_new_txt}?"
            )
            _opts = [
                f"Keep both {_held_txt} and {_new_txt}",
                f"Only {_new_txt}",
            ]
            _save_turn(
                _q,
                memory.get("intent") or "product_search",
                [],
                [],
                suggestions=[{"question": _q, "options": _opts}],
            )
            return jsonify(
                {
                    "response": _q,
                    "intent": memory.get("intent") or "product_search",
                    "stage": memory.get("stage", "show_products"),
                    "context_switch_pending": True,
                    "suggestions": [{"question": _q, "options": _opts}],
                    "products": [],
                    "ai_suggestions": [],
                    "final_products": [],
                    "causes_grouped": [],
                    "preview_causes": memory.get("preview_causes") or [],
                    "entities": memory["entities"],
                }
            )

        memory = merge_entities(memory, extracted, source="ai")
        if verified_codes:
            memory = merge_entities(memory, verified_codes, source="verified")
        fill_part_type_from_part(memory)

        # validate_brand() is a direct regex match against BRAND_LIST — always
        # authoritative. Force-write it here so merge_entities' "don't overwrite"
        # guard can never silently keep a stale brand when the user says a new one.
        if brand:
            memory["entities"]["brand"] = brand
            logger.info(f"validate_brand force-applied: {brand}")
            memory.pop("brand_from_model", None)  # user-stated brand always wins
        # Persist the problem/symptom so the UI can show it as "Problem".
        # merge_entities doesn't keep this key, so write it explicitly.
        _sym = extracted.get("symptom")
        if isinstance(_sym, list):
            _sym = ", ".join(str(s).strip() for s in _sym if s)
        _sym = (_sym or "").strip()
        if _sym and not (memory["entities"].get("symptom") or "").strip():
            memory["entities"]["symptom"] = _sym
            logger.info(f"symptom stored: {_sym}")

        # Brand rule: user-stated brand (kept above) > vendor of the model's catalog
        # product > empty. A vendor-derived brand is refreshed if the model changes;
        # a brand the user stated is never replaced.
        _ents = memory["entities"]
        _model_now = (_ents.get("model_number") or "").strip()
        _cur_brand = (_ents.get("brand") or "").strip()
        _brand_is_code = bool(_cur_brand) and (
            _cur_brand.upper() == _model_now.upper()
            or (any(c.isdigit() for c in _cur_brand) and " " not in _cur_brand)
        )
        _derived_stale = bool(memory.get("brand_from_model")) and (
            memory.get("brand_from_model") != _model_now
        )
        if (
            _model_now
            and not brand
            and (not _cur_brand or _brand_is_code or _derived_stale)
        ):
            _vendor = get_model_brand(_model_now)
            if _vendor:
                _ents["brand"] = _vendor
                memory["brand_from_model"] = _model_now
                logger.info(
                    f"Brand derived from model {_model_now} via vendor: {_vendor}"
                )
            elif _brand_is_code or _derived_stale:
                _ents["brand"] = None
                memory.pop("brand_from_model", None)

        # Appliance rule (mirrors brand): user-stated appliance > the model's
        # `subcate` tag on its Shopify/Algolia Model product > empty. A model-derived
        # appliance is refreshed when the model changes; a user-stated one never is.
        _cur_app = (_ents.get("appliance") or "").strip()
        _app_src = memory.get("appliance_from_model")
        if extracted.get("appliance"):
            memory.pop("appliance_from_model", None)  # user-stated always wins
        elif _model_now and (not _cur_app or (_app_src and _app_src != _model_now)):
            _sub = get_model_appliance(_model_now)
            if _sub:
                if _app_src and _cur_app and _sub.lower() != _cur_app.lower():
                    # Model switched to a different appliance type: the old part_type
                    # and any pending question belong to the previous appliance.
                    if not extracted.get("part_type"):
                        _ents["part_type"] = []
                    memory["pending_options"] = []
                    for _k in (
                        "awaiting_field",
                        "pending_question",
                        "last_no_results_key",
                    ):
                        memory.pop(_k, None)
                    logger.info(
                        f"Appliance changed via model {_app_src} -> {_model_now}: "
                        f"'{_cur_app}' -> '{_sub}' — cleared stale part_type/pending question."
                    )
                _ents["appliance"] = _sub
                memory["appliance_from_model"] = _model_now
                logger.info(
                    f"Appliance derived from model {_model_now} via subcate: {_sub}"
                )
            elif _app_src:
                _ents["appliance"] = None
                memory.pop("appliance_from_model", None)

        # ---------------------------------------------------------------
        # 4c. Narrow last-resort part_type fallback.
        #     detect_intent_and_entities() was just given full pending-
        #     question context (see ai_services.py's pending_block), so it
        #     should already resolve free-text replies like "the washing
        #     basket" or "my basket is broken" correctly on its own. This
        #     only fires if the AI STILL came back with no part_type AND
        #     the user's reply is an exact (case-insensitive) match to one
        #     of the options the app itself offered last turn — i.e. a
        #     straight button click, never arbitrary free text — so it can
        #     never misfire on something like "actually I need a different
        #     model" or "what do you mean?".
        # ---------------------------------------------------------------
        if (
            memory.get("awaiting_field") == "part_type"
            and not memory["entities"].get("part_type")
            and memory.get("pending_options")
        ):
            _matched_option = next(
                (
                    opt
                    for opt in memory["pending_options"]
                    if opt.strip().lower() == user_message.strip().lower()
                ),
                None,
            )
            if _matched_option:
                logger.info(
                    f"Last-resort part_type match: '{_matched_option}' "
                    "(AI extraction returned none despite pending-question context; "
                    "exact option match)"
                )
                memory = merge_entities(
                    memory, {"part_type": _matched_option}, source="direct"
                )

    # -----------------------------------------------------------------------
    # 4c. Compute sample_models now that entities are fully populated
    # -----------------------------------------------------------------------
    _pref = None
    _pref_match = re.search(
        r"\b(?:starts?\s+with|starts?|prefix)\s+([A-Za-z0-9\-\/]{2,10})\b",
        user_message,
        re.IGNORECASE,
    )
    if _pref_match:
        _pref = _pref_match.group(1).strip()
    elif not memory["entities"].get("model_number"):
        _token_match = re.search(r"\b([A-Za-z]{1,4}\d{2,4})\b", user_message)
        if _token_match:
            _pref = _token_match.group(1).strip()

    _apply_single_store_brand(memory)

    _model_already_known = bool(memory["entities"].get("model_number"))
    _model_unavailable_now = "model_number_unavailable" in (memory.get("user_constraints") or [])
    if _model_already_known or _model_unavailable_now or bool(memory["entities"].get("part_number")):
        sample_models = []
    else:
        sample_models = get_sample_model_numbers(
            appliance=memory["entities"].get("appliance"),
            brand=memory["entities"].get("brand"),
            prefix=_pref,
            part_types=memory["entities"].get("part_type"),
            user_message=user_message,
        )
    # Ensure intent is never None or empty
    if not memory.get("intent"):
        memory["intent"] = "troubleshooting"

    # -----------------------------------------------------------------------
    # 4d. User cannot provide a model number ("I don't have it", damaged label…)
    #     Deterministic (regex) flow, existing flow untouched otherwise:
    #       warm reply -> brand -> appliance -> "where to find the model number"
    #       help (+ Scan option) -> normal symptom diagnosis / part suggestions.
    #     The model number is never asked for again.
    # -----------------------------------------------------------------------
    if not order_in_progress:
        # Check if user indicated they mistyped the previous model number
        _mistyped = bool(
            re.search(
                r"\b(?:typed|entered|wrote|gave|put)\s+(?:it\s+)?(?:wrong|wrongly|incorrectly|badly)\b|\bmis[-]?typed\b|\bwrong\s+model\b",
                user_message,
                re.IGNORECASE,
            )
        )
        if _mistyped:
            logger.info(
                f"User indicated mistyped model — clearing model_number {memory['entities'].get('model_number')!r}"
            )
            memory["entities"]["model_number"] = None

        _nm_ents = memory["entities"]
        _nm_declared_now = detect_no_model_number(user_message, memory)
        if _nm_declared_now:
            mark_model_number_unavailable(memory)
            memory["entities"]["model_number"] = None
            logger.info("User cannot provide a model number — no-model flow on.")

        _nm_model_known = bool((_nm_ents.get("model_number") or "").strip())
        if _nm_model_known:
            clear_model_number_unavailable(memory)  # a model was given / scanned
        elif not verified_codes.get("part_number"):
            if (
                model_number_unavailable(memory)
                and not (_nm_ents.get("part_number") or "").strip()
                and memory.get("intent") != "order_inquiry"
            ):
                _nm_flow = memory.setdefault("no_model_flow", {})
                _nm_brand = (_nm_ents.get("brand") or "").strip()
                _nm_app = (_nm_ents.get("appliance") or "").strip()
                _nm_step = None
                if not _nm_app and not _nm_flow.get("asked_appliance"):
                    _nm_step = "appliance"
                elif not _nm_brand and not _nm_flow.get("asked_brand"):
                    _nm_step = "brand"

                if _nm_step:
                    if memory.get("intent") in (None, "", "fallback"):
                        memory["intent"] = "troubleshooting"
                    if memory["intent"] == "troubleshooting" and memory.get(
                        "stage"
                    ) in (None, "", "intake"):
                        memory["stage"] = "diagnose"
                    if _nm_step == "appliance":
                        _nm_q = "Which product or appliance is this for?" if Config.get_store_brand() else "Which appliance is this for?"
                        _nm_opts = _store_appliance_options()
                        _nm_text = short_reply(
                            "The customer cannot find their model number. Reassure them "
                            "that is fine and ask which appliance type it is.",
                            {"brand": _nm_brand.title() if _nm_brand else ""},
                            session_id=session_id,
                            fallback="No problem, we can continue without the model number.",
                        )
                    else:
                        _nm_q = f"Which brand is your {_nm_app or 'appliance'}?"
                        _nm_opts = list(NO_MODEL_BRAND_OPTIONS)
                        _nm_text = short_reply(
                            "We are continuing without a model number and now need to know "
                            "the brand of this appliance.",
                            {"appliance": _nm_app or "appliance"},
                            session_id=session_id,
                            fallback="No problem, we can continue without the model number.",
                        )
                        if _nm_q not in memory["questions_asked"]:
                            memory["questions_asked"].append(_nm_q)
                    _nm_flow[f"asked_{_nm_step}"] = True
                    _nm_suggestions = [{"question": _nm_q, "options": _nm_opts}]
                    memory = track_pending_question(memory, _nm_suggestions)
                    memory["awaiting_field"] = _nm_step
                    session["memory"] = memory
                    _save_turn(
                        _nm_text,
                        memory["intent"],
                        [],
                        [],
                        suggestions=_nm_suggestions,
                    )
                    return jsonify(
                        {
                            "response": _nm_text,
                            "intent": memory["intent"],
                            "stage": memory.get("stage", "diagnose"),
                            "suggestions": _nm_suggestions,
                            "products": [],
                            "ai_suggestions": [],
                            "entities": memory["entities"],
                            "no_model_flow": True,
                        }
                    )

                # Brand + appliance are settled (or already asked once): show the
                # "where to find your model number" help once, then carry on with
                # the normal flow (which no longer asks for the model number).
                if _nm_brand and _nm_app and not _nm_flow.get("help_shown"):
                    _nm_flow["help_shown"] = True
                    memory["model_help_pending"] = True
                if _nm_declared_now:
                    memory["no_model_ack"] = True

    # -----------------------------------------------------------------------
    # 5. Post-merge intent override
    # -----------------------------------------------------------------------
    entities = memory["entities"]

    # 5a. Follow-up AFTER parts were already recommended in a troubleshooting
    # session ("i want more parts", "dishwasher is not working", "not starting"):
    # the message names no new part / model / part number, so it must NOT be
    # re-run as a product search of the same parts. Send it back to the
    # troubleshooting step (existing AI call) with a follow-up directive; the
    # stale part list is cleared so later turns stay in that flow until new
    # parts are recommended.
    _ex_now = locals().get("extracted") or {}
    _cr_now = locals().get("combined_result") or {}
    _names_item = (
        bool(_ex_now.get("part_type"))
        or bool((verified_codes or {}).get("model_number"))
        or bool((verified_codes or {}).get("part_number"))
    )
    if (
        memory.get("stage") in ("show_products", "recommend_part")
        and bool(memory.get("symptoms") or memory.get("qa_history"))
        and not _names_item
        and not order_in_progress
        and not _cr_now.get("is_compatibility_question")
        and memory.get("intent") in ("troubleshooting", "product_search", "fallback")
        and entities.get("model_number")
        and entities.get("part_type")
    ):
        _prior = list(memory.get("prior_recommended_parts") or [])
        _pt_now = entities.get("part_type") or []
        if isinstance(_pt_now, str):
            _pt_now = [_pt_now]
        for _pt in _pt_now:
            if _pt not in _prior:
                _prior.append(_pt)
        memory["prior_recommended_parts"] = _prior
        memory["followup_after_reco"] = True
        memory["intent"] = "troubleshooting"
        memory["stage"] = "diagnose"
        entities["part_type"] = []
        _new_sym = _ex_now.get("symptom")
        if isinstance(_new_sym, list):
            _new_sym = ", ".join(str(s).strip() for s in _new_sym if s)
        _new_sym = (_new_sym or "").strip()
        if (
            _new_sym
            and _new_sym.lower() != str(entities.get("symptom") or "").strip().lower()
        ):
            # A different problem: drop the old problem's Q&A and cause preview (keep brand/model answers)
            memory["qa_history"] = [
                qa
                for qa in (memory.get("qa_history") or [])
                if any(
                    k in (qa.get("question") or "").lower()
                    for k in ("brand", "model number", "model #")
                )
            ]
            memory["preview_causes"] = []
            memory["preview_key"] = None
        if _new_sym:
            entities["symptom"] = _new_sym
        logger.info(
            "Follow-up after recommendation → troubleshooting "
            f"(prior parts: {_prior}, new symptom: {_new_sym or 'none'})"
        )

    # A new PROBLEM ("dryer is not working") right after a part search: the part we
    # just searched is not part of it, so drop it before diagnosing.
    if (
        not order_in_progress
        and memory.get("intent") == "troubleshooting"
        and _ex_now.get("symptom")
        and not _names_item
        and entities.get("part_type")
        and memory.get("stage") in ("show_products", "recommend_part")
    ):
        logger.info(
            f"New problem after a part search: clearing part_type {entities.get('part_type')}"
        )
        entities["part_type"] = []

    if entities.get("model_number") and entities.get("part_type"):
        if memory["intent"] != "product_search":
            logger.info(
                "Intent overridden → product_search (model + part_type both known)"
            )
            memory["intent"] = "product_search"

    # A part number verified in THIS message means the user already knows what to
    # buy: go straight to results, never into brand/model/symptom questions.
    if (
        verified_codes.get("part_number")
        and entities.get("part_number")
        and not order_in_progress
        and memory["intent"] not in ("product_search", "order_inquiry")
    ):
        logger.info(
            f"Intent overridden → product_search (part number "
            f"{entities.get('part_number')} given this turn)"
        )
        memory["intent"] = "product_search"
        memory["stage"] = "show_products"

    # -----------------------------------------------------------------------
    # 6. Route by intent
    # -----------------------------------------------------------------------
    intent = memory["intent"]
    entities = memory["entities"]
    products: list = []

    # ===== FALLBACK =====
    if intent == "fallback":
        # ----------------------------------------------------------------
        # If the user mentioned a brand (or any partial entity like appliance
        # or part_type), don't dead-end them — pivot to product_search and
        # ask follow-up questions to gather the missing details.
        # ----------------------------------------------------------------
        # Check both persisted memory AND what was extracted this turn,
        # because merge_entities has not yet run when we reach this block.
        has_partial_entity = bool(
            entities.get("brand")
            or extracted.get("brand")
            or entities.get("appliance")
            or extracted.get("appliance")
            or entities.get("part_type")
            or extracted.get("part_type")
            or entities.get("model_number")
            or entities.get("part_number")
        )

        if has_partial_entity:
            logger.info(
                "Fallback with partial entities detected — pivoting to product_search "
                f"(brand={entities.get('brand')}, appliance={entities.get('appliance')}, "
                f"part_type={entities.get('part_type')})"
            )
            memory["intent"] = "product_search"
            memory["stage"] = "refine"
            session["memory"] = memory

            # Delegate to product_search_ai to generate the right follow-up question(s)
            ai_result = product_search_ai(
                memory,
                user_message,
                sample_models,
                session_id=session_id,
                message_id=None,
                model=selected_model,
            )
            memory = merge_entities(memory, ai_result.get("entities") or {})
            if ai_result.get("stage"):
                memory["stage"] = ai_result["stage"]
            session["memory"] = memory

            response_text = ai_result.get("response") or (
                f"Sure, I can help you find the right part! "
                f"Could you tell me a bit more about what you need?"
            )
            suggestions = ai_result.get("suggestions") or []
            memory = track_pending_question(memory, suggestions)
            session["memory"] = memory

            _save_turn(response_text, "product_search", [], [], suggestions=suggestions)
            return jsonify(
                {
                    "response": response_text,
                    "intent": "product_search",
                    "stage": memory["stage"],
                    "suggestions": suggestions,
                    "products": [],
                    "ai_suggestions": [],
                    "entities": memory["entities"],
                }
            )

        # No entity context at all — genuine fallback
        fallback_text = (
            "I'm here to help with appliance troubleshooting and finding OEM parts. "
            f"For anything else, please contact our support team:\n\n{_support_contact_block()}"
        )
        session["memory"] = memory
        _save_turn(fallback_text, "fallback", [], [], suggestions=[])
        return jsonify(
            {
                "response": fallback_text,
                "intent": "fallback",
                "suggestions": [],
                "products": [],
                "ai_suggestions": [],
                "entities": entities,
            }
        )

    # ===== TROUBLESHOOTING =====
    if intent == "troubleshooting":
        # Record Q&A turn history if a question was previously asked
        questions_asked = memory.get("questions_asked") or []
        # (a follow-up after recommendations is not an answer to the last question)
        if (
            questions_asked
            and not memory.get("followup_after_reco")
            and not memory.get("explanation_turn")
        ):
            last_q = questions_asked[-1]
            qa_history = memory.setdefault("qa_history", [])
            qa_history.append({"question": last_q, "answer": user_message})

        ai_result = troubleshoot_ai(
            memory,
            user_message,
            sample_models,
            session_id=session_id,
            model=selected_model,
        )
        logger.info(f"Troubleshoot AI result: {ai_result}")
        memory.pop("followup_after_reco", None)  # one-turn directive
        memory.pop("explanation_turn", None)
        _direct = (ai_result.get("direct_answer") or "").strip()
        if _direct:
            ai_result["response"] = (
                f"{_direct}\n\n{(ai_result.get('response') or '').strip()}"
            ).strip()

        memory = merge_entities(memory, ai_result.get("entities") or {})

        # Likely-causes preview for the left panel (shown before a model number
        # is known). Rebuilt only when appliance/symptom change; never blocks the flow.
        try:
            _pv_app = (memory["entities"].get("appliance") or "").strip()
            _pv_sym = (memory["entities"].get("symptom") or "").strip()
            _pv_ans = [
                f"Q: {qa.get('question', '')} A: {qa.get('answer', '')}"
                for qa in (memory.get("qa_history") or [])
                if not any(
                    k in (qa.get("question") or "").lower()
                    for k in ("brand", "model number", "model #", "appliance")
                )
                and (qa.get("answer") or "").strip().lower() not in ("", "skip")
            ][-6:]
            _pv_key = f"{_pv_app.lower()}|{_pv_sym.lower()}|{'|'.join(_pv_ans).lower()}"
            if _pv_app and _pv_sym:
                if memory.get("preview_key") != _pv_key:
                    memory["preview_causes"] = (
                        likely_causes_preview(
                            _pv_app,
                            _pv_sym,
                            session_id=session_id,
                            answers=_pv_ans,
                            previous=memory.get("preview_causes"),
                        )
                        or memory.get("preview_causes")
                        or []
                    )
                    memory["preview_key"] = _pv_key
            else:
                memory["preview_causes"] = []
                memory["preview_key"] = None
        except Exception as _pv_exc:
            logger.warning(f"likely_causes_preview failed: {_pv_exc}")
        raw_likely_parts = ai_result.get("likely_parts") or []
        appliance = memory.get("entities", {}).get("appliance")
        likely_parts = filter_parts_by_appliance(appliance, raw_likely_parts)

        if likely_parts:
            memory["entities"]["part_type"] = list(dict.fromkeys(likely_parts))

        for q in ai_result.get("questions") or []:
            q_text = q.get("question", "")
            if q_text and q_text not in memory["questions_asked"]:
                memory["questions_asked"].append(q_text)
            options = q.get("options") or []
            if isinstance(options, list):
                cleaned_opts = [
                    str(opt) for opt in options if str(opt).strip().lower() != "other"
                ]
                cleaned_opts.append("Other")
                q["options"] = cleaned_opts

        suggestions_to_return = ai_result.get("questions") or []

        if memory.get("stage") in ("diagnose", "analyze"):
            memory["diagnostic_round"] += 1

        if ai_result.get("stage"):
            memory["stage"] = ai_result["stage"]

        model_number = memory["entities"].get("model_number")
        part_types = memory["entities"].get("part_type") or []
        if isinstance(part_types, str):
            part_types = [part_types]

        causes_raw = ai_result.get("causes") or []
        how_to_fix = ai_result.get("how_to_fix") or []
        if len(causes_raw) > len(likely_parts):
            causes_raw = causes_raw[: len(likely_parts)]
        if len(how_to_fix) > len(likely_parts):
            how_to_fix = how_to_fix[: len(likely_parts)]

        if model_number and part_types and memory["stage"] == "recommend_part":
            logger.info(
                "Switching intent → product_search (have model + part_type and recommend_part stage)."
            )
            memory["intent"] = "product_search"
            memory["stage"] = "show_products"
            symptom_context = ", ".join(memory.get("symptoms") or [])
            products, search_msg, ai_suggestions = run_product_search(
                memory["entities"],
                session_id=session_id,
                selected_model=selected_model,
                memory=memory,
                symptom_context=symptom_context,
            )
            session["memory"] = memory

            diag_text = md_to_html((ai_result.get("response") or "").strip())
            if not products and not ai_suggestions:
                full_response = diag_text or search_msg
            elif diag_text:
                full_response = f"{diag_text}\n\n{search_msg}"
            else:
                full_response = search_msg

            _save_turn(
                full_response,
                "product_search",
                products,
                ai_suggestions,
                suggestions=[],
            )
            causes_grouped = build_causes_with_products(
                causes_raw, products, ai_suggestions, how_to_fix
            )
            final_products = build_final_recommendations(
                memory["entities"], products, ai_suggestions, causes_grouped, how_to_fix
            )
            return jsonify(
                {
                    "response": full_response,
                    "intent": "product_search",
                    "stage": "show_products",
                    "suggestions": [],
                    "products": products,
                    "ai_suggestions": ai_suggestions,
                    "final_products": final_products,
                    "entities": memory["entities"],
                    "causes": causes_raw,
                    "causes_grouped": causes_grouped,
                    "likely_parts": likely_parts,
                }
            )

        session["memory"] = memory
        resp_text = ai_result.get("response", "")
        # Model number unknown: parts are symptom-based leads, not verified for a model.
        _no_model_mode = model_number_unavailable(memory) and not model_number
        # the part cards carry their own "check your model before ordering" note
        _save_turn(
            resp_text, "troubleshooting", [], [], suggestions=suggestions_to_return
        )

        ai_suggestions: list = []
        causes_grouped: list = []
        if (
            causes_raw
            and likely_parts
            and memory["stage"] in ("recommend_part", "analyze")
            and (NO_MODEL_SHOW_GENERIC_PARTS or not _no_model_mode)
        ):
            symptom_context = ", ".join(memory.get("symptoms") or [])
            ai_suggestions, causes_grouped = generate_causes_ai_suggestions(
                memory["entities"],
                causes_raw,
                likely_parts,
                session_id=session_id,
                message_id=None,
                selected_model=selected_model,
                symptom_context=symptom_context,
                how_to_fix=how_to_fix,
            )

        final_products = build_final_recommendations(
            memory["entities"], [], ai_suggestions, causes_grouped, how_to_fix
        )

        # No model number: show the suggested part types from OUR store (generic
        # search), flagged "check your model before ordering". Model-known flows
        # are not affected.
        if (
            _no_model_mode
            and memory.get("stage") == "recommend_part"
            and likely_parts
            and not final_products
        ):
            try:
                final_products = suggest_parts_without_model(
                    memory["entities"].get("appliance") or "",
                    memory["entities"].get("brand") or "",
                    likely_parts,
                    ", ".join(memory.get("symptoms") or [])
                    or (memory["entities"].get("symptom") or ""),
                )
                if final_products:
                    _remember_shown_parts(memory, final_products)
                    session["memory"] = memory
                    causes_grouped = []  # flat card grid instead of empty cause groups
                    ai_suggestions = []
            except Exception as _nm_exc:
                logger.warning(f"suggest_parts_without_model failed: {_nm_exc}")
        return jsonify(
            {
                "response": resp_text,
                "intent": "troubleshooting",
                "stage": memory["stage"],
                "suggestions": suggestions_to_return,
                "products": [],
                "ai_suggestions": ai_suggestions,
                "final_products": final_products,
                "entities": memory["entities"],
                "causes": causes_raw,
                "causes_grouped": causes_grouped,
                "likely_parts": likely_parts,
                "preview_causes": memory.get("preview_causes") or [],
            }
        )

    # ===== PRODUCT SEARCH =====
    if intent == "product_search":
        _wants_other_for_model = bool(entities.get("model_number")) and (
            bool(_cr_now.get("wants_other_parts"))
            or (
                bool(_cr_now.get("wants_more_options"))
                and not (extracted.get("part_type") or [])
                and not (verified_codes or {}).get("part_number")
            )
        )
        if _wants_other_for_model:
            _excluded_pts = list(entities.get("part_type") or [])
            entities["part_type"] = []
            entities["part_number"] = None
            memory["entities"] = entities
            products, causes_grouped, final_products, response_text = (
                _handle_other_model_parts(
                    entities, memory, _excluded_pts, session_id=session_id
                )
            )
            memory["stage"] = "show_products"
            memory = track_pending_question(memory, [])
            session["memory"] = memory
            _save_turn(
                response_text,
                "product_search",
                products,
                [],
                suggestions=[],
            )
            return jsonify(
                {
                    "response": response_text,
                    "intent": "product_search",
                    "stage": "show_products",
                    "suggestions": [],
                    "products": products,
                    "ai_suggestions": [],
                    "causes_grouped": causes_grouped,
                    "final_products": final_products,
                    "entities": entities,
                }
            )

        has_part_number = bool(entities.get("part_number"))
        has_model_and_part = bool(entities.get("model_number")) and bool(
            entities.get("part_type")
        )

        if has_part_number or has_model_and_part:
            products, response_text, ai_suggestions = run_product_search(
                entities,
                session_id=session_id,
                selected_model=selected_model,
                memory=memory,
                user_message=user_message,
            )

            products, response_text, ai_suggestions = apply_compat_verdict(
                memory, entities, products, response_text, ai_suggestions
            )

            causes_grouped, final_products, ai_suggestions, response_text = (
                _finalize_product_response(
                    response_text,
                    entities,
                    memory,
                    products,
                    ai_suggestions,
                    session_id=session_id,
                    update_db=False,
                )
            )

            memory["stage"] = "show_products"
            session["memory"] = memory
            _save_turn(
                response_text,
                "product_search",
                products,
                ai_suggestions,
                suggestions=[],
            )

            if not products and not ai_suggestions and not final_products:
                return jsonify(
                    {
                        "response": response_text,
                        "intent": "product_search",
                        "stage": "show_products",
                        "suggestions": [],
                        "products": [],
                        "ai_suggestions": [],
                        "causes_grouped": [],
                        "final_products": [],
                        "entities": entities,
                    }
                )

            return jsonify(
                {
                    "response": response_text,
                    "intent": "product_search",
                    "stage": "show_products",
                    "suggestions": [],
                    "products": products,
                    "ai_suggestions": ai_suggestions,
                    "causes_grouped": causes_grouped,
                    "final_products": final_products,
                    "entities": entities,
                }
            )

        # No model number (user can't provide it) but we know the part: give
        # general OEM leads instead of asking for the model again.
        _nm_parts = entities.get("part_type") or []
        if isinstance(_nm_parts, str):
            _nm_parts = [_nm_parts]
        if (
            model_number_unavailable(memory)
            and _nm_parts
            and not entities.get("model_number")
            and not has_part_number
        ):
            _nm_parts = list(dict.fromkeys(_nm_parts))
            _nm_shown = list(memory.get("nm_shown_parts") or [])
            if _nm_shown and (
                _cr_now.get("wants_more_options") or _cr_now.get("wants_other_parts")
            ):
                _more_snap = get_store_catalog_snapshot() if Config.has_active_shop() else {}
                _more = suggest_other_parts(
                    entities.get("appliance") or "",
                    entities.get("brand") or "",
                    ", ".join(memory.get("symptoms") or [])
                    or (entities.get("symptom") or ""),
                    _nm_shown,
                    store_name=(_more_snap.get("store_name") or ""),
                    store_collections=(_more_snap.get("collections") or []),
                    store_part_types=(_more_snap.get("part_types") or []),
                    session_id=session_id,
                )
                if _more:
                    _nm_parts = _more
                    entities["part_type"] = _more
            memory["nm_shown_parts"] = list(dict.fromkeys(_nm_shown + _nm_parts))
            _nm_causes = [
                f"**{pt.title()}** — Replacement component for your appliance."
                for pt in _nm_parts
            ]
            _nm_ai: list = []
            _nm_grouped = build_causes_with_products(_nm_causes, [], [])
            _nm_store: list = []
            if NO_MODEL_SHOW_GENERIC_PARTS:
                # our own store first (same lookup the troubleshooting no-model flow uses)
                try:
                    _nm_store = suggest_parts_without_model(
                        entities.get("appliance") or "",
                        entities.get("brand") or "",
                        _nm_parts,
                        ", ".join(memory.get("symptoms") or [])
                        or (entities.get("symptom") or ""),
                    )
                    if _nm_store:
                        _remember_shown_parts(memory, _nm_store)
                except Exception as _nm_exc:
                    logger.warning(f"suggest_parts_without_model failed: {_nm_exc}")
                if not _nm_store:  # nothing in our store: fall back to web leads
                    _nm_ai, _nm_grouped = generate_causes_ai_suggestions(
                        entities,
                        _nm_causes,
                        _nm_parts,
                        session_id=session_id,
                        message_id=None,
                        selected_model=selected_model,
                    )
            _nm_device = (
                " ".join(
                    filter(
                        None,
                        [
                            (entities.get("brand") or "").title(),
                            entities.get("appliance") or "",
                        ],
                    )
                ).strip()
                or "appliance"
            )
            _nm_parts_txt = ", ".join(clean_part_type_display(p) for p in _nm_parts)
            _is_expl = bool(
                _cr_now.get("is_explanation_question")
                or re.search(
                    r"\b(where|look|sticker|label|explain|words|image|photo|picture|how|why|which|location|find)\b",
                    user_message,
                    re.IGNORECASE,
                )
            )
            if _is_expl:
                _nm_resp = short_reply(
                    f"The customer is asking a direct question about where to look for the sticker/label, how to check it, or about their {entities.get('appliance') or 'appliance'}. "
                    f"Customer message: '{user_message}'. Answer their question directly, warmly, and concisely in 1-2 helpful sentences. "
                    f"If asking where the sticker is on a refrigerator, explain that it is inside the fresh food compartment on the upper left wall, or on the exterior left side near the front.",
                    {"appliance": _nm_device, "question": user_message},
                    session_id=session_id,
                    fallback=f"On a {entities.get('appliance') or 'refrigerator'}, the model sticker is typically inside the main compartment on the upper left wall, or on the exterior left side.",
                )
            else:
                _nm_resp = short_reply(
                    "We are showing parts from our store for the customer's request. Say so in one "
                    "sentence and note that without a model number we cannot confirm they fit, "
                    "so they should check before ordering.",
                    {"parts": _nm_parts_txt, "appliance": _nm_device},
                    session_id=session_id,
                    fallback=f"{_nm_parts_txt} for your {_nm_device}. Please check fit before ordering.",
                )
            _nm_final = _nm_store or build_final_recommendations(
                entities, [], _nm_ai, _nm_grouped
            )
            if _nm_store:
                _nm_grouped = (
                    []
                )  # flat card grid, flagged "check your model before ordering"
            if not _nm_final:
                _nm_resp = (
                    f"I couldn't find a **{_nm_parts_txt}** for your {_nm_device} in our "
                    "store without the model number. Tap **📷 Scan** to photograph the "
                    "label, or send me the model number and I'll match the exact part."
                )
            memory["stage"] = "show_products"
            memory = track_pending_question(memory, [])
            session["memory"] = memory
            _save_turn(_nm_resp, "product_search", [], _nm_ai, suggestions=[])
            return jsonify(
                {
                    "response": _nm_resp,
                    "intent": "product_search",
                    "stage": "show_products",
                    "suggestions": [],
                    "products": [],
                    "ai_suggestions": _nm_ai,
                    "causes_grouped": _nm_grouped,
                    "final_products": _nm_final,
                    "entities": entities,
                    "no_model_flow": True,
                }
            )
            # Model known, bot just asked for the part type, and the reply was not
        # understood as one: check it against the part types this model really
        # has. Continue with it, or answer plainly that we don't have it,
        # instead of asking the same question again.
        _e = memory.get("entities") or {}
        if (
            _e.get("model_number")
            and not _e.get("part_type")
            and not _e.get("part_number")
            and not (verified_codes or {}).get("model_number")
            and not (verified_codes or {}).get("part_number")
            and "part" in (memory.get("pending_question") or "").lower()
        ):
            try:
                _mp = get_parts_for_model_blocking(_e["model_number"])
                _types = sorted(
                    {
                        str(p.get("part_type") or "").strip()
                        for p in _mp
                        if p.get("part_type")
                    }
                )
                if _types:
                    _m = match_part_request(
                        user_message, _e, _types[:80], session_id=session_id
                    )

                    if _m["kind"] == "match" and _m["part_type"]:
                        memory["entities"]["part_type"] = [_m["part_type"]]
                    elif _m["kind"] == "not_found":
                        _nf = short_reply(
                            "The customer asked for something that is not one of the part types "
                            "we have for their model. Say plainly that we do not have it for "
                            "this model. Do not ask a question.",
                            {
                                "requested": user_message,
                                "brand": _e.get("brand"),
                                "appliance": _e.get("appliance"),
                                "model_number": _e.get("model_number"),
                            },
                            session_id=session_id,
                            fallback="We don't have that for your model.",
                        )
                        session["memory"] = memory
                        _save_turn(_nf, "product_search", [], [], suggestions=[])
                        return jsonify(
                            {
                                "response": _nf,
                                "intent": "product_search",
                                "stage": memory.get("stage", "refine"),
                                "suggestions": [],
                                "products": [],
                                "ai_suggestions": [],
                                "final_products": [],
                                "entities": memory["entities"],
                                "no_match_reply": True,
                            }
                        )
            except Exception as _pr_exc:
                logger.warning(f"part request match failed: {_pr_exc}")
        ai_result = product_search_ai(
            memory,
            user_message,
            sample_models,
            session_id=session_id,
            model=selected_model,
        )
        logger.info(f"Product search AI result: {ai_result}")

        memory = merge_entities(memory, ai_result.get("entities") or {})
        if ai_result.get("stage"):
            memory["stage"] = ai_result["stage"]

        entities = memory["entities"]
        has_part_number = bool(entities.get("part_number"))
        has_model_and_part = bool(entities.get("model_number")) and bool(
            entities.get("part_type")
        )

        if has_part_number or has_model_and_part:
            products, response_text, ai_suggestions = run_product_search(
                entities,
                session_id=session_id,
                selected_model=selected_model,
                memory=memory,
            )
            causes_grouped, final_products, ai_suggestions, response_text = (
                _finalize_product_response(
                    response_text,
                    entities,
                    memory,
                    products,
                    ai_suggestions,
                    session_id=session_id,
                    update_db=False,
                )
            )
            memory["stage"] = "show_products"
            memory = track_pending_question(memory, [])
            session["memory"] = memory
            _save_turn(
                response_text,
                "product_search",
                products,
                ai_suggestions,
                suggestions=[],
            )
            return jsonify(
                {
                    "response": response_text,
                    "intent": "product_search",
                    "stage": "show_products",
                    "suggestions": [],
                    "products": products,
                    "ai_suggestions": ai_suggestions,
                    "causes_grouped": causes_grouped,
                    "final_products": final_products,
                    "entities": entities,
                }
            )

        _unverified_res = _unverified_model_reply_if_missing(
            entities, memory, _save_turn
        )
        if _unverified_res is not None:
            return _unverified_res

        memory = track_pending_question(memory, ai_result.get("suggestions") or [])
        session["memory"] = memory
        resp_text = ai_result.get("response", "")
        _save_turn(
            resp_text,
            "product_search",
            [],
            [],
            suggestions=ai_result.get("suggestions") or [],
        )
        return jsonify(
            {
                "response": resp_text,
                "intent": "product_search",
                "stage": memory["stage"],
                "suggestions": ai_result.get("suggestions") or [],
                "products": [],
                "ai_suggestions": [],
                "entities": entities,
            }
        )

    # ===== ORDER INQUIRY =====
    if intent == "order_inquiry":
        _op_text = order_support_reply(
            user_message, _support_contact_text(), session_id=session_id
        )
        _save_turn(_op_text, "order_inquiry", [], [], suggestions=[])
        return jsonify(
            {
                "response": _op_text,
                "intent": "order_inquiry",
                "stage": memory.get("stage", "intake"),
                "suggestions": [],
                "products": [],
                "ai_suggestions": [],
                "entities": {},
            }
        )
        order_stage = memory.get("stage", "intake")  # legacy, unreachable

        # Stage 1: first entry — ask for email
        if order_stage not in ("order_ask_email", "order_ask_price", "order_lookup"):
            memory["stage"] = "order_ask_email"
            response_text = (
                "I'd be happy to help you check your order status! 🛒\n\n"
                "To look up your order securely, I'll need to verify a couple of details.\n\n"
                "**What is the email address used when placing the order?**"
            )
            session["memory"] = memory
            _save_turn(response_text, "order_inquiry", [], [], suggestions=[])
            return jsonify(
                {
                    "response": response_text,
                    "intent": "order_inquiry",
                    "stage": "order_ask_email",
                    "suggestions": [],
                    "products": [],
                    "ai_suggestions": [],
                    "entities": entities,
                }
            )

        # Stage 2: capture email & ask for order price for confirmation
        if order_stage == "order_ask_email":
            email_candidate = user_message.strip()
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email_candidate):
                response_text = (
                    "That doesn't look like a valid email address. "
                    "Could you please re-enter the **email address** used when placing your order?"
                )
                session["memory"] = memory
                _save_turn(response_text, "order_inquiry", [], [], suggestions=[])
                return jsonify(
                    {
                        "response": response_text,
                        "intent": "order_inquiry",
                        "stage": "order_ask_email",
                        "suggestions": [],
                        "products": [],
                        "ai_suggestions": [],
                        "entities": entities,
                    }
                )

            memory["order_customer_email"] = email_candidate
            memory["stage"] = "order_ask_price"
            response_text = (
                f"Thanks! 👍\n\n"
                "For security, could you please confirm the **total price of your order** "
                "(e.g. $45.99)?"
            )
            session["memory"] = memory
            _save_turn(response_text, "order_inquiry", [], [], suggestions=[])
            return jsonify(
                {
                    "response": response_text,
                    "intent": "order_inquiry",
                    "stage": "order_ask_price",
                    "suggestions": [],
                    "products": [],
                    "ai_suggestions": [],
                    "entities": entities,
                }
            )

        # Stage 3: capture price, verify, then query Shopify
        if order_stage == "order_ask_price":
            price_input = user_message.strip()
            logger.info(f"Price input: {price_input}")

            price_match = re.search(r"[\d]+(?:[.,]\d+)?", price_input.replace(",", "."))
            if not price_match:
                response_text = (
                    "I couldn't read that as a price. "
                    "Please enter the **order total** (e.g. 45.99 or $45.99)."
                )
                session["memory"] = memory
                _save_turn(response_text, "order_inquiry", [], [], suggestions=[])
                return jsonify(
                    {
                        "response": response_text,
                        "intent": "order_inquiry",
                        "stage": "order_ask_price",
                        "suggestions": [],
                        "products": [],
                        "ai_suggestions": [],
                        "entities": entities,
                    }
                )

            memory["order_price"] = price_match.group(0)
            memory["stage"] = "order_lookup"
            session["memory"] = memory

            logger.info(
                f"Looking up Shopify orders for email='{memory['order_customer_email']}' "
                f"price_confirmation='{memory['order_price']}'"
            )
            shopify_result = lookup_shopify_orders_graphql(
                customer_email=memory["order_customer_email"],
            )

            if shopify_result.get("found") and shopify_result.get("orders"):
                entered_price = float(memory["order_price"])
                matched_orders = [
                    o
                    for o in shopify_result["orders"]
                    if abs(float(o.get("total_price") or 0) - entered_price) < 1.0
                ]
                if not matched_orders:
                    response_text = (
                        "⚠️ The order price you entered doesn't match what we have on file.\n\n"
                        f"Please double-check the total and try again, or contact our support team:\n{_support_contact_block()}"
                    )
                    memory["stage"] = "order_ask_price"
                    session["memory"] = memory
                    _save_turn(response_text, "order_inquiry", [], [], suggestions=[])
                    return jsonify(
                        {
                            "response": response_text,
                            "intent": "order_inquiry",
                            "stage": "order_ask_price",
                            "suggestions": [],
                            "products": [],
                            "ai_suggestions": [],
                            "entities": entities,
                        }
                    )
                shopify_result["orders"] = matched_orders

            display_name = memory["order_customer_email"]
            response_text = format_order_response(shopify_result, display_name)

            session["memory"] = memory
            _save_turn(response_text, "order_inquiry", [], [], suggestions=[])
            return jsonify(
                {
                    "response": response_text,
                    "intent": "order_inquiry",
                    "stage": "order_lookup",
                    "suggestions": [],
                    "products": [],
                    "ai_suggestions": [],
                    "entities": entities,
                    "order_data": shopify_result.get("orders", []),
                }
            )

        # Already completed lookup — handle follow-up questions
        lower_msg = user_message.lower()
        if any(
            kw in lower_msg
            for kw in ["another", "different order", "check again", "new order"]
        ):
            memory["order_customer_name"] = None
            memory["order_customer_email"] = None
            memory["order_price"] = None
            memory["stage"] = "order_ask_email"
            response_text = "Sure! Let's look up a different order.\n\n**What is the email address used for that order?**"
            session["memory"] = memory
            _save_turn(response_text, "order_inquiry", [], [], suggestions=[])
            return jsonify(
                {
                    "response": response_text,
                    "intent": "order_inquiry",
                    "stage": "order_ask_email",
                    "suggestions": [],
                    "products": [],
                    "ai_suggestions": [],
                    "entities": entities,
                }
            )

        response_text = (
            "I've already pulled up the order details above. "
            f"If you need further assistance, please contact us:\n\n{_support_contact_block()}"
        )
        session["memory"] = memory
        _save_turn(response_text, "order_inquiry", [], [], suggestions=[])
        return jsonify(
            {
                "response": response_text,
                "intent": "order_inquiry",
                "stage": "order_lookup",
                "suggestions": [],
                "products": [],
                "ai_suggestions": [],
                "entities": entities,
            }
        )

    # Should never reach here
    return jsonify({"error": "Unknown intent."}), 500


@app.route("/chat", methods=["POST"])
def chat():
    """Runs the normal chat pipeline (_chat_core) and, on the turn where the
    'no model number' flow decided to show the 'where to find your model
    number' help, adds a `model_help` payload so the UI can render it."""
    shop_err = _require_active_shop()
    if shop_err:
        return shop_err
    inner = _chat_core()
    mem = session.get("memory")
    if not isinstance(mem, dict):
        return _attach_chat_state(inner)
    help_pending = mem.pop("model_help_pending", None)
    had_ack = mem.pop("no_model_ack", None)
    if help_pending is None and had_ack is None:
        return _attach_chat_state(inner)
    session["memory"] = mem
    if not help_pending:
        return _attach_chat_state(inner)
    resp_obj, status_code = inner if isinstance(inner, tuple) else (inner, 200)
    try:
        data = resp_obj.get_json()
    except Exception:
        return _attach_chat_state(inner)
    if status_code != 200 or not isinstance(data, dict):
        return _attach_chat_state(inner)
    ents = mem.get("entities") or {}
    data["model_help"] = {
        "appliance": ents.get("appliance"),
        "brand": ents.get("brand"),
    }
    data["no_model_flow"] = True
    return _attach_chat_state((jsonify(data), status_code))


@app.route("/chat-verified", methods=["POST"])
def chat_verified():
    """
    Thin AI-verification wrapper around the existing /chat pipeline.

    IMPORTANT: this does NOT reimplement or duplicate any of chat()'s logic
    (intent detection, product search, compatibility, availability, order
    lookup, etc.) — it calls chat() directly, in-process, as a normal
    Python function. Because we're still inside the same Flask request
    context (setup_session() already ran as this request's before_request),
    `request` and `session` inside chat() resolve to THIS request/session,
    so calling it this way is equivalent to the frontend hitting /chat
    directly — same request body, same session cookie, same DB writes,
    same early-return jsonify(...) branches, all untouched.

    We only add a review step on top: run the resulting response through
    verify_chat_response() (ai_services.py) and, if it flags a problem,
    swap in the corrected/alternative text it proposes. The verifier never
    re-runs product search/compatibility/availability itself — it only
    judges the response chat() already produced using the products/
    entities chat() already found, per verify_chat_response()'s docstring.
    """
    _t0 = time.perf_counter()
    inner = chat()
    _t_chat = (time.perf_counter() - _t0) * 1000

    if isinstance(inner, tuple):
        resp_obj, status_code = inner[0], inner[1]
    else:
        resp_obj, status_code = inner, 200

    # Only review normal successful chat turns. Errors (400/500), or any
    # payload that doesn't look like a chat turn, pass through untouched.
    try:
        data = resp_obj.get_json()
    except Exception:
        data = None

    if status_code != 200 or not isinstance(data, dict) or "response" not in data:
        return inner

    user_message = (request.json or {}).get("message", "").strip()
    memory = session.get("memory") or {}
    session_id = session.get("session_id")

    # The "no model number" flow is deterministic and already answers the
    # "user is blocked" case - don't let the verifier rewrite it.
    if (
        data.get("no_model_flow")
        or model_number_unavailable(memory)
        or data.get("context_switch_pending")
        or data.get("model_mismatch")
        or data.get("no_match_reply")
        or (
            data.get("stage") == "show_products"
            and (data.get("products") or data.get("final_products"))
        )
        or data.get("intent")
        in ("generic_product", "order_inquiry", "howto", "support_request")
    ):
        session["last_reply_text"] = str(data.get("response") or "")[:600]
        return _attach_chat_state(inner)

    # Question card (with buttons) that goes out with this reply, so the
    # verifier knows a short/empty reply text is intentional.
    _pending_q_text = ""
    try:
        _sg = data.get("suggestions") or []
        if _sg and isinstance(_sg[0], dict):
            _pending_q_text = str(_sg[0].get("question") or "")
        if not _pending_q_text:
            _pending_q_text = str(data.get("question") or "")
    except Exception:
        _pending_q_text = ""

    try:
        verdict = verify_chat_response(
            memory=memory,
            user_message=user_message,
            existing_response=data.get("response", ""),
            products=data.get("products") or [],
            ai_suggestions=data.get("ai_suggestions") or [],
            session_id=session_id,
            previous_response=session.get("last_reply_text") or "",
            pending_question=_pending_q_text,
        )
    except Exception as verify_exc:
        logger.warning(
            f"chat-verified: verification failed, passing through: {verify_exc}"
        )
        verdict = {"action": "PASS"}

    action = str(verdict.get("action") or "PASS").upper()
    logger.info(
        f"[VERIFY] action={action} relevant={verdict.get('relevant')} "
        f"answers_current_query={verdict.get('answers_current_query')} "
        f"repetitive={verdict.get('repetitive')} "
        f"new_response_chars={len((verdict.get('response') or '').strip())}"
    )
    _apply_verdict = (
        action in ("CORRECT", "ASK", "ALTERNATIVE", "ANSWER")
        and (verdict.get("response") or "").strip()
    )
    # A question card (with buttons) is already going out with this reply, so the
    # short reply text is intentional. Only let the checker replace it when it
    # found a real loop (a repeated question or a stuck conversation).
    if _pending_q_text and not (verdict.get("repetitive") or verdict.get("stuck")):
        _apply_verdict = False

    # Empty search result: the reply already says "nothing found". Don't let the
    # checker turn it into a question about info we already have.
    if (
        data.get("stage") == "show_products"
        and not data.get("products")
        and not data.get("ai_suggestions")
        and not data.get("final_products")
    ):
        _apply_verdict = False

    if _apply_verdict:
        data["response"] = verdict["response"]
        try:
            db.update_ai_message(session.get("last_message_id"), verdict["response"])
        except Exception as exc:
            logger.warning(f"update_ai_message failed: {exc}")

    session["last_reply_text"] = str(data.get("response") or "")[:600]

    # Exposed for debugging/analytics only — the frontend can safely ignore it.
    data["timing_ms"] = {
        "pipeline": round(_t_chat),
        "total_server": round((time.perf_counter() - _t0) * 1000),
    }
    logger.info(f"[TIMING] ===== chat-verified {data['timing_ms']} =====")
    data["verification"] = verdict

    return _attach_chat_state((jsonify(data), status_code))


# ===========================================================================
# SHOPIFY DIAGNOSTIC ROUTE
# ===========================================================================


@app.route("/debug/shopify-inspect", methods=["GET"])
def shopify_inspect():
    shop_err = _require_active_shop()
    if shop_err:
        return shop_err
    query = request.args.get("query", "thermostat").strip()
    sku = request.args.get("sku", "").strip()
    product_type = request.args.get("product_type", "").strip()
    limit = min(int(request.args.get("limit", 10)), 50)

    TAG = "[catalog_inspect]"

    if sku:
        logger.info(f"{TAG} Single SKU lookup: sku='{sku}'")
        try:
            hits = inspect_shopify_catalog(sku=sku)
        except Exception as exc:
            logger.error(f"{TAG} Shopify error on SKU lookup: {exc}")
            return jsonify({"error": str(exc)}), 500

        if not hits:
            return jsonify({"sku": sku, "found": False})

        hit = hits[0]
        meta = hit.get("meta") or {}
        custom = meta.get("custom") or {}

        parsed_models = _parse_models_from_meta(meta, part_sku=sku)
        parsed_parts = []
        try:
            parts_raw = custom.get("parts", [])
            if parts_raw:
                raw_json = parts_raw[0] if isinstance(parts_raw, list) else parts_raw
                doc = json.loads(raw_json)

                def _walk_parts(node):
                    if node.get("type") == "text":
                        parsed_parts.extend(
                            [
                                s.strip()
                                for s in node.get("value", "").split(",")
                                if s.strip()
                            ]
                        )
                    for c in node.get("children", []):
                        _walk_parts(c)

                _walk_parts(doc)
        except Exception:
            pass

        result = {
            "found": True,
            "objectID": hit.get("objectID"),
            "sku": hit.get("sku"),
            "title": hit.get("title"),
            "product_type": hit.get("product_type"),
            "tags": hit.get("tags"),
            "named_tags": hit.get("named_tags"),
            "meta_custom_keys": list(custom.keys()),
            "meta_custom_models_raw": custom.get("models"),
            "meta_custom_parts_raw": custom.get("parts"),
            "parsed_compatible_models": parsed_models[:30],
            "parsed_compatible_parts": parsed_parts[:30],
        }

        logger.info(
            f"{TAG} SKU='{sku}' product_type='{hit.get('product_type')}' "
            f"named_tags={hit.get('named_tags')} "
            f"parsed_models_count={len(parsed_models)} "
            f"parsed_parts_count={len(parsed_parts)}"
        )
        return jsonify(result)

    filters = f'product_type:"{product_type}"' if product_type else ""
    logger.info(
        f"{TAG} Keyword search: query='{query}' filters='{filters}' limit={limit}"
    )

    try:
        hits = inspect_shopify_catalog(
            query=query, product_type=product_type, limit=limit
        )
    except Exception as exc:
        logger.error(f"{TAG} Shopify catalog error: {exc}")
        return jsonify({"error": str(exc)}), 500

    logger.info(f"{TAG} Returned {len(hits)} hit(s) for query='{query}'")

    webcat_values_seen: dict[str, int] = {}
    product_types_seen: dict[str, int] = {}
    summary = []

    for h in hits:
        pt = h.get("product_type", "MISSING")
        nt = h.get("named_tags") or {}
        wc = nt.get("webcat", "MISSING")

        product_types_seen[pt] = product_types_seen.get(pt, 0) + 1
        if isinstance(wc, list):
            for w in wc:
                webcat_values_seen[w] = webcat_values_seen.get(w, 0) + 1
        else:
            webcat_values_seen[wc] = webcat_values_seen.get(wc, 0) + 1

        summary.append(
            {
                "sku": h.get("sku"),
                "title": h.get("title"),
                "product_type": pt,
                "named_tags": nt,
            }
        )

        logger.info(
            f"{TAG} hit sku={h.get('sku')!r:25s} product_type={pt!r:20s} "
            f"named_tags.webcat={wc!r}"
        )

    return jsonify(
        {
            "query": query,
            "filters_applied": filters,
            "total_hits": len(hits),
            "product_types_seen": product_types_seen,
            "webcat_values_seen": webcat_values_seen,
            "hits_summary": summary,
        }
    )


# ===========================================================================
# COMPATIBILITY CHECK
# ===========================================================================


@app.route("/check-compatibility", methods=["POST"])
def check_compatibility():
    shop_err = _require_active_shop()
    if shop_err:
        return shop_err
    data = request.json or {}
    p_num = str(data.get("part_number", "")).strip().upper()
    m_num = str(data.get("model_number", "")).strip().upper()
    p_brand = str(data.get("part_brand", "Unknown")).strip()
    m_brand = str(data.get("model_brand", "Unknown")).strip()

    if not p_num or not m_num:
        return jsonify({"error": "part_number and model_number are required"}), 400

    # prompt = f"""You are an expert appliance parts compatibility specialist.

    # YOUR TASK:
    # Determine if part number {p_num} (Brand: {p_brand}) is compatible with appliance model {m_num} (Brand: {m_brand}).

    # IMPORTANT INSTRUCTIONS:
    # - Use web search to find real compatibility data before giving a verdict
    # - Search for:
    #     1. "{p_num} {m_num} compatible"
    #     2. "{p_num} compatible models"
    #     3. "{p_brand} {m_brand} OEM relationship parent company"
    #     4. site:encompass.com OR site:partselect.com OR site:repairclinic.com {p_num} {m_num}
    # - Cross-brand OEM is very common in appliances (e.g. Samsung owns Dacor, Whirlpool owns Maytag/KitchenAid/Amana, Electrolux owns Frigidaire, BSH owns Bosch/Thermador/Gaggenau)
    # - Never assume incompatibility just because part brand differs from model brand — always verify via search first

    # After searching, return ONLY valid JSON, no markdown:
    # {{
    # "compatible": "YES or NO or POSSIBLY",
    # "confidence_score": <0-100>,
    # }}"""

    prompt = f"""
Check compatibility between part {p_num} (brand {p_brand}) and model {m_num} (brand {m_brand}).

Rules:
- Use web search before deciding
- Verify OEM/cross-brand relationships (many brands are linked)
- Do NOT assume incompatibility from different brands

Search:
"{p_num} {m_num} compatible"
"{p_num} compatible models"
"{p_brand} {m_brand} OEM parent"
site:encompass.com OR site:partselect.com OR site:repairclinic.com {p_num} {m_num}

Return ONLY JSON:
{{
  "compatible": "YES|NO|POSSIBLY",
}}
"""

    try:
        res = openai_client.responses.create(
            model="gpt-4o",
            tools=[{"type": "web_search_preview"}],
            input=[
                {
                    "role": "system",
                    "content": (
                        "You are an appliance parts compatibility expert with web search access. "
                        "Always search before giving a verdict. Never assume incompatibility "
                        "based on brand name alone — verify corporate relationships via search. "
                        "Return only valid JSON in your final response, no markdown."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_output_tokens=2048,
        )
        log_ai_usage(
            res,
            model="gpt-4o",
            call_type="compat_check",
            prompt=prompt,
            response=getattr(res, "output_text", "") or "",
        )

        raw = ""
        for block in res.output:
            if block.type == "message":
                for content in block.content:
                    if content.type == "output_text":
                        raw = content.text.strip()
                        break

        if not raw:
            return jsonify({"error": "Empty response from model"}), 500

        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.strip()

        result = json.loads(raw)

        return jsonify(
            {
                "compatible": result.get("compatible", "NO"),
            }
        )

    except json.JSONDecodeError as exc:
        logger.error(f"JSON parse error: {exc} | Raw: {raw}")
        return jsonify({"error": "Failed to parse response", "raw": raw}), 500
    except Exception as exc:
        logger.error(f"Compatibility check error: {exc}")
        return jsonify({"error": str(exc)}), 500


# ===========================================================================
# MODEL LABEL SCAN (image -> brand + model number)
# ===========================================================================

ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MB


@app.route("/extract-model-info", methods=["POST"])
def extract_model_info():
    scan_sid = session.get("session_id")
    scan_shop = Config.get_active_shop_key() or session.get("shop_key")
    scan_source = (request.form.get("source") or "").strip().lower() or "chatbot"
    scan_site = ""
    if scan_shop and Config.has_active_shop(scan_shop):
        try:
            scan_site = (Config.get_shopify_config(scan_shop).get("store") or "").strip()
        except Exception:
            scan_site = ""
    if not scan_site:
        scan_site = (request.form.get("site") or "").strip() or (scan_shop or "")

    if scan_sid:
        try:
            db.ensure_session(scan_sid, shop=scan_shop)
        except Exception as _sess_exc:
            logger.warning(f"extract_model_info ensure_session failed: {_sess_exc}")

    def _log_scan_error(err_msg: str) -> None:
        try:
            db.save_ai_call(
                session_id=scan_sid,
                message_id=None,
                call_type="label_scan",
                model="gpt-4o",
                prompt="[label image scan]",
                response=json.dumps({"error": str(err_msg)[:500]}),
                tokens_input=0,
                tokens_output=0,
                source=scan_source,
                site=scan_site,
            )
        except Exception as _log_exc:
            logger.warning(f"save_ai_call (label_scan error) failed: {_log_exc}")

    image_file = request.files.get("image")
    if not image_file or not image_file.filename:
        _log_scan_error("No image uploaded")
        return jsonify({"error": "No image uploaded"}), 400

    content_type = image_file.mimetype or "image/jpeg"
    if content_type not in ALLOWED_IMAGE_TYPES:
        err_msg = f"Unsupported image type: {content_type}"
        _log_scan_error(err_msg)
        return jsonify({"error": err_msg}), 400

    image_bytes = image_file.read()
    if not image_bytes:
        _log_scan_error("Empty image file")
        return jsonify({"error": "Empty image file"}), 400
    if len(image_bytes) > MAX_IMAGE_BYTES:
        _log_scan_error("Image too large (max 8MB)")
        return jsonify({"error": "Image too large (max 8MB)"}), 400

    b64_image = base64.b64encode(image_bytes).decode("utf-8")
    data_url = f"data:{content_type};base64,{b64_image}"

    prompt = """
Look at this photo of an appliance rating plate / nameplate / label.

Extract:
- brand: the manufacturer/brand name printed on the label (e.g. "Whirlpool", "Samsung", "GE")
- model_number: the model number printed on the label (labeled "Model", "Model No.", "MOD", etc.)
  Do NOT confuse this with the serial number.
- appliance_type: identify the type of appliance this label belongs to
  (e.g. "Refrigerator", "Washing Machine", "Dryer", "Dishwasher",
  "Range", "Oven", "Microwave", "Cooktop", "Freezer", "Garbage Disposal").

If a value isn't visible, legible, or cannot be determined, return an empty string for it.

Return ONLY valid JSON, no markdown, no explanation:
{"brand": "...", "model_number": "...", "appliance_type": "..."}
"""

    raw = ""
    try:
        res = label_scan_client.chat.completions.create(
            model="gpt-4o",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are an expert at reading appliance rating plates/nameplates "
                        "from photos. Return only valid JSON in your response, no markdown."
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": data_url}},
                    ],
                },
            ],
            temperature=0.1,
            max_tokens=300,
        )
        log_ai_usage(
            res,
            model="gpt-4o",
            call_type="label_scan",
            prompt="[label image scan]",
            response=res.choices[0].message.content or "",
            session_id=scan_sid,
            source=scan_source,
            site=scan_site,
        )

        usage = getattr(res, "usage", None)
        if usage:
            logger.info(
                "token use — input: %s, output: %s, total: %s",
                usage.prompt_tokens,
                usage.completion_tokens,
                usage.total_tokens,
            )
        else:
            logger.warning("Model scan token usage unavailable in response")

        raw = (res.choices[0].message.content or "").strip()

        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.strip()

        result = json.loads(raw)

        raw_model = (result.get("model_number") or "").strip()
        clean_model = (
            re.sub(
                r"^(MODEL|MOD|MODEL NO|MODEL NUMBER|MOD NO)[\s.:#-]*",
                "",
                raw_model,
                flags=re.IGNORECASE,
            )
            .strip()
            .upper()
        )

        clean_brand = (result.get("brand") or "").strip()
        clean_app = (result.get("appliance_type") or "").strip()

        return jsonify(
            {
                "brand": clean_brand,
                "model_number": clean_model,
                "appliance_type": clean_app,
            }
        )

    except json.JSONDecodeError as exc:
        logger.error(f"Model scan JSON parse error: {exc} | Raw: {raw}")
        return jsonify({"error": "Failed to parse AI response", "raw": raw}), 500
    except Exception as exc:
        logger.error(f"Model scan error: {exc}")
        _log_scan_error(str(exc))
        return jsonify({"error": str(exc)}), 500


# ===========================================================================
# SHOPIFY CART
# ===========================================================================


@app.route("/add-to-cart", methods=["POST"])
def add_to_cart():
    shop_err = _require_active_shop()
    if shop_err:
        return shop_err
    data = request.json or {}
    variant_id = data.get("variant_id")
    quantity = int(data.get("quantity", 1))

    if not variant_id:
        return jsonify({"error": "Missing variant_id"}), 400

    try:
        cart_id = session.get("cart_id") or _create_cart()
        session["cart_id"] = cart_id
        _add_item_to_cart(cart_id, variant_id, quantity)
        return jsonify({"success": True, "cart_id": cart_id})
    except Exception as exc:
        logger.error(f"Add to cart error: {exc}")
        return jsonify({"error": str(exc)}), 500


@app.route("/track-event", methods=["POST"])
def track_event():
    data = request.get_json(silent=True) or {}
    session_id: str = session.get("session_id")
    shop_key = Config.get_active_shop_key() or session.get("shop_key") or None

    db.save_product_event(
        session_id=session_id,
        message_id=data.get("message_id"),
        product_id=data.get("product_id"),
        event_type=data.get("event_type"),
        shop=shop_key,
    )

    return {"status": "ok"}


@app.route("/rate-chat", methods=["POST"])
def rate_chat():
    data = request.get_json(silent=True) or {}
    try:
        rating = int(data.get("rating"))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid rating"}), 400
    if not 1 <= rating <= 5:
        return jsonify({"error": "Rating must be 1-5"}), 400

    session_id = session.get("session_id")
    if not session_id:
        return jsonify({"error": "No session"}), 400

    try:
        db.save_chat_rating(
            session_id=session_id,
            rating=rating,
            message_id=session.get("last_message_id"),
        )
    except Exception as exc:
        logger.error(f"Rate chat error: {exc}")
        return jsonify({"error": "Could not save rating"}), 500

    return jsonify({"status": "ok", "low": rating < 3})


# ===========================================================================
# SESSION RESET
# ===========================================================================


@app.route("/welcome-suggestions", methods=["GET"])
def welcome_suggestions():
    """Return store-specific welcome queries, cached per (shop_key, shop_domain)."""
    shop_err = _require_active_shop()
    if shop_err:
        return shop_err
    force_refresh = request.args.get("force") == "1"
    return jsonify(
        {
            "ok": True,
            "domain_key": _store_domain_cache_key(),
            "welcome_starters": _build_welcome_starters(force_refresh=force_refresh),
        }
    )


@app.route("/reset-session", methods=["POST"])
def reset_session():
    active_shop = Config.get_active_shop_key()
    keep_no_override = bool(session.get("no_override"))
    prev_welcome = list(session.get("last_welcome_queries") or [])
    for k in _CHAT_STATE_KEYS:
        session.pop(k, None)
    session["session_id"] = str(uuid.uuid4())
    session["memory"] = copy.deepcopy(DEFAULT_MEMORY)
    if active_shop:
        session["shop_key"] = active_shop
    if keep_no_override:
        session["no_override"] = True
    if prev_welcome:
        session["last_welcome_queries"] = prev_welcome[-12:]
    session.modified = True
    _domain_key = _store_domain_cache_key()
    starters = _WELCOME_STARTERS_CACHE.get(_domain_key) if _domain_key else None
    logger.info(
        f"Session reset: {session['session_id']} | shop={_shop_log_label(active_shop)}"
    )
    return _attach_chat_state(
        (
            jsonify(
                {
                    "ok": True,
                    "memory": session["memory"],
                    "shop": active_shop,
                    "welcome_starters": starters,
                }
            ),
            200,
        )
    )

# # ===========================================================================
# # ANALYTICS PAGE + API
# # ===========================================================================


# @app.route("/analytics")
# def analytics_page():
#     return render_template("ai_assistant/analytics.html", BASE_URL=BASE_URL)


# @app.route("/api/analytics/overview", methods=["GET"])
# def analytics_overview():
#     range_ = request.args.get("range", "daily")
#     if range_ not in ("daily", "weekly", "monthly"):
#         range_ = "daily"
#     try:
#         data = db.get_overview(range_)
#         return jsonify(data)
#     except Exception as exc:
#         logger.error(f"Analytics overview error: {exc}")
#         return jsonify({"status": "error", "message": str(exc)}), 500


# @app.route("/api/analytics/ai-calls", methods=["GET"])
# def analytics_ai_calls():
#     session_id = request.args.get("session_id", "").strip()

#     if not session_id:
#         return jsonify({"calls": {}, "error": "Missing session_id"}), 400

#     try:
#         calls = db.get_ai_calls_for_session(session_id)
#         return jsonify({"calls": calls})
#     except Exception as exc:
#         logger.error(f"Analytics ai-calls error: {exc}")
#         return jsonify({"calls": {}, "error": str(exc)}), 500


# @app.route("/api/analytics/chats", methods=["GET"])
# def analytics_chats():
#     range_ = request.args.get("range", "daily")
#     bucket = request.args.get("bucket", "")
#     if range_ not in ("daily", "weekly", "monthly"):
#         range_ = "daily"
#     try:
#         sessions = db.get_sessions_for_bucket(range_, bucket)
#         return jsonify({"sessions": sessions})
#     except Exception as exc:
#         logger.error(f"Analytics chats error: {exc}")
#         return jsonify({"sessions": [], "error": str(exc)}), 500


# @app.route("/api/analytics/cart-events", methods=["GET"])
# def analytics_cart_events():
#     range_ = request.args.get("range", "daily")
#     if range_ not in ("daily", "weekly", "monthly"):
#         range_ = "daily"
#     try:
#         data = db.get_cart_events(range_)
#         return jsonify(data)
#     except Exception as exc:
#         logger.error(f"Analytics cart-events error: {exc}")
#         return jsonify({"status": "error", "message": str(exc)}), 500


# @app.route("/api/analytics/click-events", methods=["GET"])
# def analytics_click_events():
#     range_ = request.args.get("range", "daily")
#     if range_ not in ("daily", "weekly", "monthly"):
#         range_ = "daily"
#     try:
#         data = db.get_click_events(range_)
#         return jsonify(data)
#     except Exception as exc:
#         logger.error(f"Analytics click-events error: {exc}")
#         return jsonify({"status": "error", "message": str(exc)}), 500


# if __name__ == "__main__":
#     # -------------------------------------------------------------------------
#     # For development only. In production use gunicorn or waitress:
#     #
#     #   gunicorn -w 4 --threads 2 -b 0.0.0.0:5000 app:app
#     #
#     # or on Windows:
#     #   pip install waitress
#     #   waitress-serve --port=5000 app:app
#     # -------------------------------------------------------------------------
#     app.run(debug=True)

# ===========================================================================
# ANALYTICS PAGE + API
# ===========================================================================


# --- Analytics login -------------------------------------------------------
# Credentials are kept here in the code. CHANGE THESE before deploying.
import hmac
from functools import wraps

ANALYTICS_USERNAME = os.getenv("ANALYTICS_USERNAME", "")
ANALYTICS_PASSWORD = os.getenv("ANALYTICS_PASSWORD", "")

_ANALYTICS_MAX_FAILS = 5          # wrong attempts allowed ...
_ANALYTICS_LOCK_SECONDS = 300     # ... before that IP is locked for 5 minutes
_analytics_fails: dict = {}       # ip -> (fail_count, locked_until_epoch)


def analytics_login_required(fn):
    """Protects the /api/analytics/* data endpoints (returns 401 if not logged in)."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("analytics_auth"):
            return jsonify({"status": "error", "message": "Unauthorized"}), 401
        return fn(*args, **kwargs)

    return wrapper


def _analytics_stores() -> list[dict]:
    """Return configured store metadata for the analytics store selector."""
    stores = []
    for key, cfg in Config.SHOPIFY_STORES.items():
        if not Config.has_active_shop(key):
            continue
        store_dom = (cfg.get("store") or "").strip()
        label = store_dom.split(".")[0] if store_dom else key
        color = ((cfg.get("theme") or {}).get("primary") or "#0aa6b4").strip()
        stores.append(
            {
                "key": key,
                "label": label,
                "domain": store_dom,
                "color": color,
            }
        )
    return stores


@app.route("/analytics")
def analytics_page():
    resp = app.make_response(
        render_template(
            "ai_assistant/analytics.html",
            BASE_URL=BASE_URL,
            authed=bool(session.get("analytics_auth")),
            ANALYTICS_STORES=_analytics_stores(),
        )
    )
    resp.headers["Cache-Control"] = "no-store"  # don't show dashboard via Back button after logout
    return resp


@app.route("/analytics/login", methods=["POST"])
def analytics_login():
    if not ANALYTICS_USERNAME or not ANALYTICS_PASSWORD:
        logger.error("ANALYTICS_USERNAME / ANALYTICS_PASSWORD not set in env")
        return jsonify({"ok": False, "message": "Login is not configured on the server."}), 503
    ip = request.remote_addr or "unknown"
    now = time.time()
    fails, locked_until = _analytics_fails.get(ip, (0, 0))
    if locked_until > now:
        mins = int((locked_until - now) // 60) + 1
        return jsonify({"ok": False, "message": f"Too many attempts. Try again in {mins} min."}), 429

    data = request.get_json(silent=True) or {}
    user = str(data.get("username", ""))
    pwd = str(data.get("password", ""))
    # constant-time comparison; evaluate both so timing doesn't reveal which was wrong
    user_ok = hmac.compare_digest(user.encode("utf-8"), ANALYTICS_USERNAME.encode("utf-8"))
    pwd_ok = hmac.compare_digest(pwd.encode("utf-8"), ANALYTICS_PASSWORD.encode("utf-8"))

    if user_ok and pwd_ok:
        _analytics_fails.pop(ip, None)
        session["analytics_auth"] = True
        session.modified = True
        return jsonify({"ok": True})

    fails += 1
    _analytics_fails[ip] = (fails, now + _ANALYTICS_LOCK_SECONDS if fails >= _ANALYTICS_MAX_FAILS else 0)
    if fails >= _ANALYTICS_MAX_FAILS:
        _analytics_fails[ip] = (0, now + _ANALYTICS_LOCK_SECONDS)
    logger.warning(f"Analytics login failed from {ip}")
    return jsonify({"ok": False, "message": "Incorrect user ID or password."}), 401


@app.route("/analytics/logout", methods=["POST"])
def analytics_logout():
    session.pop("analytics_auth", None)
    session.modified = True
    return jsonify({"ok": True})


from datetime import datetime as _dt


def _parse_range_args():
    """Returns (range_, start, end). start/end are 'YYYY-MM-DD' strings or None."""
    range_ = request.args.get("range", "daily")
    if range_ == "custom":
        try:
            start = _dt.strptime(request.args.get("start", ""), "%Y-%m-%d").date()
            end = _dt.strptime(request.args.get("end", ""), "%Y-%m-%d").date()
            if start > end:
                raise ValueError("start after end")
            return "custom", start.isoformat(), end.isoformat()
        except ValueError:
            return "daily", None, None
    if range_ not in ("daily", "weekly", "monthly"):
        range_ = "daily"
    return range_, None, None


def _parse_shop_arg() -> str | None:
    """Return normalized store key, '_unassigned', or None for all stores."""
    raw = str(request.args.get("shop") or "").strip().lower()
    if not raw or raw == "all":
        return None
    if raw in ("_unassigned", "unassigned", "none", "legacy"):
        return "_unassigned"
    return Config.resolve_shop_key(raw, apply_override=False) or raw


def _parse_pagination_args(default_size: int = 20, max_size: int = 100) -> tuple[int, int]:
    """Parse safe positive (page, page_size) query args for analytics tables."""
    try:
        page = max(1, int(request.args.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    try:
        raw_size = request.args.get("page_size")
        page_size = int(raw_size) if raw_size is not None else default_size
        page_size = min(max_size, max(1, page_size))
    except (TypeError, ValueError):
        page_size = default_size
    return page, page_size


@app.route("/api/analytics/overview", methods=["GET"])
@analytics_login_required
def analytics_overview():
    range_, start, end = _parse_range_args()
    shop = _parse_shop_arg()
    try:
        data = db.get_overview(range_, start, end, shop=shop)
        return jsonify(data)
    except Exception as exc:
        logger.error(f"Analytics overview error: {exc}")
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/analytics/ai-calls", methods=["GET"])
@analytics_login_required
def analytics_ai_calls():
    session_id = request.args.get("session_id", "").strip()

    if not session_id:
        return jsonify({"calls": {}, "error": "Missing session_id"}), 400

    try:
        calls = db.get_ai_calls_for_session(session_id)
        return jsonify({"calls": calls})
    except Exception as exc:
        logger.error(f"Analytics ai-calls error: {exc}")
        return jsonify({"calls": {}, "error": str(exc)}), 500


@app.route("/api/analytics/chats", methods=["GET"])
@analytics_login_required
def analytics_chats():
    range_, start, end = _parse_range_args()
    bucket = request.args.get("bucket", "")
    shop = _parse_shop_arg()
    page, page_size = _parse_pagination_args(default_size=10, max_size=100)
    sort = (request.args.get("sort") or "latest").strip().lower()
    raw_gt = request.args.get("min_messages_gt")
    try:
        min_messages_gt = int(raw_gt) if raw_gt not in (None, "", "all") else None
    except (TypeError, ValueError):
        min_messages_gt = None
    intent = (request.args.get("intent") or "").strip().lower() or None
    activity = (request.args.get("activity") or "").strip().lower() or None
    q = (request.args.get("q") or "").strip()
    try:
        result = db.get_sessions_for_bucket(
            range_,
            bucket,
            start,
            end,
            shop=shop,
            page=page,
            page_size=page_size,
            sort=sort,
            min_messages_gt=min_messages_gt,
            intent=intent,
            activity=activity,
            q=q,
        )
        return jsonify(result)
    except Exception as exc:
        logger.error(f"Analytics chats error: {exc}")
        return jsonify({"sessions": [], "total": 0, "page": 1, "page_size": page_size, "total_pages": 1, "error": str(exc)}), 500


@app.route("/api/analytics/cart-events", methods=["GET"])
@analytics_login_required
def analytics_cart_events():
    range_, start, end = _parse_range_args()
    shop = _parse_shop_arg()
    page, page_size = _parse_pagination_args(default_size=10, max_size=100)
    sort = (request.args.get("sort") or "most_clicks").strip().lower()
    q = (request.args.get("q") or "").strip()
    try:
        data = db.get_cart_events(
            range_,
            start,
            end,
            shop=shop,
            page=page,
            page_size=page_size,
            sort=sort,
            q=q,
        )
        return jsonify(data)
    except Exception as exc:
        logger.error(f"Analytics cart-events error: {exc}")
        return jsonify({"status": "error", "message": str(exc)}), 500


@app.route("/api/analytics/click-events", methods=["GET"])
@analytics_login_required
def analytics_click_events():
    range_, start, end = _parse_range_args()
    shop = _parse_shop_arg()
    page, page_size = _parse_pagination_args(default_size=10, max_size=100)
    sort = (request.args.get("sort") or "most_clicks").strip().lower()
    q = (request.args.get("q") or "").strip()
    try:
        data = db.get_click_events(
            range_,
            start,
            end,
            shop=shop,
            page=page,
            page_size=page_size,
            sort=sort,
            q=q,
        )
        return jsonify(data)
    except Exception as exc:
        logger.error(f"Analytics click-events error: {exc}")
        return jsonify({"status": "error", "message": str(exc)}), 500


# --- Label Scan Analytics (separate auth, .env credentials, 24h session) ---
LABEL_ANALYTICS_USERNAME = os.getenv("LABEL_ANALYTICS_USERNAME", "")
LABEL_ANALYTICS_PASSWORD = os.getenv("LABEL_ANALYTICS_PASSWORD", "")

_LABEL_ANALYTICS_COOKIE = "pf_label_analytics_auth"
_LABEL_ANALYTICS_TTL = 24 * 3600  # 24-hour login persistence
_label_analytics_fails: dict = {}


def _label_analytics_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(app.secret_key, salt="label-scan-analytics-auth")


def _is_label_analytics_authed() -> bool:
    if not LABEL_ANALYTICS_USERNAME:
        return False
    token = request.cookies.get(_LABEL_ANALYTICS_COOKIE) or ""
    if not token:
        return False
    try:
        payload = _label_analytics_serializer().loads(token, max_age=_LABEL_ANALYTICS_TTL)
        return isinstance(payload, dict) and hmac.compare_digest(
            str(payload.get("u") or "").encode("utf-8"),
            LABEL_ANALYTICS_USERNAME.encode("utf-8"),
        )
    except (BadSignature, SignatureExpired, Exception):
        return False


def label_analytics_login_required(fn):
    """Protects /api/analytics/label-scans with a 24h signed cookie."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not _is_label_analytics_authed():
            return jsonify({"status": "error", "message": "Unauthorized"}), 401
        return fn(*args, **kwargs)

    return wrapper


@app.route("/label-scan-analytics")
def label_scan_analytics_page():
    resp = app.make_response(
        render_template(
            "ai_assistant/label_scan_analytics.html",
            BASE_URL=(BASE_URL or "").strip(),
            authed=_is_label_analytics_authed(),
            ANALYTICS_STORES=_analytics_stores(),
        )
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/label-scan-analytics/login", methods=["POST"])
def label_scan_analytics_login():
    if not LABEL_ANALYTICS_USERNAME or not LABEL_ANALYTICS_PASSWORD:
        logger.error("LABEL_ANALYTICS_USERNAME / LABEL_ANALYTICS_PASSWORD not set in env")
        return jsonify({"ok": False, "message": "Login is not configured on the server."}), 503

    ip = request.remote_addr or "unknown"
    now = time.time()
    fails, locked_until = _label_analytics_fails.get(ip, (0, 0))
    if locked_until > now:
        mins = int((locked_until - now) // 60) + 1
        return jsonify({"ok": False, "message": f"Too many attempts. Try again in {mins} min."}), 429

    data = request.get_json(silent=True) or {}
    user = str(data.get("username", ""))
    pwd = str(data.get("password", ""))
    user_ok = hmac.compare_digest(user.encode("utf-8"), LABEL_ANALYTICS_USERNAME.encode("utf-8"))
    pwd_ok = hmac.compare_digest(pwd.encode("utf-8"), LABEL_ANALYTICS_PASSWORD.encode("utf-8"))

    if user_ok and pwd_ok:
        _label_analytics_fails.pop(ip, None)
        token = _label_analytics_serializer().dumps({"u": LABEL_ANALYTICS_USERNAME})
        resp = app.make_response(jsonify({"ok": True}))
        resp.set_cookie(
            _LABEL_ANALYTICS_COOKIE,
            token,
            max_age=_LABEL_ANALYTICS_TTL,
            httponly=True,
            samesite="Lax",
            secure=request.is_secure,
        )
        return resp

    fails += 1
    _label_analytics_fails[ip] = (
        fails,
        now + _ANALYTICS_LOCK_SECONDS if fails >= _ANALYTICS_MAX_FAILS else 0,
    )
    if fails >= _ANALYTICS_MAX_FAILS:
        _label_analytics_fails[ip] = (0, now + _ANALYTICS_LOCK_SECONDS)
    logger.warning(f"Label scan analytics login failed from {ip}")
    return jsonify({"ok": False, "message": "Incorrect user ID or password."}), 401


@app.route("/label-scan-analytics/logout", methods=["POST"])
def label_scan_analytics_logout():
    resp = app.make_response(jsonify({"ok": True}))
    resp.delete_cookie(
        _LABEL_ANALYTICS_COOKIE,
        samesite="Lax",
        secure=request.is_secure,
    )
    return resp


@app.route("/api/analytics/label-scans", methods=["GET"])
@label_analytics_login_required
def analytics_label_scans():
    range_, start, end = _parse_range_args()
    shop = _parse_shop_arg()
    page, page_size = _parse_pagination_args(default_size=10, max_size=100)
    sort = (request.args.get("sort") or "latest").strip().lower()
    status = (request.args.get("status") or "all").strip().lower()
    source = (request.args.get("source") or "all").strip().lower()
    brand = (request.args.get("brand") or "all").strip()
    appliance = (request.args.get("appliance") or "all").strip()
    q = (request.args.get("q") or "").strip()
    try:
        data = db.get_label_scan_analytics(
            range_,
            start,
            end,
            shop=shop,
            page=page,
            page_size=page_size,
            sort=sort,
            status=status,
            source=source,
            brand=brand,
            appliance=appliance,
            q=q,
        )
        return jsonify({"status": "success", **data})
    except Exception as exc:
        logger.error(f"Label scan analytics error: {exc}")
        return jsonify({"status": "error", "message": str(exc)}), 500


if __name__ == "__main__":
    # -------------------------------------------------------------------------
    # For development only. In production use gunicorn or waitress:
    #
    #   gunicorn -w 4 --threads 2 -b 0.0.0.0:5000 app:app
    #
    # or on Windows:
    #   pip install waitress
    #   waitress-serve --port=5000 app:app
    # -------------------------------------------------------------------------
    app.run(debug=True)
