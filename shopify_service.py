"""
shopify_service.py — Shopify Admin & Storefront GraphQL integrations:
order lookups, storefront cart operations, NLA substitute resolution, and
catalog search/lookup/compatibility helpers (replacing Algolia).
"""

import json
import logging
import os
import re
import threading
import time
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests
from requests.adapters import HTTPAdapter
from config import Config

logger = logging.getLogger(__name__)


def _shop_cfg() -> dict:
    return Config.get_shopify_config()


def _shop_cache_key(key: str) -> tuple[str, str]:
    return (Config.get_active_shop_key(), key)


_oauth_token_lock = threading.Lock()
_oauth_token_cache: dict[str, tuple[str, float]] = {}


def get_admin_access_token(cfg: dict | None = None, force_refresh: bool = False) -> str:
    """Return the active Admin API token, exchanging client credentials if needed."""
    cfg = cfg or _shop_cfg()
    static_token = (cfg.get("access_token") or "").strip()
    if static_token:
        return static_token

    client_id = (cfg.get("client_id") or "").strip()
    client_secret = (cfg.get("client_secret") or "").strip()
    store = (cfg.get("store") or "").strip()
    store_key = cfg.get("key") or store
    if not (client_id and client_secret and store):
        raise ValueError(f"No Admin API credentials configured for store '{store_key}'.")

    now = time.time()
    if not force_refresh:
        with _oauth_token_lock:
            cached = _oauth_token_cache.get(store_key)
            if cached and cached[1] - 300 > now:
                return cached[0]

    with _oauth_token_lock:
        now = time.time()
        if not force_refresh:
            cached = _oauth_token_cache.get(store_key)
            if cached and cached[1] - 300 > now:
                return cached[0]
        res = requests.post(
            f"https://{store}/admin/oauth/access_token",
            json={
                "client_id": client_id,
                "client_secret": client_secret,
                "grant_type": "client_credentials",
            },
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=8,
        )
        if res.status_code != 200:
            raise RuntimeError(
                f"Shopify OAuth token exchange failed ({res.status_code}): {res.text[:200]}"
            )
        data = res.json() or {}
        tok = (data.get("access_token") or "").strip()
        if not tok:
            raise RuntimeError("Shopify OAuth token exchange returned no access_token.")
        ttl = max(int(data.get("expires_in") or 86400), 600)
        _oauth_token_cache[store_key] = (tok, time.time() + ttl)
        logger.info(f"Refreshed Shopify Admin OAuth token for store '{store_key}'.")
        return tok


# ===========================================================================
# SHOPIFY ORDER LOOKUP
# ===========================================================================


def lookup_shopify_orders_graphql(customer_email: str) -> dict:
    """
    Shopify GraphQL order lookup by email only.
    Price confirmation is handled separately in the chat() handler.
    """
    import requests

    try:
        cfg = _shop_cfg()
        admin_token = get_admin_access_token(cfg)
        store = cfg["store"]
        api_version = cfg["api_version"]

        url = f"https://{store}/admin/api/{api_version}/graphql.json"

        user_email = (customer_email or "").strip().lower()

        query = """
query ($queryString: String!) {
  orders(first: 10, query: $queryString, sortKey: CREATED_AT, reverse: true) {
    edges {
      node {
        id
        name
        createdAt
        displayFinancialStatus
        displayFulfillmentStatus
        email

        subtotalPriceSet {
          shopMoney { amount currencyCode }
        }
        totalPriceSet {
          shopMoney { amount currencyCode }
        }

        confirmationNumber

        lineItems(first: 10) {
          edges {
            node {
              name
              quantity
              sku
              originalUnitPriceSet {
                shopMoney { amount }
              }
            }
          }
        }

        fulfillments {
          trackingInfo {
            number
            url
            company
          }
        }
      }
    }
  }
}
"""

        variables = {"queryString": f"email:{user_email}"}

        headers = {
            "X-Shopify-Access-Token": admin_token,
            "Content-Type": "application/json",
        }

        res = requests.post(
            url,
            json={"query": query, "variables": variables},
            headers=headers,
            timeout=8,
        )

        if res.status_code == 401:
            return {
                "found": False,
                "orders": [],
                "error": "Shopify authentication failed.",
            }

        if res.status_code != 200:
            return {
                "found": False,
                "orders": [],
                "error": f"GraphQL error {res.status_code}",
            }

        data = res.json()

        if "errors" in data:
            return {"found": False, "orders": [], "error": str(data["errors"])}

        edges = data.get("data", {}).get("orders", {}).get("edges", [])
        raw_orders = [e["node"] for e in edges]

        matched_orders = [
            o
            for o in raw_orders
            if (o.get("email") or o.get("contactEmail") or "").lower() == user_email
        ]

        simplified = []

        for o in matched_orders:
            subtotal = o.get("subtotalPriceSet", {}).get("shopMoney", {})
            total = o.get("totalPriceSet", {}).get("shopMoney", {})

            currency = total.get("currencyCode", "USD")
            symbol_map = {
                "USD": "$",
                "INR": "₹",
                "GBP": "£",
                "EUR": "€",
                "CAD": "CA$",
                "AUD": "A$",
            }

            tracking = []
            for f in o.get("fulfillments", []):
                for t in f.get("trackingInfo", []):
                    tracking.append(
                        {
                            "tracking_number": t.get("number"),
                            "tracking_url": t.get("url"),
                            "company": t.get("company"),
                        }
                    )

            simplified.append(
                {
                    "order_number": o.get("name"),
                    "confirmation_number": o.get("confirmationNumber"),
                    "created_at": o.get("createdAt", "")[:10],
                    "financial_status": o.get("displayFinancialStatus"),
                    "fulfillment_status": o.get("displayFulfillmentStatus"),
                    "subtotal_price": subtotal.get("amount"),
                    "total_price": total.get("amount"),
                    "currency": currency,
                    "currency_symbol": symbol_map.get(currency, currency + " "),
                    "line_items": [
                        {
                            "name": li["node"]["name"],
                            "quantity": li["node"]["quantity"],
                            "sku": li["node"]["sku"],
                            "price": li["node"]["originalUnitPriceSet"]["shopMoney"][
                                "amount"
                            ],
                        }
                        for li in (o.get("lineItems", {}).get("edges", []))
                    ],
                    "tracking": tracking,
                }
            )

        return {
            "found": bool(simplified),
            "orders": simplified,
            "error": None if simplified else "No matching orders found.",
        }

    except Exception as exc:
        logger.error(f"GraphQL lookup error: {exc}")
        return {"found": False, "orders": [], "error": str(exc)}


def _format_support_footer() -> str:
    sc = Config.get_support_contact() if Config.has_active_shop() else {}
    lines = []
    if sc.get("phone"):
        lines.append(f"📞 **Phone:** {sc['phone']}")
    if sc.get("email"):
        lines.append(f"📧 **Email:** {sc['email']}")
    if sc.get("url"):
        lines.append(f"🔗 **Contact Us:** {sc['url']}")
    return "\n".join(lines) or "Please reach out through our store contact page."


def format_order_response(result: dict, customer_name: str) -> str:
    """Turn simplified Shopify order data into a human-friendly chat message."""
    if result.get("error"):
        return (
            f"I'm sorry, I ran into an issue checking your orders: {result['error']}\n\n"
            f"Please contact our support team:\n{_format_support_footer()}"
        )

    if not result.get("found") or not result.get("orders"):
        return (
            f"I couldn't find any orders associated with that name and email, {customer_name}.\n\n"
            f"Please double-check your details or contact us:\n{_format_support_footer()}"
        )

    orders = result["orders"]
    lines = [f"I found **{len(orders)}** order(s) for you, {customer_name}:\n"]

    FULFILLMENT_EMOJI = {
        "fulfilled": "✅",
        "partial": "🔄",
        "unfulfilled": "📦",
        "restocked": "↩️",
    }

    for o in orders:
        fulfillment = o.get("fulfillment_status", "unfulfilled")
        emoji = FULFILLMENT_EMOJI.get(fulfillment, "📦")
        sym = o.get("currency_symbol", "$")

        conf = (
            f"  _(Confirmation: {o['confirmation_number']})_"
            if o.get("confirmation_number")
            else ""
        )
        lines.append(
            f"{emoji} **Order {o['order_number']}** — placed {o['created_at']}{conf}"
        )

        if o.get("cancelled_at"):
            reason = o.get("cancel_reason") or "no reason given"
            lines.append(f"   ❌ **Cancelled** ({reason.replace('_', ' ').title()})")
        else:
            payment_label = (
                (o.get("financial_status") or "unknown").replace("_", " ").title()
            )
            fulfillment_label = fulfillment.replace("_", " ").title()
            total = o.get("total_price") or "—"
            lines.append(
                f"   💳 Payment: **{payment_label}**  |  🚚 Fulfillment: **{fulfillment_label}**"
            )
            lines.append(f"   💰 Total: **{sym}{total}** {o.get('currency', '')}")

        items = o.get("line_items") or []
        if items:
            lines.append("   🛒 Items:")
            for li in items:
                sku_part = f" (SKU: {li['sku']})" if li.get("sku") else ""
                lines.append(
                    f"      • {li['quantity']}× {li['name']}{sku_part} — {sym}{li.get('price', '—')}"
                )

        tracking = o.get("tracking") or []
        if tracking:
            lines.append("   📦 Tracking:")
            for t in tracking:
                shipment_status = (
                    (t.get("status") or "in transit").replace("_", " ").title()
                )
                url_part = f"  🔗 {t['tracking_url']}" if t.get("tracking_url") else ""
                lines.append(
                    f"      • {t.get('company') or 'Carrier'}: **{t['tracking_number']}** — {shipment_status}{url_part}"
                )
        elif fulfillment != "fulfilled" and not o.get("cancelled_at"):
            lines.append(
                "   ⏳ Your order is being prepared — tracking will be available once shipped."
            )

        lines.append("")  # blank line between orders

    lines.append("Is there anything else I can help you with?")
    return "\n".join(lines)


# ===========================================================================
# SHOPIFY CART
# ===========================================================================


def _shopify_graphql(query: str) -> dict:
    cfg = _shop_cfg()
    url = f"https://{cfg['store']}/api/{cfg['api_version']}/graphql.json"
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Storefront-Access-Token": cfg["storefront_token"],
    }
    res = requests.post(url, json={"query": query}, headers=headers)
    return res.json()


def _create_cart() -> str:
    result = _shopify_graphql("mutation { cartCreate { cart { id } } }")
    return result["data"]["cartCreate"]["cart"]["id"]


def _add_item_to_cart(cart_id: str, variant_id: str, quantity: int) -> dict:
    variant_gid = f"gid://shopify/ProductVariant/{variant_id}"
    query = f"""mutation {{
      cartLinesAdd(cartId: "{cart_id}", lines: [{{merchandiseId: "{variant_gid}", quantity: {quantity}}}]) {{
        cart {{ id }}
      }}
    }}"""
    return _shopify_graphql(query)


def fetch_substitute_values(variant_ids: list, keys: tuple) -> dict:
    """{variant_id: raw metafield value} read live from Shopify (Admin API).
    Looks at variant AND product metafields; any metafield whose key is in `keys`."""
    ids = [f"gid://shopify/ProductVariant/{v}" for v in variant_ids if v]
    if not ids:
        return {}
    query = """
    query($ids: [ID!]!) {
      nodes(ids: $ids) {
        ... on ProductVariant {
          id
          metafields(first: 30) { edges { node { namespace key value } } }
          product { metafields(first: 30) { edges { node { namespace key value } } } }
        }
      }
    }"""
    try:
        cfg = _shop_cfg()
        res = requests.post(
            f"https://{cfg['store']}/admin/api/{cfg['api_version']}/graphql.json",
            json={"query": query, "variables": {"ids": ids}},
            headers={
                "X-Shopify-Access-Token": get_admin_access_token(cfg),
                "Content-Type": "application/json",
            },
            timeout=8,
        )
        data = res.json()
        out = {}
        for n in (data.get("data") or {}).get("nodes") or []:
            if not n:
                continue
            vid = n["id"].rsplit("/", 1)[-1]
            edges = (n.get("metafields") or {}).get("edges", []) + (
                (n.get("product") or {}).get("metafields") or {}
            ).get("edges", [])
            seen = [f'{e["node"]["namespace"]}.{e["node"]["key"]}' for e in edges]
            hit = next(
                (
                    e["node"]
                    for e in edges
                    if e["node"]["key"] in keys and e["node"].get("value")
                ),
                None,
            )
            if hit:
                out[vid] = hit["value"]
            else:
                logger.info(
                    f"fetch_substitute_values: variant {vid} metafields seen = {seen}"
                )
        return out
    except Exception as exc:
        logger.error(f"fetch_substitute_values error: {exc}")
        return {}


