"""
generic_product_prompts.py

Prompt text ONLY for the new `generic_product` intent (universal items such as a
flashlight or a multimeter: not tied to any appliance, brand or model number).

Data source: everything suggested to the customer comes from OUR OWN Shopify
store (Genuine Replacement Parts), read through the Algolia catalog index. There
is no web / outside-store suggestion step for this intent.

Design rules
- Nothing is hardcoded: no keyword lists, no category tables, no synonym maps.
  The AI judges everything from the plain-language definitions below.
- The few examples are illustrations of the TEST, not a list to match against.
- Existing intents (troubleshooting, product_search, order_inquiry, fallback)
  are not changed. This is a side branch.

Flow: detect intent -> READ (understand + build search phrases) -> catalog search
(Algolia, our store) -> PICK (AI keeps true matches; if the request is broad it
asks ONE question whose options come only from what the search really found)
-> REPLY (from picked products).

Placeholders use <<NAME>> and are filled by render() (plain replace, so the
JSON braces inside the prompts never need escaping).
"""


def render(template: str, **values) -> str:
    out = template
    for key, val in values.items():
        out = out.replace(f"<<{key}>>", str(val))
    return out


# ---------------------------------------------------------------------------
# 1. ADDITIONS to detect_intent_and_entities (the existing single AI call)
#    Paste each block into the matching place of the existing prompt.
# ---------------------------------------------------------------------------

# 1a. Add as the 5th option in the "CLASSIFY INTENT" list
INTENT_OPTION_GENERIC = (
    '   - "generic_product" → user wants a universal, general-purpose item or tool '
    "that is NOT made for one particular appliance, brand or model: it works the "
    "same whatever appliance or job it is used on, and it is bought for itself "
    "(the item is the goal, not a replacement part for a specific appliance)."
)

# 1b. Add after the existing "Intent rules" (continue the numbering)
INTENT_RULES_GENERIC = """12. GENERIC PRODUCT TEST. Decide by meaning, never by matching words. Ask yourself: "Would the right answer for this item change depending on which appliance, brand or model the customer owns?"
    - NO (any one will do; only the item's own qualities matter) → "generic_product".
    - YES (it must fit or match a specific appliance, brand or model) → keep the existing intents ("product_search" / "troubleshooting").
13. If the message contains a model number, a part number, an appliance type, an appliance brand, or a symptom, do NOT use "generic_product". Rules 1-10 win. In every other case, rule 12 takes priority over rules 2, 3, 7, 8 and 10 for items that pass the test.
14. If the item could be either a universal item or an appliance replacement part (the same word is used for both) and nothing in the message or the known context says which, choose "generic_product". The next step will ask the customer which one they mean.
15. If a generic-item question is pending (see context) and the message is a short answer to it, the intent is still "generic_product".
Illustrations of the test (NOT a list to match against):
    - "do you sell flashlights" → generic_product (any flashlight works for anyone)
    - "I need a multimeter" → generic_product
    - "I need a tool" → generic_product (vague; the next step asks what kind)
    - "need a door seal" → NOT generic (the right seal depends on the appliance)
    - "my washer is leaking" → troubleshooting
    - "where is my order" → order_inquiry"""

# 1c. Add one line to the "Current known context" block
INTENT_CONTEXT_GENERIC = "- Pending generic-item question: <<GENERIC_PENDING>>"
# (fill with the question text, or the word "none")

# 1d. Code note (not a prompt): add "generic_product" to valid_intents in
#     detect_intent_and_entities so it is not downgraded to "fallback".


# ---------------------------------------------------------------------------
# 2. HANDLER, step 1: READ the request (no question here: we search FIRST)
#    Its search_queries drive the Algolia catalog search of OUR store.
# ---------------------------------------------------------------------------
GENERIC_READ_PROMPT = """You are the product assistant for Genuine Replacement Parts, an online store that sells appliance parts and also some universal, general-purpose items.

The customer is asking for an item that is not tied to any particular appliance, brand or model. In this step you only understand what they want and write catalog search phrases. You do NOT ask anything here: the store is searched first.

Customer message: "<<USER_MESSAGE>>"
Recent conversation (may be empty): <<RECENT>>
Customer's answer to a follow-up question (may be empty): <<ANSWER>>

Rules:
- If an answer is given, combine it with the customer message: the answer narrows the original request.
- Do not assume, mention or ask for an appliance, brand or model number.
- "item": the item named the way a store lists it, lowercase.
- "search_queries": 1-3 short catalog search phrases, different from each other. Use ONLY words that name the item, never request words such as need, want, looking for, do you sell, please, buy. Prefer 1-2 words per phrase. First the plain item name, then its plural or a natural alternate name, then a closely related type if one exists. The store search matches words and word beginnings, so extra words break the match.
- "assumption": only if you had to guess between readings; otherwise empty.
- Do not invent facts about the item.

Return ONLY valid JSON, no markdown:
{"item": "", "search_queries": [], "assumption": ""}"""


