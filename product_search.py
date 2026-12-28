# """
# product_search.py — Executes the correct Algolia query based on whichever
# entities (part number / model number / part type) are known, enriches
# results with live availability, and layers on AI product suggestions.
# """

# import logging
# import re
# import time
# from concurrent.futures import ThreadPoolExecutor

# from flask import copy_current_request_context, has_request_context

# from algolia import (
#     search_by_part_number,
#     search_by_model_number,
#     search_parts_by_model_and_type,
#     _norm_sku,
#     check_part_model_compatibility,
#     get_model_brand,
# )
# from encompass_service import enrich_with_availability
# from shopify_service import resolve_nla_substitutes
# from ai_services import generate_ai_product_suggestions


# logger = logging.getLogger(__name__)


# def _generate_ai_suggestions_parallel(
#     part_types: list[str],
#     entities: dict,
#     products_by_part_type: dict,
#     *,
#     session_id: str | None,
#     message_id: int | None,
#     selected_model: str,
#     symptom_context: str,
# ) -> list:
#     """Runs generate_ai_product_suggestions() for every part_type concurrently
#     instead of one-at-a-time. Each call is a live OpenAI web-search request
#     (several seconds on its own), so when a turn involves more than one
#     part_type, doing them sequentially was compounding that latency. This
#     changes nothing about *what* is returned — same per-part-type AI
#     suggestions, still shown alongside the catalog results — only how long
#     it takes to gather them."""
#     if not part_types:
#         return []

#     def _run_one(pt: str) -> list:
#         pt_entities = {**entities, "part_type": pt}
#         pt_suggestions = generate_ai_product_suggestions(
#             pt_entities,
#             products_by_part_type.get(pt, []),
#             session_id=session_id,
#             message_id=message_id,
#             selected_model=selected_model,
#             symptom_context=symptom_context,
#         )
#         for s in pt_suggestions:
#             s["matched_part_type"] = pt
#         return pt_suggestions

#     all_ai_suggestions: list = []
#     with ThreadPoolExecutor(max_workers=max(len(part_types), 1)) as executor:
#         for pt_suggestions in executor.map(_run_one, part_types):
#             all_ai_suggestions.extend(pt_suggestions)
#     return all_ai_suggestions


# def _enrich_and_resolve(products: list) -> list:
#     """Encompass availability, then Shopify NLA-substitute lookup (same two
#     steps, same order as before)."""
#     return resolve_nla_substitutes(enrich_with_availability(products))


# def _enrich_while_ai_runs(
#     unique_products: list,
#     part_types: list[str],
#     entities: dict,
#     *,
#     session_id: str | None,
#     message_id: int | None,
#     selected_model: str,
#     symptom_context: str,
# ) -> tuple[list, list]:
#     """Runs [Encompass availability -> Shopify NLA] in a background thread
#     WHILE the AI web-search suggestions run, instead of one after the other.

#     Why this is safe: generate_ai_product_suggestions() only reads `entities`
#     and `symptom_context`; it never reads the `products` list it is handed.
#     So the AI step does not need availability/NLA results, and the two jobs
#     are independent. Returned values are identical to the old sequential
#     code: (enriched_products, all_ai_suggestions).
#     """
#     t0 = time.perf_counter()

#     # Same grouping the old code built, only from the pre-enrichment cards
#     # (they are the same dict objects, enrichment fills them in place).
#     products_by_part_type: dict[str, list] = {pt: [] for pt in part_types}
#     for p in unique_products:
#         for pt in p.get("matched_part_types", [p.get("matched_part_type")]):
#             if pt in products_by_part_type:
#                 products_by_part_type[pt].append(p)

#     work = _enrich_and_resolve
#     if has_request_context():
#         # keep Flask session/request available inside the worker thread
#         work = copy_current_request_context(work)

#     with ThreadPoolExecutor(max_workers=1) as executor:
#         future = executor.submit(work, unique_products)
#         all_ai_suggestions = _generate_ai_suggestions_parallel(
#             part_types,
#             entities,
#             products_by_part_type,
#             session_id=session_id,
#             message_id=message_id,
#             selected_model=selected_model,
#             symptom_context=symptom_context,
#         )
#         enriched_products = future.result()  # re-raises if enrichment failed

#     logger.info(
#         f"[TIMING] enrich+nla running alongside AI suggestions: "
#         f"{(time.perf_counter() - t0) * 1000:.0f}ms total"
#     )
#     return enriched_products, all_ai_suggestions


# # DEFENSIVE FALLBACK ONLY: detect_intent_and_entities() / product_search_ai()
# # in ai_services.py are now prompted (and schema-typed) to return part_type
# # as a proper array of distinct parts directly — e.g. ["lock", "lid"] — so
# # in normal operation this function receives an already-split list and the
# # regex below never fires. It's kept here in case a raw combined string
# # ("lock,lid", "lock and lid", "lock & lid") still slips through — e.g. an
# # older cached session, or the model deviating from the schema — so a
# # combined string doesn't get sent to Algolia as one literal webcat value
# # that never matches a facet (see: "No facet values matched webcat='lock,lid'").
# _PART_TYPE_SPLIT_RE = re.compile(r"\s*(?:,|/|;|&|\band\b)\s*", re.IGNORECASE)


# def _phrase_in_text(phrase: str, text: str) -> bool:
#     """Whole-word/phrase containment check — True only if `phrase` appears
#     as its own word(s) inside `text`, not merely as a run of characters
#     inside a longer word. Plain `phrase in text` would wrongly match
#     "lock" inside "block" or "lid" inside "slide"; this uses word
#     boundaries (\\b) so only real word matches count."""
#     if not phrase:
#         return False
#     return re.search(rf"\b{re.escape(phrase)}\b", text) is not None


# def _expand_part_types(raw_part_types: list) -> list[str]:
#     """
#     Splits any combined part_type string ("lock,lid", "lock and lid") into
#     separate individual part types so each one is searched against Algolia
#     on its own. Normally a no-op — see module comment above — since the AI
#     layer already returns discrete parts. Preserves order and de-duplicates
#     case-insensitively.
#     """
#     expanded: list[str] = []
#     for raw in raw_part_types or []:
#         if not raw:
#             continue
#         pieces = [p.strip() for p in _PART_TYPE_SPLIT_RE.split(str(raw)) if p.strip()]
#         expanded.extend(pieces if pieces else [str(raw).strip()])

#     deduped: list[str] = []
#     seen_lower: set = set()
#     for pt in expanded:
#         key = pt.lower()
#         if key not in seen_lower:
#             seen_lower.add(key)
#             deduped.append(pt)
#     return deduped


# def clean_part_type_display(part_type: str) -> str:
#     """Formats part type strings cleanly with proper word spacing."""
#     if not part_type:
#         return ""
#     text = str(part_type).strip()

#     replacements = {
#         "controlboard": "control board",
#         "heatingelement": "heating element",
#         "doorlatch": "door latch",
#         "doorseal": "door seal",
#         "doorhinge": "door hinge",
#         "doorspring": "door spring",
#         "waterinletvalve": "water inlet valve",
#         "drainpump": "drain pump",
#         "thermalfuse": "thermal fuse",
#         "icemaker": "ice maker",
#         "waterfilter": "water filter",
#     }

#     low = text.lower()
#     for k, v in replacements.items():
#         if low == k:
#             return v
#         if k in low:
#             return low.replace(k, v)

#     return text


# def _format_search_response_message(
#     entities: dict, search_type: str, *, count: int = 0
# ) -> str:
#     """Formats a warm, natural, chatbot-style response message when returning products/suggestions."""
#     brand = (entities.get("brand") or "").strip().title()
#     appliance = (entities.get("appliance") or "").strip().lower()
#     model_number = (entities.get("model_number") or "").strip().upper()
#     part_number = (entities.get("part_number") or "").strip().upper()
#     part_types = entities.get("part_type") or []
#     if isinstance(part_types, str):
#         part_types = [part_types]
#     part_types = [clean_part_type_display(pt) for pt in part_types if pt]

#     device_desc = f"{brand} {appliance}".strip() if (brand or appliance) else ""

#     # if search_type == "part_number":
#     #     if device_desc:
#     #         return (
#     #             f"I found matching parts for part number **{part_number}** ({device_desc}). "
#     #             f"Check out the options below—let me know if you need to verify compatibility with a specific model!"
#     #         )
#     #     return (
#     #         f"I found matching parts for part number **{part_number}**. "
#     #         f"Take a look below—feel free to ask if you'd like to check compatibility with your model!"
#     #     )

#     # if search_type == "model_and_type":
#     #     if part_types and len(part_types) > 1:
#     #         part_items_html = "".join(f"<li>{pt}</li>" for pt in part_types)
#     #         list_block = f"<h4>I've found the compatible</h4><ul>{part_items_html}</ul>"
#     #         if device_desc:
#     #             return (
#     #                 f"{list_block}"
#     #                 f"parts for your <b>{device_desc}</b> (Model <b>{model_number}</b>). "
#     #                 f"Take a look at the matching options below—let me know if you have any questions or need help picking the right item!"
#     #             )
#     #         return (
#     #             f"{list_block}"
#     #             f"parts for model <b>{model_number}</b>. "
#     #             f"Check out the matching options below—let me know if you have any questions or need help picking the right part!"
#     #         )
#     #     elif part_types:
#     #         pt = part_types[0]
#     #         if device_desc:
#     #             return (
#     #                 f"I've found the compatible <b>{pt}</b> parts for your <b>{device_desc}</b> (Model <b>{model_number}</b>). "
#     #                 f"Take a look at the matching options below—let me know if you have any questions or need help picking the right item!"
#     #             )
#     #         return (
#     #             f"I've found the compatible <b>{pt}</b> parts for model <b>{model_number}</b>. "
#     #             f"Check out the matching options below—let me know if you have any questions or need help picking the right part!"
#     #         )