# ===========================================================================
# NLA → SUBSTITUTE & CATALOG LOOKUPS  (Shopify Admin GraphQL)
# ===========================================================================
SUBSTITUTE_META_KEYS = ("substitute_parts",)


_thread_local = threading.local()


def _get_shopify_session(shop_cfg: dict | None = None) -> requests.Session:
    """Thread-local keep-alive Session per Shopify store so TLS connections are reused."""
    cfg = shop_cfg or _shop_cfg()
    store_key = cfg["key"]
    sessions = getattr(_thread_local, "shopify_sessions", None)
    if sessions is None:
        sessions = {}
        _thread_local.shopify_sessions = sessions
    sess = sessions.get(store_key)
    if sess is None:
        sess = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        sess.mount("https://", adapter)
        sess.mount("http://", adapter)
        sess.headers.update({"Content-Type": "application/json"})
        sessions[store_key] = sess
    sess.headers["X-Shopify-Access-Token"] = get_admin_access_token(cfg)
    return sess


def _admin_graphql(query: str, variables: dict | None = None, timeout: int = 10) -> dict:
    """Execute a Shopify Admin GraphQL query using keep-alive pooling and throttle retry."""
    cfg = _shop_cfg()
    url = f"https://{cfg['store']}/admin/api/{cfg['api_version']}/graphql.json"
    sess = _get_shopify_session(cfg)
    payload = {"query": query, "variables": variables or {}}
    refreshed_on_401 = False
    for attempt in range(3):
        res = sess.post(url, json=payload, timeout=timeout)
        if (
            res.status_code == 401
            and not refreshed_on_401
            and not (cfg.get("access_token") or "").strip()
            and cfg.get("client_id")
            and cfg.get("client_secret")
        ):
            refreshed_on_401 = True
            sess.headers["X-Shopify-Access-Token"] = get_admin_access_token(
                cfg, force_refresh=True
            )
            continue
        if res.status_code == 429 and attempt < 2:
            retry_after = float(res.headers.get("Retry-After") or (0.6 * (attempt + 1)))
            time.sleep(min(retry_after, 3.0))
            continue
        if res.status_code != 200:
            return {"errors": [{"message": f"HTTP {res.status_code}: {res.text[:200]}"}]}
        data = res.json()
        errs = data.get("errors") or []
        if errs and attempt < 2 and any(
            "THROTTLED" in str((e.get("extensions") or {}).get("code") or e).upper()
            for e in errs
        ):
            time.sleep(0.6 * (attempt + 1))
            continue
        return data
    return {"errors": [{"message": "Shopify Admin GraphQL retries exhausted"}]}


_shop_name_cache: dict[str, str] = {}


def get_shop_display_name(shop_hint: str | None = None) -> str:
    """Return the store's display name from env ({SHOP}_DISPLAY_NAME) or Shopify shop.name."""
    cfg = Config.get_shopify_config(shop_hint)
    store_key = cfg["key"]
    env_name = (os.getenv(f"{store_key.upper()}_DISPLAY_NAME") or "").strip()
    if env_name:
        return env_name
    cached = _shop_name_cache.get(store_key)
    if cached:
        return cached
    try:
        url = f"https://{cfg['store']}/admin/api/{cfg['api_version']}/graphql.json"
        sess = _get_shopify_session(cfg)
        res = sess.post(url, json={"query": "{ shop { name } }"}, timeout=4)
        if res.status_code == 200:
            name = (
                ((res.json().get("data") or {}).get("shop") or {}).get("name") or ""
            ).strip()
            if name:
                _shop_name_cache[store_key] = name
                return name
    except Exception as exc:
        logger.debug(f"get_shop_display_name failed for {store_key}: {exc}")
    return (cfg.get("store") or store_key).strip()


def _norm_sku(s) -> str:
    return "".join(ch for ch in str(s or "").upper() if ch.isalnum())


def _text_from_metafield(raw) -> str:
    """Metafield value -> plain text (plain text, JSON list, or rich-text JSON)."""
    if not raw:
        return ""
    raw = str(raw).strip()
    if raw.startswith("["):
        try:
            arr = json.loads(raw)
            if isinstance(arr, list):
                return ", ".join(str(x) for x in arr)
        except Exception:
            pass
    if raw.startswith("{"):
        try:
            out = []

            def _walk(node):
                node = {str(k).lower(): v for k, v in node.items()}
                if node.get("type") == "text":
                    out.append(str(node.get("value", "")))
                for c in node.get("children") or []:
                    _walk(c)

            _walk(json.loads(raw))
            return ", ".join(out)
        except Exception:
            pass
    return raw


def _split_skus(raw) -> list:
    text = _text_from_metafield(raw)
    for sep in ("\n", ";", "|"):
        text = text.replace(sep, ",")
    out, seen = [], set()
    for tok in text.split(","):
        tok = tok.strip()
        if tok and _norm_sku(tok) not in seen:
            seen.add(_norm_sku(tok))
            out.append(tok)
    return out


_VARIANT_FIELDS = """
  id
  sku
  price
  barcode
  inventoryQuantity
  inventoryPolicy
  media(first: 1) { edges { node { ... on MediaImage { image { url } } } } }
  metafield(namespace: "custom", key: "substitute_parts") { value }
  product {
    title
    handle
    vendor
    productType
    tags
    status
    featuredMedia { ... on MediaImage { image { url } } }
    media(first: 5) { edges { node { ... on MediaImage { image { url } } } } }
    metafield(namespace: "custom", key: "substitute_parts") { value }
    models_meta: metafield(namespace: "custom", key: "models") { value }
    parts_meta: metafield(namespace: "custom", key: "parts") { value }
  }
"""


def _build_named_tags(tags: list) -> dict:
    """Build Algolia-compatible named_tags dict (e.g. webcat, subcate) from Shopify tags."""
    named: dict = {}
    webcats: list[str] = []
    for t in tags or []:
        if not isinstance(t, str) or ":" not in t:
            continue
        k, v = t.split(":", 1)
        kl = k.strip().lower()
        val = v.strip()
        if not val:
            continue
        if kl == "webcat":
            webcats.append(val)
        elif kl not in named:
            named[kl] = val
    if webcats:
        named["webcat"] = webcats[0] if len(webcats) == 1 else webcats
    return named


_GENERIC_PRODUCT_TYPES = frozenset(
    {
        "part",
        "parts",
        "nla",
        "model",
        "part with model",
        "part with model nla",
        "other",
        "other parts",
        "compatible parts",
        "other compatible parts",
    }
)


def is_generic_part_type(value: str | None) -> bool:
    """True for internal Shopify record/status labels rather than real part categories."""
    norm = re.sub(r"[-_\s]+", " ", str(value or "")).strip().lower()
    return not norm or norm in _GENERIC_PRODUCT_TYPES


def clean_real_part_type(value: str | None) -> str:
    """Return a customer-facing part category, or '' for generic Shopify labels."""
    text = str(value or "").strip()
    return "" if is_generic_part_type(text) else text


def _extract_part_type(named_tags: dict, hit: dict) -> str:
    """Return a customer-facing part_type from named_tags.webcat or non-generic product_type."""
    webcat = (named_tags or {}).get("webcat")
    candidates = list(webcat) if isinstance(webcat, list) else ([webcat] if webcat else [])
    for candidate in candidates:
        cleaned = clean_real_part_type(candidate)
        if cleaned:
            return cleaned
    return clean_real_part_type((hit or {}).get("product_type"))


def _extract_media_url(obj: dict | None) -> str:
    """Read URL from Shopify media/featuredMedia or legacy image/featuredImage."""
    if not obj:
        return ""
    if obj.get("url"):
        return str(obj["url"])
    if isinstance(obj.get("image"), dict) and obj["image"].get("url"):
        return str(obj["image"]["url"])
    for node in obj.get("nodes") or []:
        if (
            isinstance(node, dict)
            and isinstance(node.get("image"), dict)
            and node["image"].get("url")
        ):
            return str(node["image"]["url"])
    for edge in obj.get("edges") or []:
        node = (edge or {}).get("node") or {}
        if isinstance(node.get("image"), dict) and node["image"].get("url"):
            return str(node["image"]["url"])
        if node.get("url"):
            return str(node["url"])
    return ""


def _extract_media_urls(prod: dict) -> list[str]:
    """Read list of URLs from Shopify Product.media or legacy Product.images."""
    urls: list[str] = []
    media_obj = prod.get("media") or prod.get("images") or {}
    for node in media_obj.get("nodes") or []:
        u = _extract_media_url(node)
        if u and u not in urls:
            urls.append(u)
    for edge in media_obj.get("edges") or []:
        u = _extract_media_url((edge or {}).get("node") or {})
        if u and u not in urls:
            urls.append(u)
    return urls


def _variant_to_item(n: dict) -> dict:
    prod = n.get("product") or {}
    tags = prod.get("tags") or []
    named_tags = _build_named_tags(tags)
    ptype = prod.get("productType") or ""
    webcat = _extract_part_type(named_tags, {"product_type": ptype})
    raw_webcat = named_tags.get("webcat")
    webcat_str = (
        next((v for v in raw_webcat if v), "")
        if isinstance(raw_webcat, list)
        else (raw_webcat or "")
    )
    is_nla = (
        ptype.lower() == "nla"
        or str(webcat_str).lower() == "nla"
        or any(t.lower().replace(" ", "") in ("nla", "webcat_nla") for t in tags)
    )
    vid = str(n.get("id", "")).rsplit("/", 1)[-1]
    qty = n.get("inventoryQuantity") or 0
    raw = (
        (n.get("metafield") or {}).get("value")
        or ((prod.get("metafield") or {}).get("value"))
        or ""
    )
    models_raw = ((prod.get("models_meta") or {}).get("value")) or ""
    parts_raw = ((prod.get("parts_meta") or {}).get("value")) or ""
    img = (
        _extract_media_url(n.get("media"))
        or _extract_media_url(n.get("image"))
        or _extract_media_url(prod.get("featuredMedia"))
        or _extract_media_url(prod.get("featuredImage"))
        or ""
    )
    images = _extract_media_urls(prod)
    if not images and img:
        images = [img]
    handle = prod.get("handle") or ""
    try:
        price = float(n.get("price"))
    except (TypeError, ValueError):
        price = None
    return {
        "objectID": vid,
        "variant_id": vid,
        "sku": n.get("sku"),
        "part_number": n.get("sku"),
        "title": prod.get("title"),
        "handle": handle,
        "product_url": (
            f"{_shop_cfg()['public_url']}/products/{handle}" if handle else ""
        ),
        "image": img,
        "images": images,
        "price": price,
        "vendor": prod.get("vendor"),
        "product_type": ptype,
        "part_type": webcat,
        "tags": tags,
        "named_tags": named_tags,
        "meta": {
            "custom": {
                "models": models_raw,
                "parts": parts_raw,
                "substitute_parts": raw,
            }
        },
        "barcode": n.get("barcode"),
        "inventory_available": qty > 0 or n.get("inventoryPolicy") == "CONTINUE",
        "is_nla": is_nla,
        "status": prod.get("status"),
        "substitute_raw": raw,
    }