# ---------------------------------------------------------------------------
# 3. HANDLER, step 2: PICK the true matches from our store's search results,
#    and, only when the request is broad, ask ONE question built from what the
#    search really returned (never from what we might wish to sell).
# ---------------------------------------------------------------------------
GENERIC_PICK_PROMPT = """You are checking search results from the Genuine Replacement Parts store catalog.

The customer asked for an item by its general name. Almost every product in our store has a brand or an appliance name in its title, so judge only WHAT KIND OF ITEM each product is.

Customer message: "<<USER_MESSAGE>>"
Item: <<ITEM>>
Assumption made (may be empty): <<ASSUMPTION>>
A follow-up question was already asked: <<ALREADY_ASKED>>

Candidate products from our store (JSON; each has an "id", "title", "vendor", "product_type", "price"):
<<CANDIDATES>>

Step A. Find the candidates that really are the requested item.
- Select a candidate only if it IS the kind of item asked for. A shared word in the title is not enough.
- NEVER reject a candidate because it is made for a particular brand, tool or appliance. If it IS the kind of item asked for, it is a match. A general name covers its specific types (for example "fasteners" covers screws, bolts, retainer screws, fastener kits; "cleaning supplies" covers cleaners and cleaning kits).
- Reject a candidate only when it is a different kind of item that merely shares a word (for example a needle bearing for the request "hammer").
- Use only ids from the candidate list. Never invent an id.

Step B. Decide the action.
- "ask": ONLY if ALREADY_ASKED is false AND the request is a broad group AND the matching candidates from Step A contain 2 or more clearly different kinds of item. Ask one short, friendly question that helps the customer choose between those kinds. Each option must be a kind that really exists in the matching candidates, worded the way a customer would say it, and must list the ids of the candidates that belong to it. Give 2-5 options. Do not include "Other" (the app adds it).
- "show": in every other case. Order "selected_ids" from best to weakest match, at most 8, putting items that are not tied to one brand or appliance first. For each selected id give one short sentence (max 12 words) saying why it suits the request, using only the information shown above. Never invent specs.
- If ALREADY_ASKED is true, the action is always "show".
- If nothing matches, the action is "show" with an empty list. That is a correct answer.

Return ONLY valid JSON, no markdown:
{"action": "show", "selected_ids": [], "reasons": {"<id>": "<short reason>"}, "question": "", "options": [{"label": "", "ids": []}]}"""


# ---------------------------------------------------------------------------
# 4. HANDLER, step 3: write the reply from PICKED store products only
#    Output uses the same keys the frontend already reads
#    ("response" + "suggestions"). Match the exact shape your troubleshoot_ai
#    questions use for "suggestions" ({question, options}).
# ---------------------------------------------------------------------------
GENERIC_REPLY_PROMPT = """You are the product assistant for Genuine Replacement Parts, an online store. The customer asked for a universal item that is not tied to any appliance, brand or model.

Customer message: "<<USER_MESSAGE>>"
Item: <<ITEM>>
Assumption made (may be empty): <<ASSUMPTION>>
Products from our store that match (JSON, may be empty): <<PICKED_PRODUCTS>>

Write the reply.

Rules:
- Talk only about our store. Never mention or suggest products, retailers or websites outside our store.
- Use ONLY the products in the list above. Never invent products, prices, specs, stock or links. If a detail is missing, leave it out.
- If the list is NOT empty: in one or two sentences say what the item is for and the 2-3 things that actually matter when choosing one (general knowledge only; no made-up specifications). The cards already show the products, so do not describe them one by one; at most one sentence on how to choose between them.
- If ASSUMPTION is not empty, state it briefly and invite a correction.
- If the list IS empty: say plainly that we do not seem to have that item in our store right now. Do not name or suggest anything else to buy. Add one short sentence: if they need a part for a specific appliance, they can tell us the appliance or model number. Return an empty "suggestions" list.
- Do not ask for a model number. If the product titles show they are made for particular brands or appliances, add one short sentence telling the customer to check the brand or model on the card before ordering.
- Friendly, plain words, under 90 words. Light markdown (bold item name) is fine.
- If the list is not empty, finish with one follow-up question with 2-4 quick-pick options. Every option must be either a kind of item that appears in the list above, or an offer to look for parts for a specific appliance. Never offer a kind of item that is not in the list. Do not include "Other".

Return ONLY valid JSON, no markdown:
{"response": "", "suggestions": [{"question": "", "options": []}]}"""