#     # if search_type == "model_only":
#     #     if device_desc:
#     #         return (
#     #             f"I retrieved the catalog parts and details for your **{device_desc}** (Model **{model_number}**). "
#     #             f"Explore the list below, or let me know what specific part or issue you'd like help with!"
#     #         )
#     #     return (
#     #         f"I retrieved the catalog parts and details for model **{model_number}**. "
#     #         f"Explore the list below, or let me know what specific part you're looking for!"
#     #     )
#     if search_type == "part_number":
#         return f"Here are the matches for part **{part_number}**:"

#     if search_type == "model_and_type":
#         model_txt = f" ({model_number})" if model_number else ""
#         if part_types:
#             joined = ", ".join(part_types)
#             if device_desc:
#                 return f"Compatible parts for your {device_desc}{model_txt}: <b>{joined}</b>"
#             return f"Compatible parts for model {model_number}: <b>{joined}</b>"

#     if search_type == "model_only":
#         if device_desc:
#             return f"Parts for your **{device_desc}** (**{model_number}**). Tell me the part or issue to narrow down."
#         return f"Parts for model **{model_number}**. Tell me the part or issue to narrow down."

#     return "I'd be happy to help you locate the right part! Could you share your appliance model number, part number, or describe what you need?"


# # ===========================================================================
# # PRODUCT SEARCH EXECUTION
# # ===========================================================================


# def execute_product_search(
#     entities: dict,
#     *,
#     session_id: str | None = None,
#     message_id: int | None = None,
#     selected_model: str = "gpt-4o",
#     symptom_context: str = "",
#     model_parts_cache: dict | None = None,
# ) -> tuple[list, str, list]:
#     """
#     Executes the correct Algolia query based on available entities.
#     Returns (products_list, response_message, ai_suggestions).
#     Priority: part_number > model+part_type > model_only > general

#     model_parts_cache: optional {model_number: [part_dict, ...]} built by
#     algolia.get_parts_for_model() once a model_number is verified (see
#     app.py). When the current model_number has an entry here, the
#     "model + part_type" branch below filters this list locally by
#     title/tags/part_type instead of re-querying Algolia per part_type —
#     the existing per-part-type Algolia search is left completely unchanged
#     as the fallback for whenever no cache is available.

#     symptom_context: optional free-text summary of the symptoms/diagnosis
#     that led here (e.g. from a troubleshooting conversation). When provided,
#     it's passed through to generate_ai_product_suggestions() so the
#     per-product descriptions can explain WHY a part fits what the customer
#     is actually experiencing, not just that it matches the model/part type.
#     """
#     part_number = entities.get("part_number")
#     model_number = entities.get("model_number")
#     part_types = entities.get("part_type") or []
#     if isinstance(part_types, str):
#         part_types = [part_types]

#     raw_part_types = list(part_types)
#     part_types = _expand_part_types(part_types)
#     if part_types != raw_part_types:
#         logger.info(
#             f"Split combined part_type entity {raw_part_types} → {part_types} "
#             f"so each part type is searched separately."
#         )

#     # 1. Part number — highest priority
#     if part_number:
#         products = search_by_part_number(part_number)
#         # Show the exact SKU only. Keep the loose neighbours (341241MA, 341241VP,
#         # ...) only when the number itself is not in the catalog.
#         _exact = [
#             p
#             for p in products
#             if _norm_sku(p.get("sku")) == _norm_sku(part_number)
#         ]
#         if _exact:
#             products = _exact
#         products = resolve_nla_substitutes(enrich_with_availability(products))
#         ai_suggestions = generate_ai_product_suggestions(
#             entities,
#             products,
#             session_id=session_id,
#             message_id=message_id,
#             selected_model=selected_model,
#             symptom_context=symptom_context,
#         )
#         msg = _format_search_response_message(
#             entities, "part_number", count=len(products)
#         )
#         return products, msg, ai_suggestions

#     # 2. Model + part type
#     if model_number and part_types:
#         cached_parts = (model_parts_cache or {}).get(model_number) or (
#             model_parts_cache or {}
#         ).get(_norm_sku(model_number))

#         if cached_parts:
#             # NEW PATH: model's parts list was already resolved once (see
#             # algolia.get_parts_for_model). Filter it locally by part_type —
#             # no Algolia round-trip at all for this turn.
#             logger.info(
#                 f"Using cached model→parts list for model={model_number} "
#                 f"({len(cached_parts)} parts) — filtering locally by "
#                 f"part_types={part_types} instead of querying Algolia"
#             )
#             seen: set = set()
#             unique_products: list = []
#             for pt in part_types:
#                 pt_lower = pt.strip().lower()
#                 for p in cached_parts:
#                     haystack = " ".join(
#                         [
#                             p.get("title") or "",
#                             p.get("part_type") or "",
#                             " ".join(p.get("tags") or []),
#                         ]
#                     ).lower()
#                     if not _phrase_in_text(pt_lower, haystack):
#                         continue

#                     pid = p.get("objectID") or p.get("sku")
#                     if pid not in seen:
#                         seen.add(pid)
#                         matched = dict(p)
#                         matched["matched_part_type"] = pt
#                         matched["matched_part_types"] = [pt]
#                         matched["product_type"] = matched.get("product_type") or "Part"
#                         unique_products.append(matched)
#                     else:
#                         for existing_p in unique_products:
#                             existing_pid = existing_p.get("objectID") or existing_p.get(
#                                 "sku"
#                             )
#                             if existing_pid == pid and pt not in existing_p.get(
#                                 "matched_part_types", []
#                             ):
#                                 existing_p["matched_part_types"].append(pt)
#                                 break
#             logger.info(
#                 f"Local filter for part_types={part_types} (model={model_number}) → "
#                 f"{len(unique_products)} match(es) from cached list: "
#                 f"{[p.get('sku') for p in unique_products]}"
#             )

#             unique_products, all_ai_suggestions = _enrich_while_ai_runs(
#                 unique_products,
#                 part_types,
#                 entities,
#                 session_id=session_id,
#                 message_id=message_id,
#                 selected_model=selected_model,
#                 symptom_context=symptom_context,
#             )

#             msg = _format_search_response_message(
#                 entities, "model_and_type", count=len(unique_products)
#             )
#             return unique_products, msg, all_ai_suggestions

#         # EXISTING PATH — unchanged. Runs whenever the model's parts list
#         # hasn't been cached (cache miss, model page has no 'parts'
#         # metafield, etc.) so behavior for anyone without the new field
#         # populated is untouched.
#         logger.info(
#             f"inside model number and part type search | model={model_number} "
#             f"part_types={part_types} (searched individually)"
#         )

#         # Search + collect hits per part_type separately so we can tag each
#         # product with the specific part_type ("cause") it was found for.
#         # A product can satisfy more than one part_type — we keep the first
#         # match as its primary matched_part_type but track all matches too.
#         seen: set = set()
#         unique_products: list = []
#         for pt in part_types:
#             hits = search_parts_by_model_and_type(model_number, pt)
#             logger.info(
#                 f"Algolia lookup for part_type='{pt}' (model={model_number}) → "
#                 f"{len(hits)} hit(s): {[h.get('sku') for h in hits]}"
#             )
#             for p in hits:
#                 if (p.get("product_type") or "").lower() != "part":
#                     logger.debug(
#                         f"execute_product_search: skipping non-Part product "
#                         f"objectID={p.get('objectID')} type={p.get('product_type')}"
#                     )
#                     continue
#                 pid = p.get("objectID") or p.get("id") or str(p)
#                 if pid not in seen:
#                     seen.add(pid)
#                     p["matched_part_type"] = pt
#                     p["matched_part_types"] = [pt]
#                     unique_products.append(p)
#                 else:
#                     # Already collected under an earlier part_type — record
#                     # this as an additional match without duplicating the card.
#                     for existing_p in unique_products:
#                         existing_pid = (
#                             existing_p.get("objectID")
#                             or existing_p.get("id")
#                             or str(existing_p)
#                         )
#                         if existing_pid == pid and pt not in existing_p.get(
#                             "matched_part_types", []
#                         ):
#                             existing_p["matched_part_types"].append(pt)
#                             break

#         unique_products, all_ai_suggestions = _enrich_while_ai_runs(
#             unique_products,
#             part_types,
#             entities,
#             session_id=session_id,
#             message_id=message_id,
#             selected_model=selected_model,
#             symptom_context=symptom_context,
#         )

#         msg = _format_search_response_message(
#             entities, "model_and_type", count=len(unique_products)
#         )
#         return (
#             unique_products,
#             msg,
#             all_ai_suggestions,
#         )