def fetch_variant_by_handle(handle: str) -> dict | None:
    """Find a live catalog product (first variant) by its Shopify handle."""
    handle = str(handle or "").strip().strip("/").lower()
    if "/products/" in handle:  # accept a full product URL too
        handle = handle.split("/products/", 1)[1].split("?")[0].strip("/")
    if not handle or " " in handle:
        return None
    query = """
    query($q: String!) {
      products(first: 1, query: $q) {
        edges {
          node {
            title handle vendor productType tags status
            featuredMedia { ... on MediaImage { image { url } } }
            metafield(namespace: "custom", key: "substitute_parts") { value }
            variants(first: 1) {
              edges {
                node {
                  id sku price barcode inventoryQuantity inventoryPolicy
                  media(first: 1) { edges { node { ... on MediaImage { image { url } } } } }
                  metafield(namespace: "custom", key: "substitute_parts") { value }
                }
              }
            }
          }
        }
      }
    }"""
    try:
        data = _admin_graphql(query, {"q": f"handle:{handle}"})
        if data.get("errors"):
            logger.warning(
                f"fetch_variant_by_handle({handle}) errors: {data['errors']}"
            )
            return None
        edges = ((data.get("data") or {}).get("products") or {}).get("edges") or []
    except Exception as exc:
        logger.warning(f"fetch_variant_by_handle({handle}) failed: {exc}")
        return None
    if not edges:
        logger.info(f"fetch_variant_by_handle({handle}): no product found")
        return None
    node = edges[0]["node"]
    if str(node.get("handle") or "").lower() != handle:
        return None
    v = (((node.get("variants") or {}).get("edges")) or [{}])[0].get("node") or {}
    if not v:
        return None
    v["product"] = {
        k: node.get(k)
        for k in (
            "title",
            "handle",
            "vendor",
            "productType",
            "tags",
            "status",
            "featuredMedia",
            "featuredImage",
            "metafield",
        )
    }
    item = _variant_to_item(v)
    if str(item.get("status") or "").upper() != "ACTIVE":
        logger.info(
            f"fetch_variant_by_handle({handle}): product status {item.get('status')}"
        )
        return None
    return item


def fetch_variant_by_sku(sku: str, prefer_vendor: str = "") -> dict | None:
    """Find a live catalog variant by SKU straight from Shopify."""
    sku = str(sku or "").strip()
    if not sku:
        return None
    query = (
        """
    query($q: String!) {
      productVariants(first: 10, query: $q) { edges { node { %s } } }
    }"""
        % _VARIANT_FIELDS
    )
    try:
        data = _admin_graphql(query, {"q": 'sku:"%s"' % sku.replace('"', "")})
        if data.get("errors"):
            logger.warning(f"fetch_variant_by_sku({sku}) errors: {data['errors']}")
            return None
        edges = ((data.get("data") or {}).get("productVariants") or {}).get(
            "edges"
        ) or []
    except Exception as exc:
        logger.warning(f"fetch_variant_by_sku({sku}) failed: {exc}")
        return None
    want = _norm_sku(sku)
    all_items = [_variant_to_item(e["node"]) for e in edges if e.get("node")]
    logger.info(
        f"fetch_variant_by_sku({sku}): {len(all_items)} variant(s) returned = "
        f"{[(i['sku'], i['status'], i['product_type']) for i in all_items]}"
    )
    items = [
        it
        for it in all_items
        if _norm_sku(it["sku"]) == want
        and str(it.get("status") or "").upper() == "ACTIVE"
        and str(it.get("product_type") or "").lower() != "model"
    ]
    if not items:
        return None
    pool = [it for it in items if not it["is_nla"]] or items
    for it in pool:
        if (
            prefer_vendor
            and str(it.get("vendor") or "").lower() == prefer_vendor.lower()
        ):
            return it
    return pool[0]


def resolve_nla_substitutes(products: list, max_hops: int = 2) -> list:
    """Replace each NLA product with its substitute (Shopify custom.substitute_parts).
    NLA with no usable substitute is left untouched."""
    if not products or not any(p.get("is_nla") for p in products):
        return products

    present = {_norm_sku(p.get("sku")) for p in products}
    out, added = [], set()
    for p in products:
        if not p.get("is_nla"):
            out.append(p)
            continue
        oid = str(p.get("objectID") or "")  # Algolia objectID = Shopify variant id
        skus = _split_skus(
            fetch_substitute_values([oid], SUBSTITUTE_META_KEYS).get(oid, "")
        )
        if not skus:
            logger.info(f"NLA {p.get('sku')}: no substitute_parts set in Shopify")
            out.append(p)
            continue
        logger.info(f"NLA {p.get('sku')}: substitute_parts → {skus}")
        sub, hops, tried = None, 0, {_norm_sku(p.get("sku"))}
        while skus and sub is None and hops <= max_hops:
            nxt = []
            for s in skus:
                if _norm_sku(s) in tried:
                    continue
                tried.add(_norm_sku(s))
                cand = fetch_variant_by_handle(s) or fetch_variant_by_sku(
                    s, p.get("vendor") or ""
                )
                logger.info(f"   substitute lookup '{s}' → {cand and cand.get('sku')}")
                if not cand:
                    continue
                if cand["is_nla"]:  # substitute is NLA too: follow its own
                    nxt.extend(_split_skus(cand.get("substitute_raw")))
                    continue
                sub = cand
                break
            skus, hops = nxt, hops + 1

        if not sub:
            out.append(p)
            continue
        key = _norm_sku(sub.get("sku"))
        if key in present or key in added:  # substitute already in the results
            # keep that card and mark it as the replacement
            for q in list(out) + list(products):
                if _norm_sku(q.get("sku")) == key and not q.get("substitute_for"):
                    q["substitute_for"] = {
                        "sku": p.get("sku"),
                        "title": p.get("title"),
                    }
            continue
        added.add(key)
        mpt = p.get("matched_part_type")
        out.append(
            {
                "objectID": sub["objectID"],
                "variant_id": sub["variant_id"],
                "sku": sub["sku"],
                "part_number": sub["sku"],
                "title": sub["title"],
                "handle": sub["handle"],
                "image": sub["image"],
                "price": sub["price"],
                "vendor": sub["vendor"],
                "product_type": sub["product_type"],
                "part_type": sub["part_type"],
                "tags": sub["tags"],
                "barcode": sub["barcode"],
                "inventory_available": sub["inventory_available"],
                "is_nla": False,
                "matched_part_type": mpt,
                "matched_part_types": p.get("matched_part_types")
                or ([mpt] if mpt else []),
                "substitute_for": {"sku": p.get("sku"), "title": p.get("title")},
            }
        )
        logger.info(f"NLA {p.get('sku')} → substitute {sub['sku']}")
    return out


# ===========================================================================
# SHOPIFY CATALOG SEARCH, MODEL/PART LOOKUPS & COMPATIBILITY
# ===========================================================================

_PRODUCT_CATALOG_QUERY = """
query ($q: String!, $n: Int!) {
  products(first: $n, query: $q) {
    edges {
      node {
        title
        handle
        vendor
        productType
        tags
        status
        featuredMedia { ... on MediaImage { image { url } } }
        media(first: 5) { edges { node { ... on MediaImage { image { url } } } } }
        metafield(namespace: "custom", key: "substitute_parts") { value }
        models_meta: metafield(namespace: "custom", key: "models") { value }
        parts_meta: metafield(namespace: "custom", key: "parts") { value }
        variants(first: 10) {
          edges {
            node {
              id
              sku
              price
              barcode
              inventoryQuantity
              inventoryPolicy
              media(first: 1) { edges { node { ... on MediaImage { image { url } } } } }
              metafield(namespace: "custom", key: "substitute_parts") { value }
            }
          }
        }
      }
    }
  }
}
"""

_PARTS_BATCH_QUERY = """
query ($q: String!, $n: Int!) {
  products(first: $n, query: $q) {
    edges {
      node {
        title
        handle
        vendor
        productType
        tags
        status
        featuredMedia { ... on MediaImage { image { url } } }
        metafield(namespace: "custom", key: "substitute_parts") { value }
        variants(first: 10) {
          edges {
            node {
              id
              sku
              price
              barcode
              inventoryQuantity
              inventoryPolicy
              media(first: 1) { edges { node { ... on MediaImage { image { url } } } } }
              metafield(namespace: "custom", key: "substitute_parts") { value }
            }
          }
        }
      }
    }
  }
}
"""

_PARTS_BATCH_VARIANT_QUERY = """
query ($q: String!, $n: Int!) {
  productVariants(first: $n, query: $q) {
    edges {
      node {
        id
        sku
        price
        barcode
        inventoryQuantity
        inventoryPolicy
        media(first: 1) { edges { node { ... on MediaImage { image { url } } } } }
        metafield(namespace: "custom", key: "substitute_parts") { value }
        product {
          title
          handle
          vendor
          productType
          tags
          status
          featuredMedia { ... on MediaImage { image { url } } }
          metafield(namespace: "custom", key: "substitute_parts") { value }
        }
      }
    }
  }
}
"""

_MODEL_PAGE_QUERY = """
query ($q: String!, $n: Int!) {
  products(first: $n, query: $q) {
    edges {
      node {
        title
        handle
        vendor
        productType
        tags
        status
        featuredMedia { ... on MediaImage { image { url } } }
        parts_meta: metafield(namespace: "custom", key: "parts") { value }
        variants(first: 1) {
          edges {
            node {
              id
              sku
              price
              barcode
              inventoryQuantity
              inventoryPolicy
            }
          }
        }
      }
    }
  }
}
"""

_LIGHT_PRODUCT_QUERY = """
query ($q: String!, $n: Int!) {
  products(first: $n, query: $q) {
    edges {
      node {
        title
        handle
        vendor
        productType
        tags
        status
        variants(first: 1) {
          edges {
            node {
              id
              sku
            }
          }
        }
      }
    }
  }
}
"""

_LIGHT_VARIANT_QUERY = """
query ($q: String!, $n: Int!) {
  productVariants(first: $n, query: $q) {
    edges {
      node {
        id
        sku
        product {
          title
          handle
          vendor
          productType
          tags
          status
          models_meta: metafield(namespace: "custom", key: "models") { value }
        }
      }
    }
  }
}
"""

_NO_COPY_SHOPIFY_FILTER = (
    'status:active '
    '-product_type:"Part with Model" '
    '-product_type:"Part with Model NLA" '
    '-product_type:"Model" '
    '-tag:"Part-with-model"'
)

_VARIANT_CATALOG_QUERY = (
    """
query ($q: String!, $n: Int!) {
  productVariants(first: $n, query: $q) {
    edges {
      node { %s }
    }
  }
}
"""
    % _VARIANT_FIELDS
)


def _clean_query_term(val: str) -> str:
    return re.sub(r'["\\]', " ", str(val or "")).strip()


def _is_active(item: dict) -> bool:
    return str(item.get("status") or "").upper() == "ACTIVE"


def _is_part_with_model_copy(item: dict) -> bool:
    ptype = (item.get("product_type") or "").strip().lower()
    tags_lower = {str(t).strip().lower() for t in (item.get("tags") or [])}
    return (
        ptype in ("part with model", "part with model nla")
        or "part-with-model" in tags_lower
    )


def _product_node_to_items(node: dict) -> list[dict]:
    if not node:
        return []
    v_edges = (node.get("variants") or {}).get("edges") or []
    prod_dict = {
        k: node.get(k)
        for k in (
            "title",
            "handle",
            "vendor",
            "productType",
            "tags",
            "status",
            "featuredMedia",
            "media",
            "featuredImage",
            "images",
            "metafield",
            "models_meta",
            "parts_meta",
        )
    }
    items: list[dict] = []
    for edge in v_edges:
        v = (edge or {}).get("node") or {}
        if not v:
            continue
        v_copy = dict(v)
        v_copy["product"] = prod_dict
        items.append(_variant_to_item(v_copy))
    return items


def _product_node_to_item(node: dict) -> dict | None:
    items = _product_node_to_items(node)
    return items[0] if items else None


def _query_variants_shopify(
    query_str: str, first: int = 25, *, gql: str = _VARIANT_CATALOG_QUERY
) -> list[dict]:
    if not query_str:
        return []
    data = _admin_graphql(gql, {"q": query_str, "n": first})
    if data.get("errors"):
        logger.warning(
            f"_query_variants_shopify({query_str!r}) errors: {data['errors']}"
        )
        return []
    edges = ((data.get("data") or {}).get("productVariants") or {}).get("edges") or []
    out: list[dict] = []
    for e in edges:
        node = (e or {}).get("node")
        if not node:
            continue
        item = _variant_to_item(node)
        if _is_active(item):
            out.append(item)
    return out


