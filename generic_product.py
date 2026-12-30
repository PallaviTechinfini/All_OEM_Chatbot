"""
generic_product.py

Handler for the `generic_product` intent: universal items (flashlight, multimeter,
...) that are not tied to any appliance, brand or model number.

Rules this module follows
- Data comes ONLY from our own Shopify store: Shopify Admin product search
  (default) with the Algolia catalog index as an error-only fallback. No web /
  outside products.
- Nothing is hardcoded about WHAT a generic item is. The AI decides everything
  from the prompts in generic_product_prompts.py. The only fixed filter is
  structural: product records that are model pages or "no longer available".
- It is a side branch. It never writes appliance / brand / model_number /
  part_type into memory, never changes memory["intent"] and never triggers the
  reset / context-switch rules. Its only state is memory["generic_pending"].

Flow: READ (understand + search phrases) -> Algolia catalog search (our store)
-> PICK (true matches; asks ONE question only if the request is broad, with
options taken from what the search really found) -> Encompass availability
-> REPLY
"""

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import requests

from config import Config
from ai_services import openai_client, log_ai_usage, current_session_id
from encompass_service import enrich_with_availability
from generic_product_prompts import (
    GENERIC_READ_PROMPT,
    GENERIC_PICK_PROMPT,
    GENERIC_REPLY_PROMPT,
    render,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Tunables (no behaviour hidden in code: change here)
# ---------------------------------------------------------------------------
AI_MODEL = "gpt-4o-mini"
CANDIDATES_PER_QUERY = 20
MAX_CANDIDATES = 40
MAX_PICKED = 8
FALLBACK_PICK_COUNT = 4  # used only if the PICK AI call itself fails
# Structural exclusions only: model pages and discontinued records are never
# something to suggest as a generic item.
EXCLUDED_PRODUCT_TYPES = ("Model", "NLA")

# Shopify Admin GraphQL product search (live store data)
SEARCH_SOURCE = "shopify"
SHOPIFY_TIMEOUT = 8
# Optional extra Shopify search filter, e.g. "published_status:published"
SHOPIFY_EXTRA_FILTER = ""

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _chat_json(
    prompt: str,
    max_tokens: int = 500,
    call_type: str = "generic_product",
    session_id=None,
) -> dict | None:
    """One JSON-mode OpenAI call. Returns a dict, or None on any failure."""
    try:
        res = openai_client.chat.completions.create(
            model=AI_MODEL,
            temperature=0.1,
            max_tokens=max_tokens,
            timeout=25,
            response_format={"type": "json_object"},
            messages=[{"role": "user", "content": prompt}],
        )
        log_ai_usage(
            res,
            model=AI_MODEL,
            call_type=call_type,
            prompt=prompt,
            response=res.choices[0].message.content or "",
            session_id=session_id,
        )
        data = json.loads(res.choices[0].message.content)
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning(f"generic_product AI call failed: {exc}")
        return None


def _clean_options(options, limit: int = 5) -> list[str]:
    out: list[str] = []
    for o in options or []:
        s = str(o).strip()
        if s and s.lower() != "other" and s not in out:
            out.append(s)
    return out[:limit]


# ---------------------------------------------------------------------------
# Step 1: READ the request (understand it and build search phrases; no asking)
# ---------------------------------------------------------------------------
def generic_read_request(
    user_message: str,
    *,
    answer: str = "",
    last_question: str = "",
) -> dict:
    recent = f'The assistant asked: "{last_question}"' if last_question else ""
    prompt = render(
        GENERIC_READ_PROMPT,
        USER_MESSAGE=user_message,
        RECENT=recent or "none",
        ANSWER=answer or "none",
    )
    data = _chat_json(prompt, max_tokens=300) or {}

    base = f"{user_message} {answer}".strip() if answer else user_message
    item = str(data.get("item") or "").strip() or base
    queries = [
        str(q).strip() for q in (data.get("search_queries") or []) if str(q).strip()
    ][:3]
    if not queries:
        queries = [item]
    return {
        "item": item,
        "search_queries": queries,
        "assumption": str(data.get("assumption") or "").strip(),
    }


# ---------------------------------------------------------------------------
# Step 2: search OUR store (Algolia catalog index)
# ---------------------------------------------------------------------------
# Step 2: search OUR store
#   Shopify Admin GraphQL (default) or the Algolia catalog index.
#   Both return hits in the SAME shape, so PICK / REPLY / cards are unchanged.
# ---------------------------------------------------------------------------
_SHOPIFY_PRODUCT_SEARCH = """
query ($q: String!, $n: Int!) {
  products(first: $n, query: $q, sortKey: RELEVANCE) {
    edges {
      node {
        id
        title
        handle
        vendor
        productType
        tracksInventory
        totalInventory
        featuredMedia { ... on MediaImage { image { url } } }
        variants(first: 1) {
          edges { node { id sku barcode price } }
        }
      }
    }
  }
}
"""


def _gid_num(gid: str) -> str:
    """'gid://shopify/Product/123' -> '123'"""
    return str(gid or "").rsplit("/", 1)[-1]


def _shopify_query_string(phrase: str) -> str:
    """Shopify search syntax: plain words + structural filters (no hardcoded
    item knowledge)."""
    words = re.sub(r'["\\]', " ", phrase).strip()
    parts = [words, "status:active"]
    parts += [f'-product_type:"{t}"' for t in EXCLUDED_PRODUCT_TYPES]
    if SHOPIFY_EXTRA_FILTER:
        parts.append(SHOPIFY_EXTRA_FILTER)
    return " ".join(p for p in parts if p)


def _shopify_search_one(phrase: str) -> list[dict]:
    """Raises on any API / transport / GraphQL error (caller decides fallback)."""
    cfg = Config.get_shopify_config()
    url = f"https://{cfg['store']}/admin/api/{cfg['api_version']}/graphql.json"
    res = requests.post(
        url,
        json={
            "query": _SHOPIFY_PRODUCT_SEARCH,
            "variables": {
                "q": _shopify_query_string(phrase),
                "n": CANDIDATES_PER_QUERY,
            },
        },
        headers={
            "X-Shopify-Access-Token": cfg["access_token"],
            "Content-Type": "application/json",
        },
        timeout=SHOPIFY_TIMEOUT,
    )
    if res.status_code != 200:
        raise RuntimeError(f"Shopify HTTP {res.status_code}: {res.text[:200]}")
    body = res.json()
    if body.get("errors"):
        raise RuntimeError(f"Shopify GraphQL errors: {str(body['errors'])[:300]}")

    hits: list[dict] = []
    for edge in ((body.get("data") or {}).get("products") or {}).get("edges", []):
        n = edge.get("node") or {}
        v_edges = (n.get("variants") or {}).get("edges") or []
        v = (v_edges[0].get("node") if v_edges else {}) or {}
        tracks = bool(n.get("tracksInventory"))
        total = n.get("totalInventory")
        hits.append(
            {
                "objectID": _gid_num(n.get("id")),
                "title": n.get("title"),
                "handle": n.get("handle"),
                "sku": v.get("sku") or "",
                "variant_id": _gid_num(v.get("id")),
                "price": v.get("price"),
                "image": (
                    ((n.get("featuredMedia") or {}).get("image") or {}).get("url")
                    or (n.get("featuredImage") or {}).get("url")
                ),
                "vendor": n.get("vendor") or "",
                "product_type": n.get("productType") or "",
                "barcode": v.get("barcode"),
                # not tracked -> sellable; tracked -> needs stock
                "inventory_available": (not tracks) or (total or 0) > 0,
            }
        )
    return hits


def _search_one(q: str) -> list[dict]:
    try:
        hits = _shopify_search_one(q)
        logger.info(f"generic search [shopify] '{q}' -> {len(hits)} hit(s)")
        return hits
    except Exception as exc:
        logger.error(f"generic Shopify search failed for '{q}': {exc}")
        return []


def search_store_catalog(queries: list[str]) -> list[dict]:
    """Search our store for each phrase (in parallel), merged round-robin
    (best hit of every phrase first) and de-duplicated."""
    queries = [q for q in queries if q]
    if not queries:
        return []

    with ThreadPoolExecutor(max_workers=len(queries)) as pool:
        per_query = list(pool.map(Config.wrap_context(_search_one), queries))

    merged: list[dict] = []
    seen: set[str] = set()
    for rank in range(max((len(r) for r in per_query), default=0)):
        for hits in per_query:
            if rank >= len(hits):
                continue
            hit = hits[rank]
            pid = str(hit.get("objectID") or hit.get("handle") or "")
            if not pid or pid in seen:
                continue
            seen.add(pid)
            hit["is_nla"] = False
            merged.append(hit)
            if len(merged) >= MAX_CANDIDATES:
                break
        if len(merged) >= MAX_CANDIDATES:
            break
    logger.info(
        f"generic catalog search [{SEARCH_SOURCE}] {queries} -> {len(merged)} candidates"
    )
    return merged


# ---------------------------------------------------------------------------
# Step 3: PICK the true matches (AI). If the request is broad and the store
# really has several different kinds, return ONE question whose options are
# grounded in the search results (every option must map to real candidates).
# ---------------------------------------------------------------------------
def generic_pick_products(
    user_message: str,
    item: str,
    assumption: str,
    candidates: list[dict],
    *,
    already_asked: bool,
) -> dict:
    """Returns {"action": "show"|"ask", "picked": [...], "question": str,
    "options": [str]}."""
    show_none = {"action": "show", "picked": [], "question": "", "options": []}
    if not candidates:
        return show_none

    summary = [
        {
            "id": str(h.get("objectID") or h.get("handle")),
            "title": h.get("title"),
            "vendor": h.get("vendor"),
            "product_type": h.get("product_type"),
            "price": h.get("price"),
        }
        for h in candidates
    ]
    prompt = render(
        GENERIC_PICK_PROMPT,
        USER_MESSAGE=user_message,
        ITEM=item,
        ASSUMPTION=assumption or "none",
        ALREADY_ASKED="true" if already_asked else "false",
        CANDIDATES=json.dumps(summary, ensure_ascii=False),
    )
    data = _chat_json(prompt, max_tokens=900)

    if data is None:
        logger.warning("generic PICK failed: falling back to top search hits")
        return {
            "action": "show",
            "picked": [dict(h) for h in candidates[:FALLBACK_PICK_COUNT]],
            "question": "",
            "options": [],
        }

    by_id = {str(h.get("objectID") or h.get("handle")): h for h in candidates}

    # ---- grounded question: only options that map to real candidates ----
    action = str(data.get("action") or "show").strip().lower()
    question = str(data.get("question") or "").strip()
    if action == "ask" and not already_asked and question:
        labels: list[str] = []
        for opt in data.get("options") or []:
            if not isinstance(opt, dict):
                continue
            label = str(opt.get("label") or "").strip()
            ids = [str(x) for x in (opt.get("ids") or []) if str(x) in by_id]
            if label and ids and label.lower() != "other" and label not in labels:
                labels.append(label)
        if len(labels) >= 2:
            return {
                "action": "ask",
                "picked": [],
                "question": question,
                "options": labels[:5],
            }
        # fewer than 2 real options: nothing to choose between, just show

    logger.info("generic PICK raw: %s", json.dumps(data, ensure_ascii=False)[:800])

    selected = list(data.get("selected_ids") or [])
    if not selected and action == "ask":
        # The AI wanted to ask but its options were unusable (fewer than 2 real
        # kinds): show the products it grouped instead of an empty result.
        for opt in data.get("options") or []:
            if isinstance(opt, dict):
                selected.extend(opt.get("ids") or [])

    reasons = data.get("reasons") if isinstance(data.get("reasons"), dict) else {}
    picked: list[dict] = []
    seen: set[str] = set()
    for pid in selected:
        pid = str(pid)
        if pid in by_id and pid not in seen:
            seen.add(pid)
            p = dict(by_id[pid])
            p["why_fits"] = str(reasons.get(pid) or "").strip()
            picked.append(p)
        if len(picked) >= MAX_PICKED:
            break
    return {"action": "show", "picked": picked, "question": "", "options": []}


def _to_final_card(p: dict, item: str) -> dict:
    """Same card shape build_final_recommendations() produces for catalog
    products, built directly (availability is added by enrich_with_availability)."""
    sku = str(p.get("sku") or "").strip()
    handle = p.get("handle") or ""
    img = p.get("image")
    if not img and isinstance(p.get("images"), list) and p["images"]:
        first = p["images"][0]
        img = first.get("src") or first.get("url") if isinstance(first, dict) else first
    return {
        "objectID": p.get("objectID") or sku,
        "variant_id": p.get("variant_id"),
        "sku": sku,
        "part_number": sku,
        "title": p.get("title") or sku,
        "name": p.get("title") or sku,
        "image": img
        or "https://cdn.shopify.com/s/files/1/0700/0293/3937/files/New_Project.png",
        "handle": handle,
        "redirect_url": (
            f"{Config.get_shopify_config()['public_url']}/products/{handle}"
            if handle
            else ""
        ),
        "price": p.get("price"),
        "inventory_available": p.get("inventory_available", True),
        "is_nla": False,
        "barcode": p.get("barcode"),
        "availability": p.get("availability") or {},
        "vendor": p.get("vendor", ""),
        "matched_part_type": "",
        "why_fits": p.get("why_fits") or f"Matches your search for {item}.",
        "cause_description": "",
        "how_to_fix": [],
        "source": "reconciled_catalog",
        "verified_compatible": True,
    }


# ---------------------------------------------------------------------------
# Step 4: write the reply from picked store products only
# ---------------------------------------------------------------------------
def generic_write_reply(
    user_message: str, item: str, assumption: str, picked: list[dict]
) -> tuple[str, list[dict]]:
    products_json = json.dumps(
        [
            {
                "title": p.get("title"),
                "vendor": p.get("vendor"),
                "price": p.get("price"),
                "sku": p.get("sku"),
            }
            for p in picked
        ],
        ensure_ascii=False,
    )
    prompt = render(
        GENERIC_REPLY_PROMPT,
        USER_MESSAGE=user_message,
        ITEM=item,
        ASSUMPTION=assumption or "none",
        PICKED_PRODUCTS=products_json,
    )
    data = _chat_json(prompt, max_tokens=500) or {}

    response = str(data.get("response") or "").strip()
    suggestions: list[dict] = []
    for s in data.get("suggestions") or []:
        if not isinstance(s, dict):
            continue
        q = str(s.get("question") or "").strip()
        opts = _clean_options(s.get("options"), limit=4)
        if q and opts:
            suggestions.append({"question": q, "options": opts + ["Other"]})
        break  # one follow-up question only

    if not picked:  # nothing in our store: never offer options we cannot fulfil
        suggestions = []

    if not response:  # AI failed: plain, safe wording (no invented content)
        response = (
            f"Here is what we have for **{item}** in our store."
            if picked
            else f"We don't seem to have **{item}** in our store right now. "
            "If you need a part for a specific appliance, tell me the appliance "
            "or model number."
        )
    return response, suggestions


# ---------------------------------------------------------------------------
# Entry point used by app.py
# ---------------------------------------------------------------------------
def handle_generic_product(
    memory: dict, user_message: str, *, selected_model: str = "gpt-4o"
) -> dict:
    """Returns {"response", "suggestions", "products", "final_products"}.
    Mutates ONLY memory["generic_pending"]."""
    pending = memory.get("generic_pending") or {}
    already_asked = bool(pending)
    original = (
        (pending.get("original") or user_message) if already_asked else user_message
    )
    answer = user_message if already_asked else ""
    full_request = f"{original} {answer}".strip() if answer else original

    # 1. understand the request, 2. search OUR store FIRST
    read = generic_read_request(
        original, answer=answer, last_question=pending.get("question") or ""
    )
    item = read["item"]
    candidates = search_store_catalog(read["search_queries"])

    # 3. keep true matches; ask ONE grounded question only if the store really
    #    has several kinds and the request is broad
    logger.info(
        "generic candidates (%d): %s",
        len(candidates),
        [c.get("title") for c in candidates[:15]],
    )
    decision = generic_pick_products(
        full_request, item, read["assumption"], candidates, already_asked=already_asked
    )

    if decision["action"] == "ask":
        memory["generic_pending"] = {
            "question": decision["question"],
            "options": decision["options"],
            "original": original,
        }
        return {
            "response": decision["question"],
            "suggestions": [
                {
                    "question": decision["question"],
                    "options": decision["options"] + ["Other"],
                }
            ],
            "products": [],
            "final_products": [],
        }

    memory.pop("generic_pending", None)
    picked = decision["picked"]
    logger.info(
        "generic PICK kept (%d): %s", len(picked), [p.get("title") for p in picked]
    )

    # 4. stock status: same Encompass check the existing flow uses
    try:
        picked = enrich_with_availability(picked, limit=MAX_PICKED)
    except Exception as exc:
        logger.warning(f"generic_product availability check failed: {exc}")

    response, suggestions = generic_write_reply(
        full_request, item, read["assumption"], picked
    )
    for p in picked:  # the catalog tab shows this text too; never leave it empty
        if not p.get("why_fits"):
            p["why_fits"] = f"Matches your search for {item}."
    final_products = [_to_final_card(p, item) for p in picked]

    return {
        "response": response,
        "suggestions": suggestions,
        "products": picked,
        "final_products": final_products,
    }


def suggest_parts_without_model(
    appliance: str,
    brand: str,
    part_names: list[str],
    symptom: str = "",
    per_part: int = 3,
) -> list[dict]:
    """No model number: look up each likely part in OUR store (same search + PICK
    as generic_product) and return final-card dicts flagged as unverified."""
    appliance = (appliance or "").strip()
    brand = (brand or "").strip()
    parts = [p.strip() for p in (part_names or []) if p and p.strip()][:4]
    if not parts:
        return []
    sid = current_session_id()

    def _one(part: str) -> list[dict]:
        queries = list(
            dict.fromkeys(
                q
                for q in (
                    f"{brand} {appliance} {part}".strip(),
                    f"{appliance} {part}".strip(),
                    part,
                )
                if q
            )
        )
        cands = search_store_catalog(queries)
        if not cands:
            return []
        by_id: dict[str, dict] = {}
        summary = []
        for i, h in enumerate(cands):
            cid = str(h.get("objectID") or h.get("handle") or i)
            by_id[cid] = h
            summary.append(
                {
                    "id": cid,
                    "title": h.get("title"),
                    "vendor": h.get("vendor"),
                    "product_type": h.get("product_type"),
                    "price": h.get("price"),
                }
            )
        data = _chat_json(
            render(
                NO_MODEL_PICK_PROMPT,
                APPLIANCE=appliance or "appliance",
                BRAND=brand or "none",
                PART=part,
                SYMPTOM=symptom or "not stated",
                CANDIDATES=json.dumps(summary, ensure_ascii=False),
                LIMIT=per_part,
            ),
            max_tokens=400,
            call_type="no_model_pick",
            session_id=sid,
        )
        picked = []
        for pid in (data or {}).get("selected_ids") or []:
            h = by_id.get(str(pid))
            if h and h not in picked:
                picked.append(dict(h))
            if len(picked) >= per_part:
                break
        if not picked and cands:
            # Safety fallback when the store returned brand+part title hits for universal/mechanical components
            part_tokens = [w for w in re.findall(r"[a-z0-9]+", part.lower()) if len(w) >= 2]
            brand_l = brand.lower()
            for h in cands:
                title_l = str(h.get("title") or "").lower()
                vendor_l = str(h.get("vendor") or "").lower()
                if part_tokens and not all(re.search(rf"\b{re.escape(w)}s?\b", title_l) for w in part_tokens):
                    continue
                if brand_l and brand_l not in vendor_l and brand_l not in title_l:
                    continue
                picked.append(dict(h))
                if len(picked) >= per_part:
                    break
        try:
            picked = enrich_with_availability(picked, limit=per_part)
        except Exception as exc:
            logger.warning(f"no-model parts availability check failed: {exc}")
        cards = []
        for p in picked:
            card = _to_final_card(p, part)
            dev_label = appliance or (f"{brand.title()} device" if brand else "device")
            card.update(
                {
                    "matched_part_type": part,
                    "why_fits": f"Matching {part.lower()} in our catalog for your {dev_label}.",
                    "fit_note": "Check your model number before ordering.",
                    "verified_compatible": False,
                    "no_model_suggestion": True,
                }
            )
            cards.append(card)
        return cards

    with ThreadPoolExecutor(max_workers=len(parts)) as pool:
        results = list(pool.map(Config.wrap_context(_one), parts))

    out: list[dict] = []
    seen: set[str] = set()
    for cards in results:
        for c in cards:
            k = str(c.get("objectID") or c.get("sku") or "")
            if k and k not in seen:
                seen.add(k)
                out.append(c)
    return out


NO_MODEL_PICK_PROMPT = """You are selecting matching catalog products for a customer who does NOT know their model number.

Appliance / Device (may be "appliance"): <<APPLIANCE>>
Brand the customer already gave (may be "none"): <<BRAND>>
Part wanted: <<PART>>
Customer's problem: <<SYMPTOM>>

Candidate products (JSON; each has "id", "title", "vendor", "product_type", "price"):
<<CANDIDATES>>

Select the candidates that match the requested part:
- The product must BE that part (e.g. if Part wanted is "washer", keep actual washers like "Sony WASHER 3MM DIAMETER", "Sony WASHER NYLON"). Reject accessories, manuals, or unrelated items that merely mention the word.
- If a product's title explicitly names a DIFFERENT, incompatible appliance (e.g. "Dishwasher" when Appliance is "Refrigerator"), reject it.
- IMPORTANT: If a candidate IS the requested part (like a mechanical washer, screw, cable, adapter, cord, bracket, or fuse) and does NOT explicitly say it's for a conflicting appliance, KEEP IT — universal/mechanical parts often do not name the device category in their title.
- If a brand is given, keep ONLY products of that brand (check vendor and title). If the brand is "none", keep any brand.
- Use only ids from the list. Order best match first, at most <<LIMIT>>.
- Return an empty list only if none of the candidates actually match the wanted part and brand.

Return ONLY valid JSON, no markdown:
{"selected_ids": []}"""