#     # 3. Model only
#     if model_number:
#         products = resolve_nla_substitutes(
#             enrich_with_availability(search_by_model_number(model_number))
#         )
#         msg = _format_search_response_message(
#             entities, "model_only", count=len(products)
#         )
#         return products, msg, []

#     msg = _format_search_response_message(entities, "none")
#     return [], msg, []


# # ===========================================================================
# # RECONCILED FINAL RECOMMENDATIONS (3RD TAB)
# # ===========================================================================


# def _pick_duplicate_variants(p: dict, vendor: str) -> list:
#     """
#     If the catalog has the SAME part number under several vendors:
#       - keep the ones whose vendor == the model's vendor
#         (if that vendor itself has duplicates -> keep all of them)
#       - if no model vendor is known, or none match -> keep all duplicates
#     If there is no duplicate, return [p] unchanged.
#     """
#     sku = p.get("sku")
#     key = _norm_sku(sku)
#     if not key:
#         return [p]

#     try:
#         hits = search_by_part_number(sku)
#     except Exception as exc:
#         logger.warning(f"duplicate-sku lookup failed for {sku}: {exc}")
#         return [p]

#     same, seen = [], set()
#     for h in hits:
#         if _norm_sku(h.get("sku")) != key:
#             continue
#         pid = h.get("objectID") or h.get("handle")
#         if pid in seen:
#             continue
#         seen.add(pid)
#         same.append(h)

#     if len(same) <= 1:
#         return [p]

#     # Duplicate part numbers only: do not pick records tagged "part-with-model".
#     # (If every duplicate has that tag, keep them all so nothing disappears.)
#     _without_pwm = [
#         h
#         for h in same
#         if "part-with-model"
#         not in [str(t).strip().lower() for t in (h.get("tags") or [])]
#     ]
#     if _without_pwm:
#         same = _without_pwm

#     v = (vendor or "").strip().lower()
#     chosen = (
#         [h for h in same if str(h.get("vendor") or "").strip().lower() == v]
#         if v
#         else []
#     )
#     if not chosen:
#         chosen = same

#     logger.info(
#         f"Duplicate part number {sku}: {len(same)} records "
#         f"(vendors={[h.get('vendor') for h in same]}), model vendor='{vendor}' "
#         f"-> showing {[h.get('vendor') for h in chosen]}"
#     )

#     variants, to_enrich = [], []
#     for h in chosen:
#         m = dict(p)
#         for k in (
#             "objectID",
#             "variant_id",
#             "sku",
#             "title",
#             "handle",
#             "image",
#             "images",
#             "price",
#             "vendor",
#             "barcode",
#             "inventory_available",
#             "is_nla",
#         ):
#             if k in h:
#                 m[k] = h[k]
#         m["_dup_variant"] = True
#         if h.get("objectID") != p.get("objectID"):
#             m.pop("availability", None)  # different record -> re-check stock
#             to_enrich.append(m)
#         variants.append(m)

#     if to_enrich:
#         enrich_with_availability(to_enrich)
#     return variants


# def _expand_duplicate_sku_products(products: list, vendor: str) -> list:
#     out = []
#     for p in products or []:
#         out.extend(_pick_duplicate_variants(p, vendor))
#     return out


# def build_final_recommendations(
#     entities: dict,
#     products: list,
#     ai_suggestions: list,
#     causes_grouped: list | None = None,
#     how_to_fix: list | None = None,
# ) -> list[dict]:
#     """
#     Combines Algolia catalog products and AI suggestions into unified, reconciled
#     product cards for the 3rd tab ("Final View").
#     - Merges catalog product data (image, SKU, title, price, redirect URL) with AI diagnostic/fix info.
#     - Verifies compatibility of AI-only suggestions against the model number, fetching full product details
#       from Algolia when compatible or rendering verified AI product cards.
#     """
#     model_number = (entities.get("model_number") or "").strip().upper()
#     causes_grouped = causes_grouped or []

#     cause_map: dict[str, dict] = {}
#     for c in causes_grouped:
#         pt = (c.get("part_type") or "").strip().lower()
#         if pt:
#             cause_map[pt] = {
#                 "description": c.get("description", ""),
#                 "steps": c.get("steps", []),
#                 "raw_cause": c.get("raw_cause", ""),
#             }

#     ai_reason_map: dict[str, str] = {}
#     for s in ai_suggestions or []:
#         pnum = str(s.get("part_number") or "").strip().upper()
#         if pnum and s.get("short_reason"):
#             ai_reason_map[pnum] = s.get("short_reason")

#     final_cards: list[dict] = []
#     seen_skus: set[str] = set()
#     rejected_ids: set[str] = set()

#     # # 1. Process Algolia products (matched catalog items)
#     # for p in products or []:
#     #     sku = str(p.get("sku") or p.get("objectID") or "").strip().upper()
#     #     if not sku or sku in seen_skus:
#     #         continue
#     #     seen_skus.add(sku)

#     # 1. Process Algolia products (matched catalog items)
#     # Vendor of the model (e.g. Midea) — used to pick between duplicate part numbers
#     model_vendor = ""
#     if model_number:
#         try:
#             model_vendor = get_model_brand(model_number) or ""
#         except Exception:
#             model_vendor = ""
#     if not model_vendor:
#         model_vendor = str(entities.get("brand") or "")

#     for p in _expand_duplicate_sku_products(products, model_vendor):
#         sku = str(p.get("sku") or p.get("objectID") or "").strip().upper()
#         card_key = f"{sku}|{p.get('objectID')}" if p.get("_dup_variant") else sku
#         if not sku or card_key in seen_skus:
#             continue
#         seen_skus.add(card_key)
#         seen_skus.add(sku)  # so the AI-only section below still skips this SKU

#         matched_pt = str(p.get("matched_part_type") or "").strip().lower()
#         if not matched_pt and p.get("matched_part_types"):
#             matched_pt = str(p.get("matched_part_types")[0]).strip().lower()

#         c_info = cause_map.get(matched_pt, {})
#         steps = c_info.get("steps", [])
#         cause_desc = c_info.get("description", "")
#         why_fits = ai_reason_map.get(sku) or p.get("short_reason") or ""

#         handle = p.get("handle") or ""
#         redirect_url = (
#             f"https://genuinereplacementparts.com/products/{handle}" if handle else ""
#         )

#         img = p.get("image")
#         if not img and isinstance(p.get("images"), list) and len(p.get("images")) > 0:
#             first_img = p.get("images")[0]
#             if isinstance(first_img, dict):
#                 img = first_img.get("src") or first_img.get("url")
#             elif isinstance(first_img, str):
#                 img = first_img

#         card_item = {
#             "objectID": p.get("objectID") or sku,
#             "variant_id": p.get("variant_id"),
#             "sku": p.get("sku") or sku,
#             "part_number": p.get("sku") or sku,
#             "title": p.get("title") or sku,
#             "name": p.get("title") or sku,
#             "image": img
#             or "https://cdn.shopify.com/s/files/1/0700/0293/3937/files/New_Project.png",
#             "handle": handle,
#             "redirect_url": redirect_url,
#             "price": p.get("price"),
#             "inventory_available": p.get("inventory_available", True),
#             "is_nla": p.get("is_nla", False),
#             "substitute_for": p.get("substitute_for"),
#             "barcode": p.get("barcode"),
#             "availability": p.get("availability") or {},
#             "vendor": p.get("vendor", ""),
#             "matched_part_type": p.get("matched_part_type") or matched_pt,
#             "why_fits": why_fits,
#             "cause_description": cause_desc,
#             "how_to_fix": steps,
#             "source": "reconciled_catalog",
#             "verified_compatible": True,
#         }
#         final_cards.append(card_item)

#     # 2. Process AI-only suggestions (not already in Algolia search results)
#     for s in ai_suggestions or []:
#         pnum = str(s.get("part_number") or "").strip().upper()
#         if not pnum or pnum in seen_skus:
#             if not pnum and s.get("name"):
#                 card_key = s.get("name").lower()
#                 if card_key in seen_skus:
#                     continue
#                 seen_skus.add(card_key)
#                 matched_pt = str(s.get("matched_part_type") or "").strip().lower()
#                 c_info = cause_map.get(matched_pt, {})
#                 final_cards.append(
#                     {
#                         "objectID": card_key,
#                         "sku": "",
#                         "part_number": "",
#                         "title": s.get("name"),
#                         "name": s.get("name"),
#                         "image": "https://cdn.shopify.com/s/files/1/0700/0293/3937/files/New_Project.png",
#                         "handle": "",
#                         "redirect_url": s.get("search_url") or "",
#                         "price": None,
#                         "inventory_available": True,
#                         "is_nla": False,
#                         "vendor": s.get("vendor") or "Verified Retailer",
#                         "matched_part_type": s.get("matched_part_type") or "",
#                         "why_fits": s.get("short_reason") or "",
#                         "cause_description": c_info.get("description", ""),
#                         "how_to_fix": c_info.get("steps", []),
#                         "source": "reconciled_ai",
#                         "verified_compatible": True,
#                     }
#                 )
#             continue

#         logger.info(
#             f"🔍 [AI-ONLY VERIFICATION START] Evaluating AI Suggestion: name='{s.get('name')}', part_number='{pnum}'"
#         )
#         logger.info(
#             f"   ↳ [STEP 1: ALGOLIA SKU LOOKUP] Searching Algolia catalog for SKU: '{pnum}'"
#         )