def _query_products_shopify(
    query_str: str,
    first: int = 25,
    *,
    multi_variant: bool = False,
    gql: str = _PRODUCT_CATALOG_QUERY,
) -> list[dict]:
    if not query_str:
        return []
    data = _admin_graphql(gql, {"q": query_str, "n": first})
    if data.get("errors"):
        logger.warning(
            f"_query_products_shopify({query_str!r}) errors: {data['errors']}"
        )
        return []
    edges = ((data.get("data") or {}).get("products") or {}).get("edges") or []
    out: list[dict] = []
    for e in edges:
        node = (e or {}).get("node") or {}
        items = _product_node_to_items(node) if multi_variant else [_product_node_to_item(node)]
        for item in items:
            if item and _is_active(item):
                out.append(item)
    return out


_PART_HITS_TTL = 600.0
_part_hits_cache: dict[str, tuple[float, list[dict]]] = {}
_part_hits_lock = threading.Lock()
_dup_variants_cache: dict[str, tuple[float, list[dict]]] = {}


def search_part_variants_fast(part_number: str) -> list[dict]:
    """Fast variant lookup for duplicate-vendor expansion; uses batch cache if warm."""
    key = _norm_sku(part_number)
    if not key:
        return []
    ck = _shop_cache_key(key)
    now = time.time()
    with _part_hits_lock:
        entry = _dup_variants_cache.get(ck)
        if entry and now - entry[0] < _PART_HITS_TTL:
            return entry[1]
        full_entry = _part_hits_cache.get(ck)
        if full_entry and now - full_entry[0] < _PART_HITS_TTL:
            return full_entry[1]
    return search_by_part_number(part_number)


def search_by_part_number(part_number: str) -> list[dict]:
    """Direct SKU lookup in Shopify Admin GraphQL (with short-TTL cache).

    1) Query real Part / NLA products first (excluding 'Part with Model' copies
       inside Shopify so popular SKUs' copies never crowd out the real part).
    2) If no exact normalized match was found, fall back to unfiltered variant
       lookup (for SKUs that exist only as 'Part with Model' copies) and loose
       keyword search.
    """
    part_num_clean = str(part_number or "").strip()
    if not part_num_clean:
        return []
    q_esc = _clean_query_term(part_num_clean)
    if not q_esc:
        return []
    key = _norm_sku(part_num_clean)
    ck = _shop_cache_key(key)
    now = time.time()
    with _part_hits_lock:
        cached = _part_hits_cache.get(ck)
        if cached and now - cached[0] < _PART_HITS_TTL:
            return cached[1]

    # 1. Real-only Shopify query so 'Part with Model' copies never exhaust the page
    real_hits = _query_products_shopify(
        f'sku:"{q_esc}" {_NO_COPY_SHOPIFY_FILTER}',
        first=25,
        multi_variant=True,
    )
    real_hits = [
        h
        for h in real_hits
        if not _is_part_with_model_copy(h)
        and (h.get("product_type") or "").strip().lower() != "model"
    ]
    hits = list(real_hits)
    seen = {h.get("objectID") for h in hits}

    # 2. Fallback to unfiltered variant SKU lookup if no real exact match found
    if not any(_norm_sku(h.get("sku")) == key for h in hits):
        raw_hits = _query_variants_shopify(f'sku:"{q_esc}"', first=30)
        raw_real = [
            h
            for h in raw_hits
            if not _is_part_with_model_copy(h)
            and (h.get("product_type") or "").strip().lower() != "model"
        ]
        raw_copy = [
            h
            for h in raw_hits
            if _is_part_with_model_copy(h)
            and (h.get("product_type") or "").strip().lower() != "model"
        ]
        for h in raw_real + raw_copy:
            if h.get("objectID") not in seen:
                seen.add(h.get("objectID"))
                hits.append(h)

    # 3. Loose search for separator/suffix variations
    if not any(_norm_sku(h.get("sku")) == key for h in hits):
        loose_real = _query_products_shopify(
            f'{q_esc} {_NO_COPY_SHOPIFY_FILTER}',
            first=20,
            multi_variant=True,
        )
        loose_real = [
            h
            for h in loose_real
            if not _is_part_with_model_copy(h)
            and (h.get("product_type") or "").strip().lower() != "model"
        ]
        for h in loose_real:
            if h.get("objectID") not in seen:
                seen.add(h.get("objectID"))
                hits.append(h)

    if hits:
        with _part_hits_lock:
            _part_hits_cache[ck] = (time.time(), hits)
            _dup_variants_cache[ck] = (time.time(), hits)
    return hits


_MODEL_HITS_TTL = 600.0
_model_hits_cache: dict[str, tuple[float, list[dict]]] = {}
_model_hits_lock = threading.Lock()


def search_by_model_number(model_number: str) -> list[dict]:
    """Return Model-type product(s) from Shopify for a given model SKU (cached)."""
    model_clean = str(model_number or "").strip()
    if not model_clean:
        return []
    q_esc = _clean_query_term(model_clean)
    if not q_esc:
        return []
    target = _norm_sku(model_clean)
    ck = _shop_cache_key(target)

    now = time.time()
    with _model_hits_lock:
        cached = _model_hits_cache.get(ck)
        if cached and now - cached[0] < _MODEL_HITS_TTL:
            return cached[1]

    hits = _query_products_shopify(
        f'sku:"{q_esc}" product_type:"Model" status:active',
        first=10,
        gql=_MODEL_PAGE_QUERY,
    )
    if hits:
        exact = [h for h in hits if _norm_sku(h.get("sku")) == target]
        res = exact or hits
    else:
        kw_hits = _query_products_shopify(
            f'{q_esc} product_type:"Model" status:active',
            first=20,
            gql=_MODEL_PAGE_QUERY,
        )
        res = [h for h in kw_hits if _norm_sku(h.get("sku")) == target]

    if res:
        with _model_hits_lock:
            _model_hits_cache[ck] = (time.time(), res)
    return res


_model_page_cache: dict[str, dict] = {}
_model_page_miss: dict[str, float] = {}
_MODEL_PAGE_MISS_TTL = 300.0


def _subcate_from_hit(hit: dict) -> str:
    """Read the `subcate` value (e.g. Shopify tag 'subcate:Dryer') from a catalog hit."""
    nt = hit.get("named_tags") or {}
    val = nt.get("subcate") if isinstance(nt, dict) else None
    if isinstance(val, (list, tuple)):
        val = next((v for v in val if v), "")
    if not val:
        for t in hit.get("tags") or []:
            if isinstance(t, str) and t.lower().startswith("subcate:"):
                val = t.split(":", 1)[1]
                break
    return str(val or "").strip()


def get_model_page_info(model_number: str) -> dict | None:
    """{"vendor": str, "appliance": str} for a model's Model-type product in Shopify."""
    key = _norm_sku(model_number)
    if not key:
        return None
    ck = _shop_cache_key(key)
    cached = _model_page_cache.get(ck)
    if cached is not None:
        return cached
    if time.time() - _model_page_miss.get(ck, 0.0) < _MODEL_PAGE_MISS_TTL:
        return None

    try:
        hits = search_by_model_number(model_number)
    except Exception as exc:
        logger.warning(f"get_model_page_info failed for {model_number}: {exc}")
        return None

    if not hits:
        _model_page_miss[ck] = time.time()
        logger.info(f"get_model_page_info: no Model page found for {model_number}")
        return None

    vendor = next(
        (str(h.get("vendor") or "").strip() for h in hits if h.get("vendor")), ""
    )
    subcate = next((_subcate_from_hit(h) for h in hits if _subcate_from_hit(h)), "")
    appliance = subcate.split("|")[0].strip().lower() if subcate else ""
    title = next(
        (str(h.get("title") or "").strip() for h in hits if h.get("title")), ""
    )
    handle = next(
        (str(h.get("handle") or "").strip() for h in hits if h.get("handle")), ""
    )
    product_id = next(
        (
            str(h.get("sku") or h.get("objectID") or "").strip()
            for h in hits
            if h.get("sku") or h.get("objectID")
        ),
        "",
    )
    info = {
        "vendor": vendor,
        "appliance": appliance,
        "title": title,
        "handle": handle,
        "product_id": product_id or model_number,
        "model_number": model_number,
    }
    _model_page_cache[ck] = info
    logger.info(
        f"get_model_page_info: model={model_number} -> vendor='{vendor}' subcate='{subcate}' appliance='{appliance}'"
    )
    return info


def get_model_brand(model_number: str) -> str | None:
    """Brand for a model number = Shopify vendor of its Model-type product."""
    info = get_model_page_info(model_number)
    return (info or {}).get("vendor") or None


def get_model_appliance(model_number: str) -> str | None:
    """Appliance type for a model from the `subcate:` tag on its Model product."""
    info = get_model_page_info(model_number)
    return (info or {}).get("appliance") or None


_part_page_cache: dict[str, dict] = {}


def get_part_page_info(part_number: str) -> dict | None:
    """{"vendor", "appliance", "part_type", "title"} from the part's Shopify product."""
    key = _norm_sku(part_number)
    if not key:
        return None
    ck = _shop_cache_key(key)
    cached = _part_page_cache.get(ck)
    if cached is not None:
        return cached

    try:
        hits = search_by_part_number(part_number)
    except Exception as exc:
        logger.warning(f"get_part_page_info failed for {part_number}: {exc}")
        return None

    hit = next((h for h in hits if _norm_sku(h.get("sku")) == key), None)
    if not hit:
        logger.info(f"get_part_page_info: no exact SKU hit for {part_number}")
        return None

    subcate = _subcate_from_hit(hit)
    _pt = str(_extract_part_type(hit.get("named_tags") or {}, hit) or "").strip()
    if _pt.lower() in ("part", "nla", "model"):
        _pt = ""
    info = {
        "vendor": str(hit.get("vendor") or "").strip(),
        "appliance": subcate.split("|")[0].strip().lower() if subcate else "",
        "part_type": _pt,
        "title": str(hit.get("title") or "").strip(),
    }
    _part_page_cache[ck] = info
    logger.info(
        f"get_part_page_info: part={part_number} -> vendor='{info['vendor']}' "
        f"subcate='{subcate}' appliance='{info['appliance']}'"
    )
    return info


def normalize_part_type(value: str | list | None) -> list[str]:
    """Canonical expansion of a part_type string to webcat values."""
    if not value:
        return []
    if isinstance(value, list):
        value = value[0] if value else ""
    value = value.strip().lower()

    mapping = {
        "door gasket": ["Gasket", "Gasket | Seal"],
        "gasket": ["Gasket", "Gasket | Seal"],
        "filter": ["Water Filter", "Air Filter"],
        "ice maker": ["Ice Maker"],
        "drain pump": ["Drain Pump"],
        "water inlet valve": ["Water Inlet Valve"],
        "fan motor": ["Fan Motor"],
        "compressor": ["Compressor"],
        "thermostat": ["Thermostat"],
        "belt": ["Belt"],
    }
    return mapping.get(value, [value.title()])


def _reconstruct_rich_text_json(raw) -> str | None:
    if isinstance(raw, list):
        if not raw:
            return None
        if len(raw) == 1:
            return raw[0]
        return '","'.join(str(x) for x in raw)
    return raw or None


def _parse_rich_skus(raw, label: str = "") -> list[str]:
    """Parse SKUs/models from a Shopify metafield value (rich-text JSON, JSON list, or CSV)."""
    if not raw:
        return []
    raw_val = _reconstruct_rich_text_json(raw)
    if not raw_val:
        return []
    s = str(raw_val).strip()
    if s.startswith("["):
        try:
            arr = json.loads(s)
            if isinstance(arr, list):
                return [str(x).strip() for x in arr if str(x).strip()]
        except Exception:
            pass
    if s.startswith("{"):
        try:
            doc = json.loads(s)
            parsed: list[str] = []

            def _walk(node):
                if node.get("type") == "text":
                    parsed.extend(
                        [
                            tok.strip()
                            for tok in re.split(r"[,;\n\r]+", str(node.get("value", "")))
                            if tok.strip()
                        ]
                    )
                for c in node.get("children", []) or []:
                    _walk(c)

            _walk(doc)
            return parsed
        except Exception as exc:
            logger.warning(
                f"_parse_rich_skus ({label}): JSON parse failed: {exc} | raw[:200]={s[:200]!r}"
            )
    return [tok.strip() for tok in re.split(r"[,;\n\r]+", s) if tok.strip()]


def _parse_parts_from_meta(meta: dict) -> list[str]:
    """Extract a Model page's compatible part numbers from custom.parts."""
    custom = (meta or {}).get("custom") or {}
    return _parse_rich_skus(custom.get("parts", ""), label="parts")


def _parse_models_from_meta(meta: dict, part_sku: str = "") -> list[str]:
    """Extract compatible model numbers from a Part's custom.models metafield."""
    custom = (meta or {}).get("custom") or {}
    return _parse_rich_skus(custom.get("models", ""), label=f"models:{part_sku}")


def _lookup_skus_shopify(sku_batch: list[str], *, real_only: bool = True) -> dict[str, dict]:
    """Batch-resolve SKUs via Shopify Admin GraphQL.

    When real_only=True, excludes 'Part with Model' copies inside the Shopify
    query so popular SKUs' copies cannot fill the page and drop other SKUs
    in the same batch.
    """
    if not sku_batch:
        return {}
    terms = []
    for s in sku_batch:
        clean = _clean_query_term(s)
        if clean:
            terms.append(f'sku:"{clean}"')
    if not terms:
        return {}

    wanted = {_norm_sku(s) for s in sku_batch}
    real_found: dict[str, dict] = {}
    copy_found: dict[str, dict] = {}

    if real_only:
        or_clause = " OR ".join(terms)
        query_str = f"({or_clause}) {_NO_COPY_SHOPIFY_FILTER}"
        hits = _query_products_shopify(
            query_str, first=100, multi_variant=True, gql=_PARTS_BATCH_QUERY
        )
        by_sku_real: dict[str, list[dict]] = {}
        for hit in hits:
            if (hit.get("product_type") or "").strip().lower() == "model":
                continue
            hit_norm = _norm_sku(hit.get("sku"))
            if hit_norm not in wanted:
                continue
            if _is_part_with_model_copy(hit):
                copy_found.setdefault(hit_norm, hit)
            else:
                real_found.setdefault(hit_norm, hit)
                by_sku_real.setdefault(hit_norm, []).append(hit)
        if by_sku_real:
            now = time.time()
            with _part_hits_lock:
                for kn, vlist in by_sku_real.items():
                    _dup_variants_cache[_shop_cache_key(kn)] = (now, vlist)
        for k, v in copy_found.items():
            real_found.setdefault(k, v)
        return real_found

    query_str = " OR ".join(terms)
    hits = _query_variants_shopify(
        query_str,
        first=min(max(len(terms) * 6, 50), 250),
        gql=_PARTS_BATCH_VARIANT_QUERY,
    )
    for hit in hits:
        if (hit.get("product_type") or "").strip().lower() == "model":
            continue
        hit_norm = _norm_sku(hit.get("sku"))
        if hit_norm not in wanted:
            continue
        if _is_part_with_model_copy(hit):
            copy_found.setdefault(hit_norm, hit)
        else:
            real_found.setdefault(hit_norm, hit)

    for k, v in copy_found.items():
        real_found.setdefault(k, v)
    return real_found


def _chunk_skus_by_query_budget(
    skus: list[str], max_items: int = 20, max_query_chars: int = 700
) -> list[list[str]]:
    chunks: list[list[str]] = []
    current: list[str] = []
    current_chars = 0
    for sku in skus:
        clean = _clean_query_term(sku)
        if not clean:
            continue
        added = len(clean) + 10  # 'sku:"..." OR '
        if current and (len(current) >= max_items or current_chars + added > max_query_chars):
            chunks.append(current)
            current = [sku]
            current_chars = added
        else:
            current.append(sku)
            current_chars += added
    if current:
        chunks.append(current)
    return chunks

def _reverse_scan_parts_for_model(model_number: str, limit: int = 100) -> list[dict]:
    """Fallback when no Model page or custom.parts metafield exists in Shopify."""
    q_esc = _clean_query_term(model_number)
    if not q_esc:
        return []
    model_norm = _norm_sku(model_number)
    query_str = (
        f'{q_esc} status:active '
        '(product_type:"Part" OR product_type:"NLA" '
        'OR product_type:"Part with Model" OR product_type:"Part with Model NLA")'
    )
    hits = _query_products_shopify(query_str, first=min(limit, 100))
    seen_skus: set[str] = set()
    enriched: list[dict] = []
    for hit in hits:
        sku = hit.get("sku") or hit.get("objectID")
        norm = _norm_sku(sku)
        if not sku or norm in seen_skus:
            continue
        compatible_models = _parse_models_from_meta(hit.get("meta") or {}, str(sku))
        title_str = str(hit.get("title") or "")
        if compatible_models:
            if not any(model_norm == _norm_sku(m) for m in compatible_models):
                continue
        elif model_norm not in _norm_sku(title_str):
            continue
        seen_skus.add(norm)
        enriched.append(hit)
    logger.info(
        f"_reverse_scan_parts_for_model (Shopify): model={model_number} -> {len(enriched)} part(s)"
    )
    return enriched


def get_parts_for_model(model_number: str, batch_size: int = 20) -> list[dict]:
    """Resolve all compatible parts for a model from its Shopify Model product."""
    target = _norm_sku(model_number)
    if not target:
        return []

    model_hits = search_by_model_number(model_number)
    model_hit = next(
        (
            h
            for h in model_hits
            if (h.get("product_type") or "").strip().lower() == "model"
            and _norm_sku(h.get("sku")) == target
        ),
        None,
    )

    if not model_hit:
        logger.warning(
            f"get_parts_for_model: no Shopify Model product matched '{model_number}' "
            f"— falling back to targeted reverse search"
        )
        return _reverse_scan_parts_for_model(model_number)

    sku_list = _parse_parts_from_meta(model_hit.get("meta") or {})
    if not sku_list:
        logger.info(
            f"get_parts_for_model: Model page for {model_number} has no custom.parts "
            f"— falling back to targeted reverse search"
        )
        return _reverse_scan_parts_for_model(model_number)

    logger.info(
        f"get_parts_for_model: model={model_number} -> {len(sku_list)} SKUs in custom.parts"
    )

    unique_skus: list[str] = []
    seen_input: set[str] = set()
    for s in sku_list:
        ns = _norm_sku(s)
        if s and ns and ns not in seen_input:
            seen_input.add(ns)
            unique_skus.append(s)

    chunks = _chunk_skus_by_query_budget(
        unique_skus, max_items=min(max(batch_size, 25), 25), max_query_chars=1200
    )
    found_map: dict[str, dict] = {}

    if len(chunks) == 1:
        found_map.update(_lookup_skus_shopify(chunks[0], real_only=True))
    else:
        with ThreadPoolExecutor(max_workers=5) as pool:
            for chunk_res in pool.map(
                Config.wrap_context(lambda c: _lookup_skus_shopify(c, real_only=True)),
                chunks,
            ):
                found_map.update(chunk_res)

    # Second pass for any SKUs not returned by real-only product search
    # (e.g. SKUs that only exist as 'Part with Model' copies or variant-only matches)
    missing = [s for s in unique_skus if _norm_sku(s) not in found_map]
    if missing:
        miss_chunks = _chunk_skus_by_query_budget(missing, max_items=10)
        with ThreadPoolExecutor(max_workers=4) as pool:
            for chunk_res in pool.map(
                Config.wrap_context(lambda c: _lookup_skus_shopify(c, real_only=False)),
                miss_chunks,
            ):
                found_map.update(chunk_res)

    enriched: list[dict] = []
    seen_out: set[str] = set()
    for s in unique_skus:
        hit = found_map.get(_norm_sku(s))
        if not hit:
            continue
        sku = hit.get("sku") or hit.get("objectID")
        norm = _norm_sku(sku)
        if not sku or norm in seen_out:
            continue
        seen_out.add(norm)
        enriched.append(hit)

    parts_preview = "\n".join(
        f"   [{idx}] sku={p.get('sku')!r} | part_type={p.get('part_type')!r} | title={p.get('title')!r}"
        for idx, p in enumerate(enriched, 1)
    )
    logger.info(
        f"get_parts_for_model: model={model_number} -> resolved "
        f"{len(enriched)}/{len(unique_skus)} SKUs from Shopify"
        + (f":\n{parts_preview}" if parts_preview else "")
    )
    return enriched


_model_parts_cache: dict[str, list[dict]] = {}
_model_parts_cache_guard = threading.Lock()
_model_parts_locks: dict[str, threading.Lock] = {}
_model_parts_locks_guard = threading.Lock()


def _get_model_fetch_lock(key: str) -> threading.Lock:
    with _model_parts_locks_guard:
        lock = _model_parts_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _model_parts_locks[key] = lock
        return lock


def clear_model_parts_cache() -> None:
    """Clear all entries from the process-wide model->parts cache."""
    with _model_parts_cache_guard:
        _model_parts_cache.clear()
    logger.info("clear_model_parts_cache: process-wide cache cleared")


def get_cached_parts_for_model(model_number: str) -> list[dict] | None:
    """Non-blocking peek of the process-wide model->parts cache."""
    if not model_number:
        return None
    key = _shop_cache_key(_norm_sku(model_number))
    with _model_parts_cache_guard:
        return _model_parts_cache.get(key)


def get_parts_for_model_blocking(model_number: str) -> list[dict]:
    """Cache-or-fetch model parts from Shopify, coalescing concurrent callers."""
    if not model_number:
        return []
    key = _shop_cache_key(_norm_sku(model_number))

    with _model_parts_cache_guard:
        cached = _model_parts_cache.get(key)
    if cached is not None:
        return cached

    lock = _get_model_fetch_lock(key)
    with lock:
        with _model_parts_cache_guard:
            cached = _model_parts_cache.get(key)
        if cached is not None:
            return cached

        logger.info(
            f"get_parts_for_model_blocking: CACHE MISS for model={model_number} — fetching from Shopify"
        )
        fetched = get_parts_for_model(model_number)
        with _model_parts_cache_guard:
            _model_parts_cache[key] = fetched
        return fetched


def prefetch_parts_for_model(model_number: str) -> None:
    """Background warm of the process-wide model->parts cache."""
    if not model_number:
        return
    key = _shop_cache_key(_norm_sku(model_number))

    with _model_parts_cache_guard:
        if key in _model_parts_cache:
            return

    lock = _get_model_fetch_lock(key)
    if lock.locked():
        return

    ctx = copy_context()

    def _worker():
        get_parts_for_model_blocking(model_number)

    threading.Thread(
        target=ctx.run,
        args=(_worker,),
        daemon=True,
        name=f"prefetch-parts-{key[0]}-{key[1]}",
    ).start()


def search_parts_by_model_and_type(model_number: str, part_type: str) -> list[dict]:
    """Return parts matching the given model number and part type (webcat/title)."""
    model_clean = str(model_number or "").strip()
    pt_raw = str(part_type or "").strip()
    if not model_clean or not pt_raw:
        return []

    terms = [pt_raw.lower()] + [t.lower() for t in normalize_part_type(pt_raw)]
    terms = list(dict.fromkeys(t for t in terms if t))

    def _matches_type(hit: dict) -> bool:
        nt = hit.get("named_tags") or {}
        wc = nt.get("webcat") or ""
        wc_str = " ".join(wc) if isinstance(wc, list) else str(wc)
        tags_str = " ".join(str(t) for t in (hit.get("tags") or []))
        hay = " ".join(
            [
                wc_str,
                str(hit.get("part_type") or ""),
                str(hit.get("title") or ""),
                tags_str,
            ]
        ).lower()
        return any(
            t in hay or all(w in hay for w in t.split() if len(w) > 2)
            for t in terms
        )

    model_parts = get_parts_for_model_blocking(model_clean)
    matched = [p for p in model_parts if _matches_type(p)]
    if matched:
        return matched

    # Fallback: query Shopify by webcat tag / part_type and verify custom.models
    model_norm = _norm_sku(model_clean)
    pt_esc = _clean_query_term(pt_raw)
    tag_queries = [f'tag:"webcat:{pt_esc}" status:active product_type:"Part"']
    for cand in normalize_part_type(pt_raw):
        c_esc = _clean_query_term(cand)
        if c_esc and c_esc.lower() != pt_esc.lower():
            tag_queries.append(f'tag:"webcat:{c_esc}" status:active product_type:"Part"')

    fallback_hits: list[dict] = []
    seen_ids: set[str] = set()
    for tq in tag_queries[:3]:
        for hit in _query_products_shopify(tq, first=40):
            oid = hit.get("objectID")
            if oid in seen_ids:
                continue
            models = _parse_models_from_meta(hit.get("meta") or {}, str(hit.get("sku") or ""))
            if any(_norm_sku(m) == model_norm for m in models):
                seen_ids.add(oid)
                fallback_hits.append(hit)
    return fallback_hits