#         seen_skus.add(pnum)
#         matched_pt = str(s.get("matched_part_type") or "").strip().lower()
#         c_info = cause_map.get(matched_pt, {})

#         cat_hits = search_by_part_number(pnum)
#         if cat_hits:
#             hit = cat_hits[0]
#             if hit.get(
#                 "is_nla"
#             ):  # NLA? use its substitute if it has one, else keep NLA
#                 hit = (resolve_nla_substitutes([hit]) or [hit])[0]
#             logger.info(
#                 f"   ↳ [STEP 2: ALGOLIA HIT FOUND] Match found in catalog! Title='{hit.get('title')}', Handle='{hit.get('handle')}'"
#             )

#             # Relevance is decided by the web-search AI itself (same single call,
#             # see generate_ai_product_suggestions): it returns matches_request=false
#             # (or omits the part) when the part is not what the customer asked for.
#             # Only an explicit False rejects; a missing field is not a rejection.
#             # BUT the flag describes the part the AI proposed. If the catalog lookup
#             # returned a DIFFERENT SKU (fallback lookup / NLA substitute), the flag says
#             # nothing about the item we would actually show, so that item must pass the
#             # title/part-type check instead.
#             _ai_pn = str(s.get("ai_part_number") or "").strip().upper()
#             _shown_pn = str(hit.get("sku") or pnum or "").strip().upper()
#             _substituted = bool(_ai_pn) and bool(_shown_pn) and _ai_pn != _shown_pn
#             if _substituted and matched_pt:
#                 _title_l = str(hit.get("title") or "").lower()
#                 _pt_l = str(hit.get("part_type") or "").lower()
#                 _words = [w for w in matched_pt.split() if w]
#                 ai_matches_request = bool(_words) and all(
#                     _phrase_in_text(w, _title_l) or _phrase_in_text(w, _pt_l)
#                     for w in _words
#                 )
#                 logger.info(
#                     f"   ↳ [STEP 3: SUBSTITUTED PART] AI proposed '{_ai_pn}' but catalog gave "
#                     f"'{_shown_pn}' ('{hit.get('title')}') → title/part-type match={ai_matches_request}"
#                 )
#             else:
#                 ai_matches_request = s.get("matches_request") is not False
#                 logger.info(
#                     f"   ↳ [STEP 3: AI RELEVANCE] Requested part_type='{matched_pt}' "
#                     f"vs AI-reported kind='{s.get('actual_part_kind')}' "
#                     f"(catalog title='{hit.get('title')}') → matches_request={s.get('matches_request')}"
#                 )

#             # No part_type requested (bare part-number / model-only search):
#             # there is nothing to type-match against, so gate on real model
#             # compatibility instead of rejecting every suggestion.
#             if matched_pt:
#                 accept = ai_matches_request
#             elif model_number:
#                 _verdict = check_part_model_compatibility(pnum, model_number)
#                 accept = _verdict["status"] == "compatible"
#                 logger.info(
#                     f"   ↳ [STEP 3b: NO PART TYPE - MODEL COMPAT CHECK] "
#                     f"{pnum} vs {model_number} → {_verdict['status']}"
#                 )
#             else:
#                 accept = False  # no part type and no model: nothing verifies it

#             if accept:
#                 logger.info(
#                     f"   ✅ [VERIFICATION SUCCESS] Part '{pnum}' accepted for requested "
#                     f"part_type='{matched_pt}' — showing directly without a separate "
#                     f"model-compatibility check. Enriched with catalog image, price & redirect URL."
#                 )
#                 handle = hit.get("handle") or ""
#                 redirect_url = (
#                     f"https://genuinereplacementparts.com/products/{handle}"
#                     if handle
#                     else (s.get("search_url") or "")
#                 )
#                 img = hit.get("image")
#                 if (
#                     not img
#                     and isinstance(hit.get("images"), list)
#                     and len(hit.get("images")) > 0
#                 ):
#                     first_img = hit.get("images")[0]
#                     if isinstance(first_img, dict):
#                         img = first_img.get("src") or first_img.get("url")
#                     elif isinstance(first_img, str):
#                         img = first_img

#                 final_cards.append(
#                     {
#                         "objectID": hit.get("objectID") or pnum,
#                         "variant_id": hit.get("variant_id"),
#                         "sku": hit.get("sku") or pnum,
#                         "part_number": hit.get("sku") or pnum,
#                         "title": hit.get("title") or s.get("name") or pnum,
#                         "name": hit.get("title") or s.get("name") or pnum,
#                         "image": img
#                         or "https://cdn.shopify.com/s/files/1/0700/0293/3937/files/New_Project.png",
#                         "handle": handle,
#                         "redirect_url": redirect_url,
#                         "price": hit.get("price"),
#                         "inventory_available": hit.get("inventory_available", True),
#                         "is_nla": hit.get("is_nla", False),
#                         "vendor": hit.get("vendor")
#                         or s.get("vendor")
#                         or "Genuine Replacement Parts",
#                         "matched_part_type": s.get("matched_part_type") or matched_pt,
#                         "why_fits": s.get("short_reason") or "",
#                         "cause_description": c_info.get("description", ""),
#                         "how_to_fix": c_info.get("steps", []),
#                         "source": "reconciled_ai_catalog_title_match",
#                         "verified_compatible": True,
#                     }
#                 )
#                 continue
#             else:
#                 rejected_ids.add(pnum)
#                 rejected_ids.add(str(hit.get("sku") or "").strip().upper())
#                 logger.warning(
#                     f"   ❌ [REJECTED - NOT THE REQUESTED PART] Part '{pnum}' ('{hit.get('title')}') "
#                     f"did not pass the relevance check for part_type='{matched_pt}' — omitting from final list."
#                 )
#                 continue

#         # Case: SKU not found in local catalog — verify AI web search result context
#         logger.info(
#             f"   ↳ [STEP 2: NO ALGOLIA SKU HIT] SKU '{pnum}' not in local catalog."
#         )
#         search_url_str = str(s.get("search_url") or "").upper()
#         short_reason_str = str(s.get("short_reason") or "").upper()

#         if (
#             model_number
#             and model_number not in search_url_str
#             and model_number not in short_reason_str
#         ):
#             logger.warning(
#                 f"   ❌ [REJECTED - UNVERIFIED MODEL] AI web pick '{pnum}' search result URL/reason does not confirm compatibility with target model '{model_number}'. Omitting from final list."
#             )
#             continue

#         logger.info(
#             f"   ✅ [AI WEB VERIFICATION SUCCESS] AI web pick '{pnum}' confirmed compatible with model '{model_number}'. Adding product card."
#         )
#         final_cards.append(
#             {
#                 "objectID": pnum,
#                 "sku": pnum,
#                 "part_number": pnum,
#                 "title": s.get("name") or f"Part #{pnum}",
#                 "name": s.get("name") or f"Part #{pnum}",
#                 "image": "https://cdn.shopify.com/s/files/1/0700/0293/3937/files/New_Project.png",
#                 "handle": "",
#                 "redirect_url": s.get("search_url") or "",
#                 "price": None,
#                 "inventory_available": True,
#                 "is_nla": False,
#                 "vendor": s.get("vendor") or "Retailer Verified",
#                 "matched_part_type": s.get("matched_part_type") or matched_pt,
#                 "why_fits": s.get("short_reason") or "",
#                 "cause_description": c_info.get("description", ""),
#                 "how_to_fix": c_info.get("steps", []),
#                 "source": "reconciled_ai",
#                 "verified_compatible": True,
#             }
#         )

#     # Remove ONLY suggestions whose catalog match was the wrong item
#     # (e.g. a Model page returned for a part). AI web leads that are simply
#     # not in our store are untouched.
#     rejected_ids.discard("")
#     if rejected_ids:

#         def _is_rejected(s: dict) -> bool:
#             ids = {
#                 str(s.get(k) or "").strip().upper()
#                 for k in ("part_number", "sku", "objectID")
#             }
#             return bool(ids & rejected_ids)

#         if ai_suggestions is not None:
#             ai_suggestions[:] = [s for s in ai_suggestions if not _is_rejected(s)]
#         for _g in causes_grouped:
#             _g["ai_suggestions"] = [
#                 s for s in (_g.get("ai_suggestions") or []) if not _is_rejected(s)
#             ]

#     return final_cards
"""
product_search.py — Executes the correct Algolia query based on whichever
entities (part number / model number / part type) are known, enriches
results with live availability, and layers on AI product suggestions.
"""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from config import Config

from flask import copy_current_request_context, has_request_context

from encompass_service import enrich_with_availability
from shopify_service import (
    resolve_nla_substitutes,
    search_by_part_number,
    search_part_variants_fast,
    search_by_model_number,
    search_parts_by_model_and_type,
    _norm_sku,
    check_part_model_compatibility,
    get_model_brand,
)
from ai_services import generate_ai_product_suggestions


logger = logging.getLogger(__name__)


def _generate_ai_suggestions_parallel(
    part_types: list[str],
    entities: dict,
    products_by_part_type: dict,
    *,
    session_id: str | None,
    message_id: int | None,
    selected_model: str,
    symptom_context: str,
) -> list:
    """Runs generate_ai_product_suggestions() for every part_type concurrently
    instead of one-at-a-time. Each call is a live OpenAI web-search request
    (several seconds on its own), so when a turn involves more than one
    part_type, doing them sequentially was compounding that latency. This
    changes nothing about *what* is returned — same per-part-type AI
    suggestions, still shown alongside the catalog results — only how long
    it takes to gather them."""
    if not part_types:
        return []

    model_num = (entities.get("model_number") or "").strip()
    if model_num:
        part_types_to_search = [
            pt for pt in part_types if not products_by_part_type.get(pt)
        ]
        if not part_types_to_search:
            logger.info(
                f"Skipping AI web-search suggestions — all requested part_types={part_types} "
                f"already matched catalog parts for model={model_num}."
            )
            return []
    else:
        part_types_to_search = part_types

    def _run_one(pt: str) -> list:
        pt_entities = {**entities, "part_type": pt}
        pt_suggestions = generate_ai_product_suggestions(
            pt_entities,
            products_by_part_type.get(pt, []),
            session_id=session_id,
            message_id=message_id,
            selected_model=selected_model,
            symptom_context=symptom_context,
        )
        for s in pt_suggestions:
            s["matched_part_type"] = pt
        return pt_suggestions

    all_ai_suggestions: list = []
    with ThreadPoolExecutor(max_workers=max(len(part_types_to_search), 1)) as executor:
        for pt_suggestions in executor.map(
            Config.wrap_context(_run_one), part_types_to_search
        ):
            all_ai_suggestions.extend(pt_suggestions)
    return all_ai_suggestions


def _enrich_and_resolve(products: list) -> list:
    """Encompass availability, then Shopify NLA-substitute lookup (same two
    steps, same order as before)."""
    return resolve_nla_substitutes(enrich_with_availability(products))


def _enrich_while_ai_runs(
    unique_products: list,
    part_types: list[str],
    entities: dict,
    *,
    session_id: str | None,
    message_id: int | None,
    selected_model: str,
    symptom_context: str,
) -> tuple[list, list]:
    """Runs [Encompass availability -> Shopify NLA] in a background thread
    WHILE the AI web-search suggestions run, instead of one after the other.

    Why this is safe: generate_ai_product_suggestions() only reads `entities`
    and `symptom_context`; it never reads the `products` list it is handed.
    So the AI step does not need availability/NLA results, and the two jobs
    are independent. Returned values are identical to the old sequential
    code: (enriched_products, all_ai_suggestions).
    """
    t0 = time.perf_counter()

    # Same grouping the old code built, only from the pre-enrichment cards
    # (they are the same dict objects, enrichment fills them in place).
    products_by_part_type: dict[str, list] = {pt: [] for pt in part_types}
    for p in unique_products:
        for pt in p.get("matched_part_types", [p.get("matched_part_type")]):
            if pt in products_by_part_type:
                products_by_part_type[pt].append(p)

    work = Config.wrap_context(
        copy_current_request_context(_enrich_and_resolve)
        if has_request_context()
        else _enrich_and_resolve
    )

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(work, unique_products)
        all_ai_suggestions = _generate_ai_suggestions_parallel(
            part_types,
            entities,
            products_by_part_type,
            session_id=session_id,
            message_id=message_id,
            selected_model=selected_model,
            symptom_context=symptom_context,
        )
        enriched_products = future.result()  # re-raises if enrichment failed

    logger.info(
        f"[TIMING] enrich+nla running alongside AI suggestions: "
        f"{(time.perf_counter() - t0) * 1000:.0f}ms total"
    )
    return enriched_products, all_ai_suggestions


# DEFENSIVE FALLBACK ONLY: detect_intent_and_entities() / product_search_ai()
# in ai_services.py are now prompted (and schema-typed) to return part_type
# as a proper array of distinct parts directly — e.g. ["lock", "lid"] — so
# in normal operation this function receives an already-split list and the
# regex below never fires. It's kept here in case a raw combined string
# ("lock,lid", "lock and lid", "lock & lid") still slips through — e.g. an
# older cached session, or the model deviating from the schema — so a
# combined string doesn't get sent to Algolia as one literal webcat value
# that never matches a facet (see: "No facet values matched webcat='lock,lid'").
_PART_TYPE_SPLIT_RE = re.compile(r"\s*(?:,|/|;|&|\band\b)\s*", re.IGNORECASE)


def _phrase_in_text(phrase: str, text: str) -> bool:
    """Whole-word/phrase containment check — True only if `phrase` appears
    as its own word(s) inside `text`, not merely as a run of characters
    inside a longer word. Plain `phrase in text` would wrongly match
    "lock" inside "block" or "lid" inside "slide"; this uses word
    boundaries (\\b) so only real word matches count."""
    if not phrase:
        return False
    return re.search(rf"\b{re.escape(phrase)}\b", text) is not None


def _expand_part_types(raw_part_types: list) -> list[str]:
    """
    Splits any combined part_type string ("lock,lid", "lock and lid") into
    separate individual part types so each one is searched against Algolia
    on its own. Normally a no-op — see module comment above — since the AI
    layer already returns discrete parts. Preserves order and de-duplicates
    case-insensitively.
    """
    expanded: list[str] = []
    for raw in raw_part_types or []:
        if not raw:
            continue
        pieces = [p.strip() for p in _PART_TYPE_SPLIT_RE.split(str(raw)) if p.strip()]
        expanded.extend(pieces if pieces else [str(raw).strip()])

    deduped: list[str] = []
    seen_lower: set = set()
    for pt in expanded:
        key = pt.lower()
        if key not in seen_lower:
            seen_lower.add(key)
            deduped.append(pt)
    return deduped


def clean_part_type_display(part_type: str) -> str:
    """Formats part type strings cleanly with proper word spacing."""
    if not part_type:
        return ""
    text = str(part_type).strip()

    replacements = {
        "controlboard": "control board",
        "heatingelement": "heating element",
        "doorlatch": "door latch",
        "doorseal": "door seal",
        "doorhinge": "door hinge",
        "doorspring": "door spring",
        "waterinletvalve": "water inlet valve",
        "drainpump": "drain pump",
        "thermalfuse": "thermal fuse",
        "icemaker": "ice maker",
        "waterfilter": "water filter",
    }

    low = text.lower()
    for k, v in replacements.items():
        if low == k:
            return v
        if k in low:
            return low.replace(k, v)

    return text


_PART_TYPE_FALLBACK_TIERS: dict[str, list[list[str]]] = {
    "evaporator fan motor": [
        ["fan motor", "evaporator fan", "cooling fan", "compact fan", "blower", "fan"],
    ],
    "condenser fan motor": [
        ["fan motor", "condenser fan", "cooling fan", "compact fan", "blower", "fan"],
    ],
    "fan motor": [
        ["fan motor", "cooling fan", "compact fan", "blower", "fan"],
    ],
    "door gasket": [["gasket", "door seal", "seal"]],
    "door seal": [["door gasket", "seal", "gasket"]],
    "water inlet valve": [["inlet valve", "water valve", "valve"]],
    "temperature sensor": [["sensor", "thermistor", "thermostat"]],
    "drain pump": [["pump"]],
    "circulation pump": [["pump"]],
    "heating element": [["heater", "element"]],
    "control board": [["main board", "control module", "control unit", "board"]],
}


def _cached_part_haystack(p: dict) -> str:
    return " ".join(
        [
            p.get("title") or "",
            p.get("part_type") or "",
            " ".join(p.get("tags") or []),
        ]
    ).lower()


def _match_cached_parts_for_type(pt_lower: str, cached_parts: list[dict]) -> list[dict]:
    """Match cached model parts by exact phrase first, then tiered title/type aliases."""
    indexed = [(p, _cached_part_haystack(p)) for p in cached_parts]

    exact = [p for p, hay in indexed if _phrase_in_text(pt_lower, hay)]
    if exact:
        return exact

    tiers = _PART_TYPE_FALLBACK_TIERS.get(pt_lower)
    if tiers is None:
        words = [w for w in pt_lower.split() if len(w) > 2]
        tiers = []
        if len(words) >= 2:
            tiers.append([" ".join(words[-2:])])
            last = words[-1]
            if len(last) >= 4 and last not in ("part", "parts", "unit", "assembly"):
                tiers.append([last])

    for tier_terms in tiers:
        hits = [
            p
            for p, hay in indexed
            if any(_phrase_in_text(term, hay) for term in tier_terms)
        ]
        if hits:
            return hits
    return []