_SAMPLE_MODELS_TTL = 3600.0
_sample_models_cache: dict[tuple, tuple[float, list[str]]] = {}

_MODEL_PARTS_LIGHT_QUERY = """
query ($q: String!, $n: Int!) {
  products(first: $n, query: $q) {
    edges {
      node {
        title
        handle
        vendor
        productType
        tags
        status
        parts_meta: metafield(namespace: "custom", key: "parts") { value }
        variants(first: 1) {
          edges {
            node {
              id
              sku
            }
          }
        }
      }
    }
  }
}
"""


def _part_hit_matches_terms(hit: dict, pt_terms: list[str]) -> bool:
    """True when a Part hit matches at least one requested part_type phrase/tokens."""
    if not pt_terms:
        return True
    nt = hit.get("named_tags") or _build_named_tags(hit.get("tags") or [])
    wc = nt.get("webcat") or ""
    wc_str = " ".join(wc) if isinstance(wc, list) else str(wc)
    hay = " ".join(
        [
            wc_str,
            str(hit.get("part_type") or _extract_part_type(nt, hit)),
            str(hit.get("title") or ""),
            " ".join(str(t) for t in (hit.get("tags") or [])),
        ]
    ).lower()
    for term in pt_terms:
        words = [w for w in term.split() if len(w) > 2]
        if term in hay or (words and all(w in hay for w in words)):
            return True
    return False


def _model_subcate_matches(hit: dict, want: str) -> bool:
    if not want:
        return True
    sub = _subcate_from_hit(hit).split("|")[0].strip().lower()
    if sub == want or (want in sub and len(want) >= 3):
        return True
    title = str(hit.get("title") or "").lower()
    return bool(re.search(rf"\b{re.escape(want)}\b", title))


def _verify_model_candidates_active(
    model_map: dict[str, dict],
    want: str,
    brand: str | None,
    prefix_clean: str,
) -> list[dict]:
    """Batch-verify linked Model SKUs exist as active Model products in Shopify."""
    ordered_norms = [
        k for k in model_map.keys()
        if not prefix_clean or str(model_map[k]["sku"]).upper().startswith(prefix_clean)
    ][:10]
    if not ordered_norms:
        return []

    terms = [f'sku:"{_clean_query_term(model_map[k]["sku"])}"' for k in ordered_norms if _clean_query_term(model_map[k]["sku"])]
    if not terms:
        return []
    q_parts = [f'({" OR ".join(terms)})', 'product_type:"Model"', "status:active"]
    if brand:
        q_parts.append(f'vendor:"{_clean_query_term(brand)}"')
    hits = _query_products_shopify(" ".join(q_parts), first=30, gql=_LIGHT_PRODUCT_QUERY)

    verified_by_norm: dict[str, dict] = {}
    for h in hits:
        sku = str(h.get("sku") or "").strip()
        nh = _norm_sku(sku)
        if not sku or nh not in model_map:
            continue
        if want and not _model_subcate_matches(h, want):
            continue
        verified_by_norm[nh] = {
            "sku": sku,
            "title": str(h.get("title") or "").strip(),
            "subcate": _subcate_from_hit(h),
            "matched_parts": model_map[nh]["matched_parts"][:4],
        }

    return [verified_by_norm[k] for k in ordered_norms if k in verified_by_norm]


def get_sample_model_numbers(
    appliance: str | None = None,
    brand: str | None = None,
    prefix: str | None = None,
    *,
    part_types: list[str] | str | None = None,
    user_message: str | None = None,
    matcher_fn=None,
) -> list[str]:
    """Fetch up to 3 active Model SKUs verified to match the user's appliance/part/query."""
    want = (appliance or "").strip().lower()
    brand_clean = (brand or "").strip().lower()
    prefix_clean = (prefix or "").strip().upper()
    if isinstance(part_types, str):
        raw_pts = [part_types]
    elif isinstance(part_types, (list, tuple, set)):
        raw_pts = [str(p) for p in part_types]
    else:
        raw_pts = []
    pt_list = list(dict.fromkeys(p.strip() for p in raw_pts if p and str(p).strip()))
    pt_cache_key = tuple(sorted(p.lower() for p in pt_list))
    user_q = " ".join(str(user_message or "").split())

    # Without an appliance, part_type, or model prefix, do not guess arbitrary models.
    if not want and not pt_list and not prefix_clean:
        return []

    cache_key = (
        Config.get_active_shop_key(),
        want,
        brand_clean,
        prefix_clean,
        pt_cache_key,
        user_q.lower()[:120],
    )
    cached = _sample_models_cache.get(cache_key)
    if cached and time.time() - cached[0] < _SAMPLE_MODELS_TTL:
        return cached[1]

    try:
        candidates: list[dict] = []

        if pt_list:
            # Find Part products matching requested part_types and collect linked active Models.
            pt_terms: list[str] = []
            for pt in pt_list[:2]:
                pt_low = pt.lower()
                if pt_low not in pt_terms:
                    pt_terms.append(pt_low)
                for norm_pt in normalize_part_type(pt):
                    n_low = norm_pt.lower()
                    if n_low not in pt_terms:
                        pt_terms.append(n_low)

            model_map: dict[str, dict] = {}
            for pt in pt_list[:2]:
                q_term = _clean_query_term(pt)
                if not q_term:
                    continue
                part_query = [q_term, "status:active", '-product_type:"Model"']
                if brand:
                    part_query.append(f'vendor:"{_clean_query_term(brand)}"')
                hits = _query_variants_shopify(
                    " ".join(part_query), first=30, gql=_LIGHT_VARIANT_QUERY
                )
                for h in hits:
                    if (h.get("product_type") or "").strip().lower() == "model":
                        continue
                    if not _part_hit_matches_terms(h, pt_terms):
                        continue
                    linked = _parse_models_from_meta(h.get("meta") or {}, str(h.get("sku") or ""))
                    part_title = str(h.get("title") or "").strip()
                    for m_sku in linked[:6]:
                        nm = _norm_sku(m_sku)
                        if not nm:
                            continue
                        entry = model_map.setdefault(
                            nm, {"sku": str(m_sku).strip(), "matched_parts": []}
                        )
                        if part_title and part_title not in entry["matched_parts"]:
                            entry["matched_parts"].append(part_title)

            if model_map:
                candidates = _verify_model_candidates_active(
                    model_map, want, brand, prefix_clean
                )

            # Fallback when store links Model -> custom.parts instead of Part -> custom.models
            if not candidates and (want or prefix_clean):
                m_parts = ['product_type:"Model"', "status:active"]
                if brand:
                    m_parts.append(f'vendor:"{_clean_query_term(brand)}"')
                if prefix_clean:
                    m_parts.append(_clean_query_term(prefix_clean))
                elif want:
                    m_parts.append(_clean_query_term(want))
                m_hits = _query_products_shopify(
                    " ".join(m_parts), first=20, gql=_MODEL_PARTS_LIGHT_QUERY
                )
                if not m_hits and want:
                    base = ['product_type:"Model"', "status:active"]
                    if brand:
                        base.append(f'vendor:"{_clean_query_term(brand)}"')
                    m_hits = _query_products_shopify(
                        " ".join(base), first=30, gql=_MODEL_PARTS_LIGHT_QUERY
                    )
                filtered_models: list[tuple[dict, list[str]]] = []
                sample_sku_pool: list[str] = []
                for mh in m_hits:
                    sku = str(mh.get("sku") or "").strip()
                    if not sku:
                        continue
                    if prefix_clean and not sku.upper().startswith(prefix_clean):
                        continue
                    if want and not _model_subcate_matches(mh, want):
                        continue
                    p_skus = _parse_parts_from_meta(mh.get("meta") or {})[:4]
                    if p_skus:
                        filtered_models.append((mh, p_skus))
                        for ps in p_skus:
                            if ps not in sample_sku_pool and len(sample_sku_pool) < 15:
                                sample_sku_pool.append(ps)
                    if len(filtered_models) >= 5:
                        break
                if sample_sku_pool:
                    resolved = _lookup_skus_shopify(sample_sku_pool, real_only=True)
                    for mh, p_skus in filtered_models:
                        matched_titles = []
                        for ps in p_skus:
                            ph = resolved.get(_norm_sku(ps))
                            if ph and _part_hit_matches_terms(ph, pt_terms):
                                t = str(ph.get("title") or "").strip()
                                if t and t not in matched_titles:
                                    matched_titles.append(t)
                        if matched_titles:
                            candidates.append(
                                {
                                    "sku": str(mh.get("sku") or "").strip(),
                                    "title": str(mh.get("title") or "").strip(),
                                    "subcate": _subcate_from_hit(mh),
                                    "matched_parts": matched_titles[:4],
                                }
                            )
        else:
            parts = ['product_type:"Model"', "status:active"]
            if brand:
                parts.append(f'vendor:"{_clean_query_term(brand)}"')
            if prefix_clean:
                parts.append(_clean_query_term(prefix_clean))
            elif appliance:
                parts.append(_clean_query_term(appliance))

            hits = _query_products_shopify(
                " ".join(parts), first=40, gql=_LIGHT_PRODUCT_QUERY
            )
            if not hits and appliance and not prefix_clean:
                base_parts = ['product_type:"Model"', "status:active"]
                if brand:
                    base_parts.append(f'vendor:"{_clean_query_term(brand)}"')
                hits = _query_products_shopify(
                    " ".join(base_parts), first=50, gql=_LIGHT_PRODUCT_QUERY
                )

            for h in hits:
                sku = str(h.get("sku") or "").strip()
                if not sku:
                    continue
                if prefix_clean and not sku.upper().startswith(prefix_clean):
                    continue
                if want and not _model_subcate_matches(h, want):
                    continue
                candidates.append(
                    {
                        "sku": sku,
                        "title": str(h.get("title") or "").strip(),
                        "subcate": _subcate_from_hit(h),
                        "matched_parts": [],
                    }
                )
                if len(candidates) >= 8:
                    break

        if not candidates:
            _sample_models_cache[cache_key] = (time.time(), [])
            return []

        verify_fn = matcher_fn
        if verify_fn is None:
            from ai_services import verify_suggested_models_match_query
            verify_fn = verify_suggested_models_match_query

        approved = verify_fn(
            candidates[:8],
            user_message=user_q,
            appliance=want,
            part_types=pt_list,
            brand=brand_clean,
        )
        res = [str(s).strip() for s in (approved or []) if str(s).strip()][:3]
        _sample_models_cache[cache_key] = (time.time(), res)
        return res
    except Exception as exc:
        logger.warning(f"get_sample_model_numbers failed: {exc}")
        return []


_catalog_verified_lock = threading.Lock()
_catalog_verified_norms: dict[tuple[str, str], float] = {}
_CATALOG_VERIFIED_TTL = 1800.0


def _mark_catalog_verified(val: str) -> None:
    norm = _norm_sku(val)
    if not norm:
        return
    with _catalog_verified_lock:
        _catalog_verified_norms[_shop_cache_key(norm)] = time.time()