def _format_search_response_message(
    entities: dict, search_type: str, *, count: int = 0
) -> str:
    """Formats a warm, natural, chatbot-style response message when returning products/suggestions."""
    brand = (entities.get("brand") or "").strip().title()
    appliance = (entities.get("appliance") or "").strip().lower()
    model_number = (entities.get("model_number") or "").strip().upper()
    part_number = (entities.get("part_number") or "").strip().upper()
    part_types = entities.get("part_type") or []
    if isinstance(part_types, str):
        part_types = [part_types]
    part_types = [clean_part_type_display(pt) for pt in part_types if pt]

    device_desc = f"{brand} {appliance}".strip() if (brand or appliance) else ""

    # if search_type == "part_number":
    #     if device_desc:
    #         return (
    #             f"I found matching parts for part number **{part_number}** ({device_desc}). "
    #             f"Check out the options below—let me know if you need to verify compatibility with a specific model!"
    #         )
    #     return (
    #         f"I found matching parts for part number **{part_number}**. "
    #         f"Take a look below—feel free to ask if you'd like to check compatibility with your model!"
    #     )

    # if search_type == "model_and_type":
    #     if part_types and len(part_types) > 1:
    #         part_items_html = "".join(f"<li>{pt}</li>" for pt in part_types)
    #         list_block = f"<h4>I've found the compatible</h4><ul>{part_items_html}</ul>"
    #         if device_desc:
    #             return (
    #                 f"{list_block}"
    #                 f"parts for your <b>{device_desc}</b> (Model <b>{model_number}</b>). "
    #                 f"Take a look at the matching options below—let me know if you have any questions or need help picking the right item!"
    #             )
    #         return (
    #             f"{list_block}"
    #             f"parts for model <b>{model_number}</b>. "
    #             f"Check out the matching options below—let me know if you have any questions or need help picking the right part!"
    #         )
    #     elif part_types:
    #         pt = part_types[0]
    #         if device_desc:
    #             return (
    #                 f"I've found the compatible <b>{pt}</b> parts for your <b>{device_desc}</b> (Model <b>{model_number}</b>). "
    #                 f"Take a look at the matching options below—let me know if you have any questions or need help picking the right item!"
    #             )
    #         return (
    #             f"I've found the compatible <b>{pt}</b> parts for model <b>{model_number}</b>. "
    #             f"Check out the matching options below—let me know if you have any questions or need help picking the right part!"
    #         )

    # if search_type == "model_only":
    #     if device_desc:
    #         return (
    #             f"I retrieved the catalog parts and details for your **{device_desc}** (Model **{model_number}**). "
    #             f"Explore the list below, or let me know what specific part or issue you'd like help with!"
    #         )
    #     return (
    #         f"I retrieved the catalog parts and details for model **{model_number}**. "
    #         f"Explore the list below, or let me know what specific part you're looking for!"
    #     )
    if search_type == "part_number":
        return f"Here are the matches for part **{part_number}**:"

    if search_type == "model_and_type":
        model_txt = f" ({model_number})" if model_number else ""
        if part_types:
            joined = ", ".join(part_types)
            if device_desc:
                return f"Compatible parts for your {device_desc}{model_txt}: <b>{joined}</b>"
            return f"Compatible parts for model {model_number}: <b>{joined}</b>"

    if search_type == "model_only":
        if device_desc:
            return f"Parts for your **{device_desc}** (**{model_number}**). Tell me the part or issue to narrow down."
        return f"Parts for model **{model_number}**. Tell me the part or issue to narrow down."

    return "I'd be happy to help you locate the right part! Could you share your appliance model number, part number, or describe what you need?"


# ===========================================================================
# PRODUCT SEARCH EXECUTION
# ===========================================================================


def execute_product_search(
    entities: dict,
    *,
    session_id: str | None = None,
    message_id: int | None = None,
    selected_model: str = "gpt-4o",
    symptom_context: str = "",
    model_parts_cache: dict | None = None,
) -> tuple[list, str, list]:
    """
    Executes the correct Algolia query based on available entities.
    Returns (products_list, response_message, ai_suggestions).
    Priority: part_number > model+part_type > model_only > general

    model_parts_cache: optional {model_number: [part_dict, ...]} built by
    algolia.get_parts_for_model() once a model_number is verified (see
    app.py). When the current model_number has an entry here, the
    "model + part_type" branch below filters this list locally by
    title/tags/part_type instead of re-querying Algolia per part_type —
    the existing per-part-type Algolia search is left completely unchanged
    as the fallback for whenever no cache is available.

    symptom_context: optional free-text summary of the symptoms/diagnosis
    that led here (e.g. from a troubleshooting conversation). When provided,
    it's passed through to generate_ai_product_suggestions() so the
    per-product descriptions can explain WHY a part fits what the customer
    is actually experiencing, not just that it matches the model/part type.
    """
    part_number = entities.get("part_number")
    model_number = entities.get("model_number")
    part_types = entities.get("part_type") or []
    if isinstance(part_types, str):
        part_types = [part_types]

    raw_part_types = list(part_types)
    part_types = _expand_part_types(part_types)
    if part_types != raw_part_types:
        logger.info(
            f"Split combined part_type entity {raw_part_types} → {part_types} "
            f"so each part type is searched separately."
        )

    # 1. Part number — highest priority
    if part_number:
        products = search_by_part_number(part_number)
        # Show the exact SKU only. Keep the loose neighbours (341241MA, 341241VP,
        # ...) only when the number itself is not in the catalog.
        _exact = [
            p
            for p in products
            if _norm_sku(p.get("sku")) == _norm_sku(part_number)
        ]
        if _exact:
            products = _exact
        products = resolve_nla_substitutes(enrich_with_availability(products))
        ai_suggestions = generate_ai_product_suggestions(
            entities,
            products,
            session_id=session_id,
            message_id=message_id,
            selected_model=selected_model,
            symptom_context=symptom_context,
        )
        msg = _format_search_response_message(
            entities, "part_number", count=len(products)
        )
        return products, msg, ai_suggestions

    # 2. Model + part type
    if model_number and part_types:
        cached_parts = (model_parts_cache or {}).get(model_number) or (
            model_parts_cache or {}
        ).get(_norm_sku(model_number))

        if cached_parts:
            # Filter the cached Shopify model->parts list locally by part_type
            # so this turn avoids per-part-type Shopify queries.
            logger.info(
                f"Using cached model→parts list for model={model_number} "
                f"({len(cached_parts)} parts) — filtering locally by "
                f"part_types={part_types} instead of querying Shopify per type"
            )
            seen: set = set()
            unique_products: list = []
            for pt in part_types:
                pt_lower = pt.strip().lower()
                for p in _match_cached_parts_for_type(pt_lower, cached_parts):
                    pid = p.get("objectID") or p.get("sku")
                    if pid not in seen:
                        seen.add(pid)
                        matched = dict(p)
                        matched["matched_part_type"] = pt
                        matched["matched_part_types"] = [pt]
                        matched["product_type"] = matched.get("product_type") or "Part"
                        unique_products.append(matched)
                    else:
                        for existing_p in unique_products:
                            existing_pid = existing_p.get("objectID") or existing_p.get(
                                "sku"
                            )
                            if existing_pid == pid and pt not in existing_p.get(
                                "matched_part_types", []
                            ):
                                existing_p["matched_part_types"].append(pt)
                                break
            cached_summary = "\n".join(
                f"   [{idx}] sku={p.get('sku')!r} | part_type={p.get('part_type')!r} | title={p.get('title')!r}"
                for idx, p in enumerate(cached_parts, 1)
            )
            logger.info(
                f"Cached parts for model={model_number} ({len(cached_parts)}):\n{cached_summary}"
            )
            logger.info(
                f"Local filter for part_types={part_types} (model={model_number}) → "
                f"{len(unique_products)} match(es) from cached list: "
                f"{[p.get('sku') for p in unique_products]}"
            )

            unique_products, all_ai_suggestions = _enrich_while_ai_runs(
                unique_products,
                part_types,
                entities,
                session_id=session_id,
                message_id=message_id,
                selected_model=selected_model,
                symptom_context=symptom_context,
            )

            msg = _format_search_response_message(
                entities, "model_and_type", count=len(unique_products)
            )
            return unique_products, msg, all_ai_suggestions

        # EXISTING PATH — unchanged. Runs whenever the model's parts list
        # hasn't been cached (cache miss, model page has no 'parts'
        # metafield, etc.) so behavior for anyone without the new field
        # populated is untouched.
        logger.info(
            f"inside model number and part type search | model={model_number} "
            f"part_types={part_types} (searched individually)"
        )

        # Search + collect hits per part_type separately so we can tag each
        # product with the specific part_type ("cause") it was found for.
        # A product can satisfy more than one part_type — we keep the first
        # match as its primary matched_part_type but track all matches too.
        seen: set = set()
        unique_products: list = []
        for pt in part_types:
            hits = search_parts_by_model_and_type(model_number, pt)
            logger.info(
                f"Shopify lookup for part_type='{pt}' (model={model_number}) → "
                f"{len(hits)} hit(s): {[h.get('sku') for h in hits]}"
            )
            for p in hits:
                if (p.get("product_type") or "").lower() != "part":
                    logger.debug(
                        f"execute_product_search: skipping non-Part product "
                        f"objectID={p.get('objectID')} type={p.get('product_type')}"
                    )
                    continue
                pid = p.get("objectID") or p.get("id") or str(p)
                if pid not in seen:
                    seen.add(pid)
                    p["matched_part_type"] = pt
                    p["matched_part_types"] = [pt]
                    unique_products.append(p)
                else:
                    # Already collected under an earlier part_type — record
                    # this as an additional match without duplicating the card.
                    for existing_p in unique_products:
                        existing_pid = (
                            existing_p.get("objectID")
                            or existing_p.get("id")
                            or str(existing_p)
                        )
                        if existing_pid == pid and pt not in existing_p.get(
                            "matched_part_types", []
                        ):
                            existing_p["matched_part_types"].append(pt)
                            break

        unique_products, all_ai_suggestions = _enrich_while_ai_runs(
            unique_products,
            part_types,
            entities,
            session_id=session_id,
            message_id=message_id,
            selected_model=selected_model,
            symptom_context=symptom_context,
        )

        msg = _format_search_response_message(
            entities, "model_and_type", count=len(unique_products)
        )
        return (
            unique_products,
            msg,
            all_ai_suggestions,
        )

    # 3. Model only
    if model_number:
        products = resolve_nla_substitutes(
            enrich_with_availability(search_by_model_number(model_number))
        )
        msg = _format_search_response_message(
            entities, "model_only", count=len(products)
        )
        return products, msg, []

    msg = _format_search_response_message(entities, "none")
    return [], msg, []


# ===========================================================================
# RECONCILED FINAL RECOMMENDATIONS (3RD TAB)
# ===========================================================================


def _pick_duplicate_variants(p: dict, vendor: str) -> list:
    """
    If the catalog has the SAME part number under several vendors:
      - keep the ones whose vendor == the model's vendor
        (if that vendor itself has duplicates -> keep all of them)
      - if no model vendor is known, or none match -> keep all duplicates
    If there is no duplicate, return [p] unchanged.
    """
    sku = p.get("sku")
    key = _norm_sku(sku)
    if not key:
        return [p]

    try:
        hits = search_part_variants_fast(sku)
    except Exception as exc:
        logger.warning(f"duplicate-sku lookup failed for {sku}: {exc}")
        return [p]

    same, seen = [], set()
    for h in hits:
        if _norm_sku(h.get("sku")) != key:
            continue
        pid = h.get("objectID") or h.get("handle")
        if pid in seen:
            continue
        seen.add(pid)
        same.append(h)

    if len(same) <= 1:
        return [p]

    # Duplicate part numbers only: do not pick records tagged "part-with-model".
    # (If every duplicate has that tag, keep them all so nothing disappears.)
    _without_pwm = [
        h
        for h in same
        if "part-with-model"
        not in [str(t).strip().lower() for t in (h.get("tags") or [])]
    ]
    if _without_pwm:
        same = _without_pwm

    v = (vendor or "").strip().lower()
    chosen = (
        [h for h in same if str(h.get("vendor") or "").strip().lower() == v]
        if v
        else []
    )
    if not chosen:
        chosen = same

    logger.info(
        f"Duplicate part number {sku}: {len(same)} records "
        f"(vendors={[h.get('vendor') for h in same]}), model vendor='{vendor}' "
        f"-> showing {[h.get('vendor') for h in chosen]}"
    )

    variants, to_enrich = [], []
    for h in chosen:
        m = dict(p)
        for k in (
            "objectID",
            "variant_id",
            "sku",
            "title",
            "handle",
            "image",
            "images",
            "price",
            "vendor",
            "barcode",
            "inventory_available",
            "is_nla",
        ):
            if k in h:
                m[k] = h[k]
        m["_dup_variant"] = True
        if h.get("objectID") != p.get("objectID"):
            m.pop("availability", None)  # different record -> re-check stock
            to_enrich.append(m)
        variants.append(m)

    if to_enrich:
        enrich_with_availability(to_enrich)
    return variants


def _expand_duplicate_sku_products(products: list, vendor: str) -> list:
    out = []
    for p in products or []:
        out.extend(_pick_duplicate_variants(p, vendor))
    return out