def is_code_verified_in_catalog(code: str) -> bool:
    """Return True if the code was matched in the active store's Shopify catalog."""
    norm = _norm_sku(code)
    if not norm:
        return False
    ck = _shop_cache_key(norm)
    with _catalog_verified_lock:
        ts = _catalog_verified_norms.get(ck)
        if ts and time.time() - ts < _CATALOG_VERIFIED_TTL:
            return True
    if ck in _model_page_cache:
        return True
    with _model_parts_cache_guard:
        if _model_parts_cache.get(ck):
            return True
    return False


def verify_with_shopify(detected: dict) -> dict:
    """Cross-check regex-detected part/model numbers against Shopify catalog."""
    verified: dict = {}
    candidates = [
        ("part_number", detected.get("part_number")),
        ("model_number", detected.get("model_number")),
    ]
    candidates = [(field, value) for field, value in candidates if value]
    if not candidates:
        return verified

    part_types = {"part", "nla", "part with model", "part with model nla"}
    both_meta: dict[str, dict] = {}

    def _seed_model_info(hit: dict, val_norm: str) -> None:
        if _norm_sku(hit.get("sku")) != val_norm:
            return
        vendor = str(hit.get("vendor") or "").strip()
        subcate = _subcate_from_hit(hit)
        appliance = subcate.split("|")[0].strip().lower() if subcate else ""
        _model_page_cache.setdefault(
            _shop_cache_key(val_norm),
            {
                "vendor": vendor,
                "appliance": appliance,
                "title": str(hit.get("title") or "").strip(),
                "handle": str(hit.get("handle") or "").strip(),
                "product_id": str(hit.get("sku") or hit.get("objectID") or val_norm).strip(),
                "model_number": str(hit.get("sku") or val_norm).strip(),
            },
        )

    def _lookup(field_value):
        field, value = field_value
        val_clean = str(value).strip()
        val_norm = _norm_sku(val_clean)
        q_esc = _clean_query_term(val_clean)
        logger.info(f"verify_with_shopify checking field={field}, value={value}")

        def _match_hits(hits_list: list[dict]) -> tuple[str, str] | None:
            exact_hits = [
                h for h in (hits_list or []) if _norm_sku(h.get("sku")) == val_norm
            ]
            if not exact_hits:
                return None

            model_hits = [
                h
                for h in exact_hits
                if (h.get("product_type") or "").strip().lower() == "model"
            ]
            part_hits = [
                h
                for h in exact_hits
                if (
                    (h.get("product_type") or "").strip().lower() in part_types
                    or (
                        (h.get("product_type") or "").strip()
                        and (h.get("product_type") or "").strip().lower() != "model"
                    )
                )
            ]

            if model_hits and part_hits:
                _seed_model_info(model_hits[0], val_norm)
                _mark_catalog_verified(val_clean)
                both_meta[val_norm] = {
                    "code": value,
                    "model_title": str(model_hits[0].get("title") or "").strip(),
                    "part_title": str(part_hits[0].get("title") or "").strip(),
                }
                return "both", value

            if model_hits:
                _seed_model_info(model_hits[0], val_norm)
                _mark_catalog_verified(val_clean)
                return "model_number", value

            if part_hits:
                _mark_catalog_verified(val_clean)
                return "part_number", value

            _mark_catalog_verified(val_clean)
            return "part_number", value

        # 1. Exact SKU match using lightweight GraphQL query
        sku_hits = _query_variants_shopify(
            f'sku:"{q_esc}"', first=10, gql=_LIGHT_VARIANT_QUERY
        )
        matched = _match_hits(sku_hits)
        if matched:
            return matched

        # 2. Parallel loose variant + Model product search (for separator variants)
        with ThreadPoolExecutor(max_workers=2) as sub_pool:
            f_loose = sub_pool.submit(
                Config.wrap_context(_query_variants_shopify),
                q_esc,
                15,
                gql=_LIGHT_VARIANT_QUERY,
            )
            f_model = sub_pool.submit(
                Config.wrap_context(_query_products_shopify),
                f'{q_esc} product_type:"Model" status:active',
                10,
                gql=_LIGHT_PRODUCT_QUERY,
            )
            all_hits = f_model.result() + f_loose.result()

        matched = _match_hits(all_hits)
        if matched:
            return matched

        # 3. Appears inside a hit's custom.models metafield -> model_number
        for hit in all_hits:
            models_list = _parse_models_from_meta(hit.get("meta") or {}, val_clean)
            if any(_norm_sku(m) == val_norm for m in models_list):
                _mark_catalog_verified(val_clean)
                return "model_number", value

        return field, value

    def _record_result(res_field: str, res_value: str) -> None:
        if not res_value:
            return
        if res_field == "both":
            verified.setdefault("part_number", res_value)
            info = both_meta.get(_norm_sku(res_value)) or {
                "code": res_value,
                "model_title": "",
                "part_title": "",
            }
            verified.setdefault("both_codes", []).append(info)
        else:
            verified[res_field] = res_value

    multi = detected.get("candidates") or []
    if len(multi) > 1:
        with ThreadPoolExecutor(max_workers=4) as ex:
            results = list(
                ex.map(
                    Config.wrap_context(lambda w: _lookup(("part_number", w))),
                    multi[:4],
                )
            )
        for res_field, res_value in results:
            if res_field == "both" and "part_number" not in verified:
                _record_result(res_field, res_value)
            elif (
                res_field in ("part_number", "model_number")
                and res_field not in verified
            ):
                verified[res_field] = res_value
        if verified:
            return verified

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {
            executor.submit(Config.wrap_context(_lookup), cv): cv for cv in candidates
        }
        for future in as_completed(futures):
            result_field, result_value = future.result()
            if result_value:
                _record_result(result_field, result_value)

    return verified


_model_part_skus_cache: dict[str, tuple[bool, set[str]]] = {}


def get_model_part_skus(model_number: str) -> tuple[bool, set[str]]:
    """(model_page_found, {normalized SKUs}) read from Model product's custom.parts."""
    target = _norm_sku(model_number)
    if not target:
        return False, set()
    ck = _shop_cache_key(target)
    cached = _model_part_skus_cache.get(ck)
    if cached is not None:
        return cached

    try:
        hits = search_by_model_number(model_number)
    except Exception as exc:
        logger.warning(f"get_model_part_skus failed for {model_number}: {exc}")
        return False, set()

    hit = next((h for h in hits if _norm_sku(h.get("sku")) == target), None)
    if not hit:
        logger.info(f"get_model_part_skus: no Model page for {model_number}")
        return False, set()

    skus = {_norm_sku(s) for s in _parse_parts_from_meta(hit.get("meta") or {})}
    skus.discard("")
    result = (True, skus)
    _model_part_skus_cache[ck] = result
    return result


def check_part_model_compatibility(part_number: str, model_number: str) -> dict:
    """Ground-truth compatibility check for a part# vs model# via Shopify catalog."""
    part_num_clean = str(part_number or "").strip()
    model_num_clean = str(model_number or "").strip()
    if not part_num_clean or not model_num_clean:
        return {"status": "unknown", "reason": "missing_input", "part_found": False}

    key = _norm_sku(part_num_clean)
    model_norm = _norm_sku(model_num_clean)

    model_found, model_skus = get_model_part_skus(model_num_clean)

    hits = search_by_part_number(part_num_clean)
    exact = [h for h in hits if _norm_sku(h.get("sku")) == key]
    first = exact[0] if exact else {}
    base = {
        "part_found": bool(exact),
        "part_title": first.get("title"),
        "part_vendor": str(first.get("vendor") or "").strip(),
        "part_hits": exact,
    }

    if key in model_skus:
        logger.info(
            f"compat: {part_num_clean} IS in model {model_num_clean}'s parts field "
            f"({len(model_skus)} SKUs)"
        )
        return {"status": "compatible", "source": "model_parts_field", **base}

    checked = 0
    for h in exact:
        models = _parse_models_from_meta(h.get("meta") or {}, part_num_clean)
        checked += len(models)
        if any(model_norm == _norm_sku(m) for m in models):
            logger.info(
                f"compat: {part_num_clean} IS listed for {model_num_clean} "
                f"in the part's models field (vendor={h.get('vendor')})"
            )
            return {"status": "compatible", "source": "part_models_field", **base}

    if model_skus or checked:
        logger.info(
            f"compat: {part_num_clean} NOT compatible with {model_num_clean} "
            f"(model parts field: {len(model_skus)} SKUs, part models field: "
            f"{checked} models, part_in_catalog={bool(exact)})"
        )
        return {"status": "not_compatible", **base}

    logger.info(
        f"compat: no data to decide {part_num_clean} vs {model_num_clean} "
        f"(model_page_found={model_found}, part_in_catalog={bool(exact)})"
    )
    return {"status": "unknown", "reason": "no_data", **base}


_STORE_SNAPSHOT_TTL = 1800.0
_store_snapshot_cache: dict[str, tuple[float, dict]] = {}
_store_snapshot_lock = threading.Lock()

_PLATE_GUIDE_MATCHERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Refrigerator", ("refrigerator", "fridge")),
    ("Dishwasher", ("dishwasher", "dish washer")),
    ("Washer", ("washer", "washing machine", "wash machine")),
    ("Dryer", ("dryer", "clothes dryer")),
    ("Oven", ("oven", "ovens", "oven & range", "oven and range", "range", "ovens & ranges")),
    ("Cooktops", ("cooktop", "cooktops", "stove")),
    ("Microwave", ("microwave", "microwave oven")),
    ("Freezer", ("freezer", "deep freezer")),
    ("Range Hood", ("range hood",)),
    ("Trash Compactor", ("trash compactor", "compactor")),
    ("Disposer", ("disposer", "garbage disposal", "disposal")),
    ("Ice Machine", ("ice machine", "ice maker")),
    ("Hot Water Dispenser", ("hot water dispenser",)),
    ("Water Filter", ("water filter",)),
    ("Water Heater", ("water heater",)),
    ("Water Pump", ("water pump",)),
    ("Central Air Conditioner", ("central air conditioner", "central ac")),
    ("Portable Air Conditioner", ("portable air conditioner", "portable ac")),
    ("Window Air Conditioner", ("window air conditioner", "window ac", "air conditioner")),
    ("Dehumidifier", ("dehumidifier",)),
    ("Humidifier", ("humidifier",)),
    ("Furnace", ("furnace",)),
    ("Compressor", ("compressor",)),
    ("Vacuum Cleaner", ("vacuum cleaner", "vacuum")),
    ("Lawn Mower", ("lawn mower", "mower")),
    ("Lawn Tractor", ("lawn tractor", "tractor")),
    ("Leaf Blower", ("leaf blower",)),
    ("Snow Blower", ("snow blower",)),
    ("Pressure Washer", ("pressure washer",)),
    ("Chainsaw", ("chainsaw",)),
    ("Hedge Trimmer", ("hedge trimmer",)),
    ("Trimmer", ("trimmer", "string trimmer")),
    ("Brush Cutter", ("brush cutter",)),
    ("Generator", ("generator",)),
    ("Engine", ("engine",)),
    ("Sprayer", ("sprayer",)),
    ("Aerator", ("aerator",)),
    ("Auger", ("auger",)),
)


_PLATE_GUIDE_TITLE_PHRASES: dict[str, tuple[str, ...]] = {
    "Washer": ("washing machine", "wash machine", "top load washer", "front load washer", "laundry washer"),
    "Dryer": ("clothes dryer", "laundry dryer", "electric dryer", "gas dryer"),
    "Oven": ("oven", "ovens", "oven & range", "oven and range", "gas range", "electric range", "wall oven"),
    "Window Air Conditioner": ("window air conditioner", "window ac"),
}


def _match_plate_categories(
    category_tags: list[str], title_texts: list[str]
) -> list[str]:
    """Return ONLY the MODEL_DATA plate-guide categories present in this store's catalog."""
    tag_blob = " | ".join(
        str(t or "").strip().lower() for t in category_tags if str(t or "").strip()
    )
    title_blob = " | ".join(
        str(t or "").strip().lower() for t in title_texts if str(t or "").strip()
    )
    if not tag_blob and not title_blob:
        return []
    matched: list[str] = []
    for cat_name, tag_aliases in _PLATE_GUIDE_MATCHERS:
        in_tags = bool(tag_blob) and any(
            re.search(rf"\b{re.escape(a)}\b", tag_blob) for a in tag_aliases
        )
        title_aliases = _PLATE_GUIDE_TITLE_PHRASES.get(cat_name, tag_aliases)
        in_titles = bool(title_blob) and any(
            re.search(rf"\b{re.escape(a)}\b", title_blob) for a in title_aliases
        )
        if in_tags or in_titles:
            matched.append(cat_name)
    return matched