def build_final_recommendations(
    entities: dict,
    products: list,
    ai_suggestions: list,
    causes_grouped: list | None = None,
    how_to_fix: list | None = None,
) -> list[dict]:
    """
    Combines Algolia catalog products and AI suggestions into unified, reconciled
    product cards for the 3rd tab ("Final View").
    - Merges catalog product data (image, SKU, title, price, redirect URL) with AI diagnostic/fix info.
    - Verifies compatibility of AI-only suggestions against the model number, fetching full product details
      from Algolia when compatible or rendering verified AI product cards.
    """
    model_number = (entities.get("model_number") or "").strip().upper()
    causes_grouped = causes_grouped or []

    cause_map: dict[str, dict] = {}
    for c in causes_grouped:
        pt = (c.get("part_type") or "").strip().lower()
        if pt:
            cause_map[pt] = {
                "description": c.get("description", ""),
                "steps": c.get("steps", []),
                "raw_cause": c.get("raw_cause", ""),
            }

    ai_reason_map: dict[str, str] = {}
    for s in ai_suggestions or []:
        pnum = str(s.get("part_number") or "").strip().upper()
        if pnum and s.get("short_reason"):
            ai_reason_map[pnum] = s.get("short_reason")

    final_cards: list[dict] = []
    seen_skus: set[str] = set()

    # # 1. Process Algolia products (matched catalog items)
    # for p in products or []:
    #     sku = str(p.get("sku") or p.get("objectID") or "").strip().upper()
    #     if not sku or sku in seen_skus:
    #         continue
    #     seen_skus.add(sku)

    # 1. Process Algolia products (matched catalog items)
    # Vendor of the model (e.g. Midea) — used to pick between duplicate part numbers
    model_vendor = ""
    if model_number:
        try:
            model_vendor = get_model_brand(model_number) or ""
        except Exception:
            model_vendor = ""
    if not model_vendor:
        model_vendor = str(entities.get("brand") or "")

    for p in _expand_duplicate_sku_products(products, model_vendor):
        sku = str(p.get("sku") or p.get("objectID") or "").strip().upper()
        card_key = f"{sku}|{p.get('objectID')}" if p.get("_dup_variant") else sku
        if not sku or card_key in seen_skus:
            continue
        seen_skus.add(card_key)
        seen_skus.add(sku)  # so the AI-only section below still skips this SKU

        matched_pt = str(p.get("matched_part_type") or "").strip().lower()
        if not matched_pt and p.get("matched_part_types"):
            matched_pt = str(p.get("matched_part_types")[0]).strip().lower()

        c_info = cause_map.get(matched_pt, {})
        steps = c_info.get("steps", [])
        cause_desc = c_info.get("description", "")
        why_fits = ai_reason_map.get(sku) or p.get("short_reason") or ""

        handle = p.get("handle") or ""
        store_url = Config.get_shopify_config()["public_url"]
        redirect_url = f"{store_url}/products/{handle}" if handle else ""

        img = p.get("image")
        if not img and isinstance(p.get("images"), list) and len(p.get("images")) > 0:
            first_img = p.get("images")[0]
            if isinstance(first_img, dict):
                img = first_img.get("src") or first_img.get("url")
            elif isinstance(first_img, str):
                img = first_img

        card_item = {
            "objectID": p.get("objectID") or sku,
            "variant_id": p.get("variant_id"),
            "sku": p.get("sku") or sku,
            "part_number": p.get("sku") or sku,
            "title": p.get("title") or sku,
            "name": p.get("title") or sku,
            "image": img
            or "https://cdn.shopify.com/s/files/1/0700/0293/3937/files/New_Project.png",
            "handle": handle,
            "redirect_url": redirect_url,
            "price": p.get("price"),
            "inventory_available": p.get("inventory_available", True),
            "is_nla": p.get("is_nla", False),
            "substitute_for": p.get("substitute_for"),
            "barcode": p.get("barcode"),
            "availability": p.get("availability") or {},
            "vendor": p.get("vendor", ""),
            "matched_part_type": p.get("matched_part_type") or matched_pt,
            "matched_part_types": list(
                p.get("matched_part_types")
                or ([matched_pt] if matched_pt else [])
            ),
            "why_fits": why_fits,
            "cause_description": cause_desc,
            "how_to_fix": steps,
            "source": "reconciled_catalog",
            "verified_compatible": True,
        }
        final_cards.append(card_item)

    # 2. Process AI-only suggestions (not already in Algolia search results)
    for s in ai_suggestions or []:
        pnum = str(s.get("part_number") or "").strip().upper()
        if not pnum or pnum in seen_skus:
            if not pnum and s.get("name"):
                card_key = s.get("name").lower()
                if card_key in seen_skus:
                    continue
                seen_skus.add(card_key)
                matched_pt = str(s.get("matched_part_type") or "").strip().lower()
                c_info = cause_map.get(matched_pt, {})
                cat_by_name = []
                if s.get("full_product"):
                    cat_by_name = [s["full_product"]]
                elif not model_number:
                    _raw_name_hits = search_by_part_number(s.get("name"))
                    _req_words = [
                        w for w in matched_pt.split() if len(w) > 2
                    ] if matched_pt else []
                    for _nh in _raw_name_hits:
                        _tl = str(_nh.get("title") or "").lower()
                        if not _req_words or all(_phrase_in_text(w, _tl) for w in _req_words):
                            cat_by_name.append(_nh)
                            break
                if cat_by_name:
                    _hit = cat_by_name[0]
                    _handle = _hit.get("handle") or ""
                    _store_url = Config.get_shopify_config()["public_url"]
                    _redirect = f"{_store_url}/products/{_handle}" if _handle else ""
                    _sku = str(_hit.get("sku") or "").strip().upper()
                    final_cards.append(
                        {
                            "objectID": _hit.get("objectID") or _sku or card_key,
                            "variant_id": _hit.get("variant_id"),
                            "sku": _hit.get("sku") or _sku,
                            "part_number": _hit.get("sku") or _sku,
                            "title": _hit.get("title") or s.get("name"),
                            "name": _hit.get("title") or s.get("name"),
                            "image": _hit.get("image")
                            or "https://cdn.shopify.com/s/files/1/0700/0293/3937/files/New_Project.png",
                            "handle": _handle,
                            "redirect_url": _redirect,
                            "price": _hit.get("price"),
                            "inventory_available": _hit.get("inventory_available", True),
                            "is_nla": _hit.get("is_nla", False),
                            "vendor": _hit.get("vendor") or s.get("vendor") or "",
                            "matched_part_type": s.get("matched_part_type") or "",
                            "why_fits": s.get("short_reason") or "",
                            "cause_description": c_info.get("description", ""),
                            "how_to_fix": c_info.get("steps", []),
                            "source": "reconciled_ai_catalog_title_match",
                            "verified_compatible": True,
                        }
                    )
                    continue
                final_cards.append(
                    {
                        "objectID": card_key,
                        "sku": "",
                        "part_number": "",
                        "title": s.get("name"),
                        "name": s.get("name"),
                        "image": "https://cdn.shopify.com/s/files/1/0700/0293/3937/files/New_Project.png",
                        "handle": "",
                        "redirect_url": "",
                        "price": None,
                        "inventory_available": True,
                        "is_nla": False,
                        "vendor": s.get("vendor") or "Verified Retailer",
                        "matched_part_type": s.get("matched_part_type") or "",
                        "why_fits": s.get("short_reason") or "",
                        "cause_description": c_info.get("description", ""),
                        "how_to_fix": c_info.get("steps", []),
                        "source": "reconciled_ai",
                        "verified_compatible": True,
                    }
                )
            continue

        logger.info(
            f"🔍 [AI-ONLY VERIFICATION START] Evaluating AI Suggestion: name='{s.get('name')}', part_number='{pnum}'"
        )
        logger.info(
            f"   ↳ [STEP 1: CATALOG SKU LOOKUP] Searching Shopify catalog for SKU: '{pnum}'"
        )

        seen_skus.add(pnum)
        matched_pt = str(s.get("matched_part_type") or "").strip().lower()
        c_info = cause_map.get(matched_pt, {})

        cat_hits = search_by_part_number(pnum)
        if cat_hits:
            hit = cat_hits[0]
            if hit.get(
                "is_nla"
            ):  # NLA? use its substitute if it has one, else keep NLA
                hit = (resolve_nla_substitutes([hit]) or [hit])[0]
            logger.info(
                f"   ↳ [STEP 2: CATALOG HIT FOUND] Match found in catalog! Title='{hit.get('title')}', Handle='{hit.get('handle')}'"
            )

            # Relevance is decided by the web-search AI itself (same single call,
            # see generate_ai_product_suggestions): it returns matches_request=false
            # (or omits the part) when the part is not what the customer asked for.
            # Only an explicit False rejects; a missing field is not a rejection.
            # BUT the flag describes the part the AI proposed. If the catalog lookup
            # returned a DIFFERENT SKU (fallback lookup / NLA substitute), the flag says
            # nothing about the item we would actually show, so that item must pass the
            # title/part-type check instead.
            _ai_pn = str(s.get("ai_part_number") or "").strip().upper()
            _shown_pn = str(hit.get("sku") or pnum or "").strip().upper()
            _substituted = bool(_ai_pn) and bool(_shown_pn) and _ai_pn != _shown_pn
            if _substituted and matched_pt:
                _title_l = str(hit.get("title") or "").lower()
                _pt_l = str(hit.get("part_type") or "").lower()
                _words = [w for w in matched_pt.split() if w]
                ai_matches_request = bool(_words) and all(
                    _phrase_in_text(w, _title_l) or _phrase_in_text(w, _pt_l)
                    for w in _words
                )
                logger.info(
                    f"   ↳ [STEP 3: SUBSTITUTED PART] AI proposed '{_ai_pn}' but catalog gave "
                    f"'{_shown_pn}' ('{hit.get('title')}') → title/part-type match={ai_matches_request}"
                )
            else:
                ai_matches_request = s.get("matches_request") is not False
                logger.info(
                    f"   ↳ [STEP 3: AI RELEVANCE] Requested part_type='{matched_pt}' "
                    f"vs AI-reported kind='{s.get('actual_part_kind')}' "
                    f"(catalog title='{hit.get('title')}') → matches_request={s.get('matches_request')}"
                )

            # Whenever a model_number is known, gate AI-suggested catalog SKUs on
            # real model compatibility (custom.parts / custom.models) so an
            # incompatible SKU (like 611878100 for RO510) is never shown.
            if model_number:
                _shown_sku = str(hit.get("sku") or pnum).strip()
                _verdict = check_part_model_compatibility(_shown_sku, model_number)
                is_compat = _verdict["status"] == "compatible"
                logger.info(
                    f"   ↳ [STEP 3b: MODEL COMPAT CHECK] "
                    f"{_shown_sku} vs {model_number} → {_verdict['status']}"
                )
                accept = (ai_matches_request and is_compat) if matched_pt else is_compat
            elif matched_pt:
                accept = ai_matches_request
            else:
                accept = False  # no part type and no model: nothing verifies it

            if accept:
                logger.info(
                    f"   ✅ [VERIFICATION SUCCESS] Part '{pnum}' verified for "
                    f"part_type='{matched_pt}' model='{model_number or 'none'}'. "
                    f"Enriched with catalog image, price & redirect URL."
                )
                handle = hit.get("handle") or ""
                store_url = Config.get_shopify_config()["public_url"]
                redirect_url = f"{store_url}/products/{handle}" if handle else ""
                img = hit.get("image")
                if (
                    not img
                    and isinstance(hit.get("images"), list)
                    and len(hit.get("images")) > 0
                ):
                    first_img = hit.get("images")[0]
                    if isinstance(first_img, dict):
                        img = first_img.get("src") or first_img.get("url")
                    elif isinstance(first_img, str):
                        img = first_img

                final_cards.append(
                    {
                        "objectID": hit.get("objectID") or pnum,
                        "variant_id": hit.get("variant_id"),
                        "sku": hit.get("sku") or pnum,
                        "part_number": hit.get("sku") or pnum,
                        "title": hit.get("title") or s.get("name") or pnum,
                        "name": hit.get("title") or s.get("name") or pnum,
                        "image": img
                        or "https://cdn.shopify.com/s/files/1/0700/0293/3937/files/New_Project.png",
                        "handle": handle,
                        "redirect_url": redirect_url,
                        "price": hit.get("price"),
                        "inventory_available": hit.get("inventory_available", True),
                        "is_nla": hit.get("is_nla", False),
                        "vendor": hit.get("vendor")
                        or s.get("vendor")
                        or "Genuine Replacement Parts",
                        "matched_part_type": s.get("matched_part_type") or matched_pt,
                        "why_fits": s.get("short_reason") or "",
                        "cause_description": c_info.get("description", ""),
                        "how_to_fix": c_info.get("steps", []),
                        "source": "reconciled_ai_catalog_title_match",
                        "verified_compatible": True,
                    }
                )
                continue
            else:
                logger.warning(
                    f"   ❌ [REJECTED - NOT THE REQUESTED PART] Part '{pnum}' ('{hit.get('title')}') "
                    f"did not pass the relevance check for part_type='{matched_pt}' — omitting from final list."
                )
                continue

        # Case: SKU not found in local catalog — verify AI web search result context
        logger.info(
            f"   ↳ [STEP 2: NO CATALOG SKU HIT] SKU '{pnum}' not in Shopify catalog."
        )
        search_url_str = str(
            s.get("web_verify_url") or s.get("search_url") or ""
        ).upper()
        short_reason_str = str(s.get("short_reason") or "").upper()

        if (
            model_number
            and model_number not in search_url_str
            and model_number not in short_reason_str
        ):
            logger.warning(
                f"   ❌ [REJECTED - UNVERIFIED MODEL] AI web pick '{pnum}' search result URL/reason does not confirm compatibility with target model '{model_number}'. Omitting from final list."
            )
            continue

        logger.info(
            f"   ✅ [AI WEB VERIFICATION SUCCESS] AI web pick '{pnum}' confirmed compatible with model '{model_number}'. Adding product card."
        )
        final_cards.append(
            {
                "objectID": pnum,
                "sku": pnum,
                "part_number": pnum,
                "title": s.get("name") or f"Part #{pnum}",
                "name": s.get("name") or f"Part #{pnum}",
                "image": "https://cdn.shopify.com/s/files/1/0700/0293/3937/files/New_Project.png",
                "handle": "",
                "redirect_url": "",
                "price": None,
                "inventory_available": True,
                "is_nla": False,
                "vendor": s.get("vendor") or "Retailer Verified",
                "matched_part_type": s.get("matched_part_type") or matched_pt,
                "why_fits": s.get("short_reason") or "",
                "cause_description": c_info.get("description", ""),
                "how_to_fix": c_info.get("steps", []),
                "source": "reconciled_ai",
                "verified_compatible": True,
            }
        )

    return final_cards