def get_store_catalog_snapshot() -> dict:
    """Return a cached summary of real models, parts, categories, and compatible pairs
    actually sold by the active Shopify store."""
    if not Config.has_active_shop():
        return {}
    shop_key = Config.get_active_shop_key()
    now = time.time()
    with _store_snapshot_lock:
        cached = _store_snapshot_cache.get(shop_key)
        if cached and now - cached[0] < _STORE_SNAPSHOT_TTL:
            return cached[1]

    def _fetch_models():
        return _query_products_shopify(
            'product_type:"Model" status:active',
            first=40,
            gql=_MODEL_PAGE_QUERY,
        )

    def _fetch_parts():
        return _query_variants_shopify(
            _NO_COPY_SHOPIFY_FILTER,
            first=40,
            gql=_LIGHT_VARIANT_QUERY,
        )

    def _fetch_store_tags() -> list[str]:
        try:
            data = _admin_graphql(
                "query { productTags(first: 250) { edges { node } } }",
                {},
            )
            if data.get("errors"):
                return []
            edges = ((data.get("data") or {}).get("productTags") or {}).get("edges") or []
            return [str(e.get("node") or "") for e in edges if (e or {}).get("node")]
        except Exception:
            return []

    def _fetch_collections() -> list[str]:
        try:
            data = _admin_graphql(
                "query { collections(first: 50) { edges { node { title handle } } } }",
                {},
            )
            if data.get("errors"):
                return []
            edges = ((data.get("data") or {}).get("collections") or {}).get("edges") or []
            skip_handles = {"all", "frontpage", "home-page", "homepage"}
            out: list[str] = []
            seen_low: set[str] = set()
            for e in edges:
                node = (e or {}).get("node") or {}
                title = str(node.get("title") or "").strip()
                handle = str(node.get("handle") or "").strip().lower()
                low = title.lower()
                if (
                    not title
                    or handle in skip_handles
                    or low in ("home page", "all products", "all")
                    or low in seen_low
                ):
                    continue
                seen_low.add(low)
                out.append(title)
            return out
        except Exception:
            return []

    raw_models: list[dict] = []
    raw_parts: list[dict] = []
    store_tags: list[str] = []
    store_collections: list[str] = []
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            fm = pool.submit(Config.wrap_context(_fetch_models))
            fp = pool.submit(Config.wrap_context(_fetch_parts))
            ft = pool.submit(Config.wrap_context(_fetch_store_tags))
            fc = pool.submit(Config.wrap_context(_fetch_collections))
            raw_models = fm.result() or []
            raw_parts = fp.result() or []
            store_tags = ft.result() or []
            store_collections = fc.result() or []
    except Exception as exc:
        logger.warning(f"get_store_catalog_snapshot failed for {shop_key}: {exc}")

    models: list[dict] = []
    model_by_norm: dict[str, dict] = {}
    appliances_seen: dict[str, str] = {}
    vendor_counts: dict[str, int] = {}
    plate_tag_corpus: list[str] = []
    plate_title_corpus: list[str] = []

    for tag in store_tags:
        tl = tag.strip().lower()
        if tl.startswith(("subcate:", "webcat:")) and ":" in tag:
            val = tag.split(":", 1)[1].strip()
            if val:
                plate_tag_corpus.append(val)

    for h in raw_models:
        sku = str(h.get("sku") or "").strip()
        if not sku:
            continue
        title = str(h.get("title") or "").strip()
        vendor = str(h.get("vendor") or "").strip()
        app = _subcate_from_hit(h).split("|")[0].strip()
        if app and app.lower() not in ("part", "other"):
            appliances_seen.setdefault(app.lower(), app)
            plate_tag_corpus.append(app)
        if title:
            plate_title_corpus.append(title)
        if vendor:
            vendor_counts[vendor] = vendor_counts.get(vendor, 0) + 1
        compat_skus = _parse_parts_from_meta(h.get("meta") or {})
        entry = {
            "sku": sku,
            "title": title[:90],
            "vendor": vendor,
            "appliance": app,
            "compat_skus": compat_skus[:12],
        }
        models.append(entry)
        model_by_norm[_norm_sku(sku)] = entry

    parts: list[dict] = []
    part_by_norm: dict[str, dict] = {}
    part_types_seen: dict[str, str] = {}

    for p in raw_parts:
        sku = str(p.get("sku") or "").strip()
        ptype = str(p.get("product_type") or "").strip().lower()
        if not sku or ptype == "model":
            continue
        title = str(p.get("title") or "").strip()
        vendor = str(p.get("vendor") or "").strip()
        wc = clean_real_part_type(p.get("part_type"))
        if wc:
            part_types_seen.setdefault(wc.lower(), wc)
            plate_tag_corpus.append(wc)
        if title:
            plate_title_corpus.append(title)
        if vendor:
            vendor_counts[vendor] = vendor_counts.get(vendor, 0) + 1
        compat_models = _parse_models_from_meta(p.get("meta") or {}, sku)
        entry = {
            "sku": sku,
            "title": title[:90],
            "vendor": vendor,
            "part_type": wc,
            "compat_models": compat_models[:8],
        }
        parts.append(entry)
        part_by_norm[_norm_sku(sku)] = entry

    compat_pairs: list[dict] = []
    seen_pairs: set[tuple[str, str]] = set()
    for p in parts:
        p_norm = _norm_sku(p["sku"])
        for m_sku in p.get("compat_models") or []:
            m_norm = _norm_sku(m_sku)
            if not m_norm or m_norm == p_norm or (p_norm, m_norm) in seen_pairs:
                continue
            seen_pairs.add((p_norm, m_norm))
            m_info = model_by_norm.get(m_norm) or {}
            compat_pairs.append(
                {
                    "part_sku": p["sku"],
                    "part_title": p["title"],
                    "part_type": p["part_type"],
                    "model_sku": m_info.get("sku") or m_sku,
                    "model_title": m_info.get("title") or "",
                    "appliance": m_info.get("appliance") or "",
                }
            )
            break

    for m in models:
        m_norm = _norm_sku(m["sku"])
        for c_sku in m.get("compat_skus") or []:
            c_norm = _norm_sku(c_sku)
            if not c_norm or c_norm == m_norm or (c_norm, m_norm) in seen_pairs:
                continue
            seen_pairs.add((c_norm, m_norm))
            p_info = part_by_norm.get(c_norm) or {}
            compat_pairs.append(
                {
                    "part_sku": p_info.get("sku") or c_sku,
                    "part_title": p_info.get("title") or "",
                    "part_type": p_info.get("part_type") or "",
                    "model_sku": m["sku"],
                    "model_title": m["title"],
                    "appliance": m["appliance"],
                }
            )
            break

    fixed_brand = Config.get_store_brand()
    dominant_vendor = (
        max(vendor_counts.items(), key=lambda kv: kv[1])[0]
        if vendor_counts
        else ""
    )
    plate_categories = _match_plate_categories(plate_tag_corpus, plate_title_corpus)
    snapshot = {
        "shop_key": shop_key,
        "store_name": get_shop_display_name(),
        "single_brand": fixed_brand,
        "brand_label": fixed_brand.title() if fixed_brand else dominant_vendor,
        "collections": store_collections[:25],
        "appliances": list(appliances_seen.values())[:10],
        "part_types": list(part_types_seen.values())[:12],
        "plate_categories": plate_categories,
        "models": models,
        "parts": parts,
        "compat_pairs": compat_pairs[:12],
    }
    if models or parts or store_collections:
        with _store_snapshot_lock:
            _store_snapshot_cache[shop_key] = (now, snapshot)
    return snapshot

_store_appliance_cache: dict[tuple[str, str], tuple[float, str | bool]] = {}
_store_appliance_lock = threading.Lock()


def get_cached_store_appliance(category_key: str) -> str | bool | None:
    """Return cached role/boolean if store support for `category_key` was recently verified."""
    raw = str(category_key or "").strip().lower()
    if not raw or not Config.has_active_shop():
        return None
    shop_key = Config.get_active_shop_key()
    with _store_appliance_lock:
        cached = _store_appliance_cache.get((shop_key, raw))
        if cached and time.time() - cached[0] < _STORE_SNAPSHOT_TTL:
            return cached[1]
    return None


def set_cached_store_appliance(category_key: str, role: str | bool) -> None:
    raw = str(category_key or "").strip().lower()
    if not raw or not Config.has_active_shop():
        return
    shop_key = Config.get_active_shop_key()
    with _store_appliance_lock:
        _store_appliance_cache[(shop_key, raw)] = (time.time(), role)


def search_store_category_evidence(
    search_terms: list[str], *, limit: int = 12
) -> list[dict] | None:
    """Search the active store's Shopify products directly by title/keyword.

    Does not depend on `subcate:` or `webcat:` tags so incomplete/noisy tag data
    never hides products whose titles match the searched appliance/category.
    Returns None on transient Shopify/network failure.
    """
    if not Config.has_active_shop():
        return []
    clean_terms: list[str] = []
    seen_terms: set[str] = set()
    for t in search_terms or []:
        tok = _clean_query_term(str(t or "").strip())
        if tok and len(tok) >= 2 and tok.lower() not in seen_terms:
            seen_terms.add(tok.lower())
            clean_terms.append(tok)
        if len(clean_terms) >= 5:
            break
    if not clean_terms:
        return []

    clauses: list[str] = []
    for tok in clean_terms:
        clauses.append(f'title:"{tok}"')
        clauses.append(f'"{tok}"')
    q_str = f"({' OR '.join(clauses)}) status:active"
    try:
        hits = _query_products_shopify(q_str, first=limit, gql=_LIGHT_PRODUCT_QUERY)
    except Exception as exc:
        logger.debug(f"search_store_category_evidence failed for {clean_terms}: {exc}")
        return None

    out: list[dict] = []
    seen_titles: set[str] = set()
    for h in hits or []:
        title = str(h.get("title") or "").strip()
        if not title or title.lower() in seen_titles:
            continue
        seen_titles.add(title.lower())
        out.append(
            {
                "title": title,
                "product_type": str(h.get("part_type") or "").strip(),
                "handle": str(h.get("handle") or "").strip(),
            }
        )
        if len(out) >= limit:
            break
    return out


def store_sells_appliance(
    appliance: str, *, hint_options: list[str] | None = None
) -> bool:
    """Return True if the active Shopify store sells parts/models matching `appliance`."""
    raw = str(appliance or "").split("|")[0].strip().lower()
    if not raw or not Config.has_active_shop():
        return True

    cached = get_cached_store_appliance(raw)
    if cached is not None:
        return cached

    snap = get_store_catalog_snapshot()
    collections_blob = " | ".join(
        str(x or "").strip().lower()
        for x in ((snap.get("collections") or []) + (snap.get("appliances") or []))
        if x
    )
    if collections_blob and re.search(rf"\b{re.escape(raw)}\b", collections_blob):
        set_cached_store_appliance(raw, True)
        return True

    hits = search_store_category_evidence([raw], limit=10)
    if hits is None:
        return True  # fail open on transient network errors
    found = any(re.search(rf"\b{re.escape(raw)}\b", (h.get("title") or "").lower()) for h in hits)
    set_cached_store_appliance(raw, found)
    return found


def inspect_shopify_catalog(
    sku: str = "",
    query: str = "thermostat",
    product_type: str = "",
    limit: int = 10,
) -> list[dict]:
    """Diagnostic helper for /debug/shopify-inspect (backed by Shopify Admin GraphQL)."""
    if sku:
        q_esc = _clean_query_term(sku)
        return _query_variants_shopify(f'sku:"{q_esc}"', first=5)
    parts = ["status:active"]
    if query:
        parts.append(_clean_query_term(query))
    if product_type:
        parts.append(f'product_type:"{_clean_query_term(product_type)}"')
    return _query_products_shopify(" ".join(parts), first=min(limit, 50))
