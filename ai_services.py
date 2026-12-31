"""
ai_services.py — All OpenAI-powered logic: intent/entity detection,
troubleshooting & product-search conversational flows, and AI-generated
product suggestions (catalog ranking + live web search).
"""

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from openai import OpenAI
from config import Config
import database as db
from entities import APPLIANCE_PART_COMPATIBILITY
from generic_product_prompts import (
    INTENT_OPTION_GENERIC,
    INTENT_RULES_GENERIC,
)

logger = logging.getLogger(__name__)

openai_client = OpenAI(api_key=Config.OPENAI_API_KEY)


# Matches the separators an AI response might still use if it deviates from
# the "always return part_type as an array" instruction (e.g. comma-joins
# multiple parts into one string anyway). Kept as a defensive fallback only —
# the prompts below are the primary mechanism for multi-part detection now.
_PART_TYPE_SPLIT_RE = re.compile(r"\s*(?:,|/|;|&|\band\b)\s*", re.IGNORECASE)


def current_session_id():
    """Return the Flask session_id, or None outside a request (e.g. worker threads)."""
    try:
        from flask import session, has_request_context

        if has_request_context():
            return session.get("session_id")
    except Exception:
        pass
    return None


def log_ai_usage(
    res,
    *,
    model,
    call_type,
    prompt="",
    response="",
    session_id=None,
    message_id=None,
    source=None,
    site=None,
):
    """Save tokens of ONE OpenAI call into ai_calls. Never raises."""
    try:
        u = getattr(res, "usage", None)
        # chat.completions uses prompt_tokens/completion_tokens,
        # responses API uses input_tokens/output_tokens
        t_in = (
            (getattr(u, "prompt_tokens", None) or getattr(u, "input_tokens", None) or 0)
            if u
            else 0
        )
        t_out = (
            (
                getattr(u, "completion_tokens", None)
                or getattr(u, "output_tokens", None)
                or 0
            )
            if u
            else 0
        )
        db.save_ai_call(
            session_id=session_id or current_session_id(),
            message_id=message_id,
            call_type=call_type,
            model=model,
            prompt=prompt,
            response=response,
            tokens_input=t_in,
            tokens_output=t_out,
            source=source,
            site=site,
        )
    except Exception as exc:
        logger.warning(f"log_ai_usage failed ({call_type}): {exc}")


def _normalize_part_type(pt) -> list[str]:
    """Coerces any part_type value an AI call returns (None, a plain string,
    a comma/and-joined string, or already a list) into a clean list[str]."""
    if not pt:
        return []
    if isinstance(pt, str):
        pieces = [p.strip() for p in _PART_TYPE_SPLIT_RE.split(pt) if p.strip()]
        return pieces or [pt.strip()]
    return [str(p).strip() for p in pt if p]


# ===========================================================================
# ENTITY & INTENT DETECTION
# ===========================================================================


def detect_intent_and_entities(
    message: str,
    memory: dict,
    model: str = "gpt-4o-mini",
    allow_generic: bool = True,
) -> dict:
    """
    OPTIMIZED: Replaces the two separate calls to detect_intent() and
    extract_entities_ai() with a single combined OpenAI call.
    Saves ~0.5–1 second per turn.

    Returns a dict with keys:
        intent     : product_search | troubleshooting | order_inquiry | fallback
                     | generic_product
        appliance  : str | None
        brand      : str | None
        part_type  : list[str]  (always a list — [] if none mentioned, one
                     element for a single part, multiple elements if the
                     user named more than one part in the same message)
        symptom    : str | None
        is_compatibility_question : bool
    """
    entities = memory.get("entities", {})

    pending_question = memory.get("pending_question")
    pending_options = memory.get("pending_options") or []
    awaiting_field = memory.get("awaiting_field")

    pending_block = ""
    if pending_question and awaiting_field:
        options_str = ", ".join(pending_options) if pending_options else "none listed"
        pending_block = f"""
PENDING QUESTION CONTEXT (important — read before extracting):
The app just asked the user this question, which is still unanswered:
"{pending_question}"
It is specifically waiting on the "{awaiting_field}" field.
Options shown to the user as quick-pick buttons: {options_str}

These options are examples/shortcuts, NOT a closed list — the user is always
free to type something else entirely. Extract exactly what the user said
into "{awaiting_field}":
- If their reply matches one of the options — exactly, or describes the
  same thing in their own words (e.g. options include "Door Seal" and they
  say "the rubber ring around the door") — extract that matching concept.
- If their reply names something that is NOT one of the options (e.g. the
  options are "Pump, Belt, Door Seal" and the user says "basket" or "the
  drum bearing"), extract the thing they actually named — "basket" or
  "drum bearing" — verbatim. NEVER substitute the closest-sounding listed
  option for something the user didn't say. Guessing a nearby option when
  the user named something else is a worse mistake than extracting an
  unusual value.
- If their reply also describes a problem/symptom (e.g. "basket is not
  working", "pump is broken"), extract BOTH: the named part/component into
  "{awaiting_field}" and the problem into "symptom".
- Only leave "{awaiting_field}" null if the reply clearly does NOT answer
  this question at all — e.g. it's a greeting, an unrelated topic, a
  request to change the model/brand/appliance instead, or a clarifying
  question back to the app like "what do you mean?".
{"- Since the field being answered is part_type, remember part_type is ALWAYS an array — put every distinct part the user names in this reply into the part_type array (one element if they named one part, several if they named more than one)." if awaiting_field == "part_type" else ""}
"""

    # generic_product: text of a pending generic-item question (own memory key,
    # NOT an entity), so a short reply to it is still classified as generic_product.
    _generic_pending_text = (memory.get("generic_pending") or {}).get(
        "question"
    ) or "none"
    _existing_ctx = (not allow_generic) or bool(
        entities.get("model_number")
        or entities.get("part_number")
        or entities.get("appliance")
        or entities.get("brand")
        or awaiting_field
    )
    _generic_option = "" if _existing_ctx else INTENT_OPTION_GENERIC + "\n"
    _generic_rules = "" if _existing_ctx else INTENT_RULES_GENERIC + "\n"
    _generic_ctx_line = (
        ""
        if _existing_ctx
        else f"- Pending generic-item question: {_generic_pending_text}\n"
    )
    prompt = f"""You are an appliance assistant. Do TWO things at once from the user message:

1. CLASSIFY INTENT — pick exactly one:
   - "product_search"  → user wants to find/buy a specific part (mentions part name, part number, model number, brand, or wants a replacement)
   - "troubleshooting" → user has a problem/symptom and needs diagnosis
   - "order_inquiry"   → user asks about existing order, tracking, shipment, return, refund
{_generic_option}   - "fallback"        → greeting, off-topic, or cannot be classified above

2. EXTRACT ENTITIES from the message (concise, lowercase, null if not mentioned):
   - appliance  : type of appliance or product (e.g. "refrigerator", "washer", "dryer", "laptop", "tv", "monitor", "desktop", "tablet", "camera")
   - brand      : appliance MANUFACTURER name only (e.g. "ge", "lg", "whirlpool") — null if not mentioned.
       * A model number or part number (an alphanumeric code such as "ADW1100N20BB",
         "SCA2000FBB02", "WD28X31819") is NEVER a brand. If the message is just such a
         code, return brand null — the code is captured separately by the app.
   - part_type  : ARRAY of specific part name(s) the user is asking about.
       * First decide: is the user naming ONE part or MULTIPLE distinct parts?
       * One part (e.g. "drain pump") → ["drain pump"]
       * Multiple parts (e.g. "lock and lid", "belt, pump, and motor") →
         one array element per part → ["lock", "lid"] / ["belt", "pump", "motor"]
       * Nothing mentioned → []
       * NEVER return part_type as a plain string and NEVER join multiple
         parts into one comma-separated string — always a JSON array, even
         for a single part.
       * Don't split a single part's own multi-word name (e.g. "door gasket",
         "lid switch assembly" are each ONE element) — only split when the
         user is clearly naming separate, distinct parts.
   - symptom    : described problem (e.g. "not cooling", "leaking") — null if not mentioned

Current known context:
- Appliance: {entities.get('appliance') or 'unknown'}
- Brand: {entities.get('brand') or 'unknown'}
- Model number: {entities.get('model_number') or 'unknown'}
- Part type: {", ".join(entities.get('part_type') or []) or 'unknown'}
{_generic_ctx_line}
Intent rules:
1. Brand name mentioned (e.g. "Samsung", "GE", "LG", "Whirlpool") → ALWAYS "product_search", never "fallback"
2. Appliance type mentioned (e.g. "refrigerator", "washer") → ALWAYS "product_search", never "fallback"
3. Part name / part number / model number mentioned → "product_search"
4. Symptom / malfunction described → "troubleshooting"
5. Both part and symptom → "troubleshooting" takes priority
6. Order status / tracking / return / refund → "order_inquiry"
7. "fallback" ONLY for messages with zero appliance context — e.g. pure greetings ("hi", "hello") or completely unrelated topics ("how do I make pasta")
8. NEVER return "fallback" if ANY of these are present: brand, appliance type, part name, part number, model number, or symptom
9. If user asks to CHANGE, UPDATE, MODIFY, ALTER, SWITCH, REPLACE, EDIT, or RESET any entity (brand, model number, appliance, or part type), set intent to "product_search" and extract any new entity values specified.
10. NEW SEARCH OVERRIDE: If the user message asks for a replacement part (e.g. "Do you have a replacement...", "I need a...", "Find me..."), names a new appliance, model, or part type, ALWAYS extract the new entities (appliance, brand, part_type) AND set intent to "product_search" (or "troubleshooting"). DO NOT classify a new search request as fallback or an answer to a previous pending question!
11. COMPATIBILITY QUESTION: set "is_compatibility_question" to true if the user is asking whether a part/model/product WORKS WITH, FITS, or IS COMPATIBLE with something else (e.g. "is this compatible with my model", "does this part compatible with my model", "will this fit", "does this work with SC800P", "are these compatible"). Otherwise false. This is independent of intent — it can be true alongside "product_search". When they refer to the current/shown part with generic words like "this part", "it", or "these" without naming a specific part type (like filter/pump/belt), do NOT put "part" or "this part" in "part_type" — keep "part_type": [].
12. EXPLANATION QUESTION: set "is_explanation_question" to true when the user is asking ABOUT what the assistant already said or showed (why a part was listed or added, which of the shown parts to buy, whether they are all needed or compatible, what model or source was used, how sure the assistant is) and is NOT asking to search for a new part. A part name inside such a question (for example "why did you add a main compressor?") is NOT a request for that part: return part_type [] for these messages. Otherwise false.
13. MORE-OPTIONS & OTHER-PARTS FLAGS:
    - "wants_more_options": set true when the user asks to see more, additional, or other options/parts than already shown (e.g. "show more", "any other options"). Otherwise false.
    - "wants_other_parts": set true when the user wants to move away from / replace the current part type and instead see OTHER or DIFFERENT parts available for their model or appliance (e.g. "show other parts", "rather than this show other parts", "what other parts do you have for this model?", "show anything else that fits", "not drive belt, show other parts"). Otherwise false.
    - Whenever "wants_other_parts" is true, ALWAYS set "intent" to "product_search" (NEVER "fallback") and leave "part_type": [] unless the user explicitly named a specific replacement part to search instead.
14. HOW-TO FLAG: set "is_howto_question" to true when the user asks for instructions, steps, a guide or an explanation of HOW to do a hands-on job on an appliance or part (install, replace, remove, change, clean, fit, reset), in any wording, for example "how do I replace a door gasket", "give me installation steps", "explain installation of a drain pump", "guide me to change the filter". It is still true when the message also contains a model number or the part is not named yet. It is false for: buying or finding a part, asking whether a part fits, diagnosing or testing why something does not work, finding the model number or label, and questions about the assistant's earlier answer. It is independent of intent: still fill appliance, brand and part_type, and set the intent exactly as the rules above say.
{_generic_rules}{pending_block}
User message: "{message}"

Return ONLY valid JSON, no markdown:
{{"intent": "...", "appliance": null, "brand": null, "part_type": [], "symptom": null, "is_compatibility_question": false, "wants_more_options": false, "wants_other_parts": false, "is_explanation_question": false, "is_howto_question": false}}"""

    try:
        res = openai_client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
            response_format={"type": "json_object"},
        )
        log_ai_usage(
            res,
            model=model,
            call_type="intent",
            prompt=prompt,
            response=res.choices[0].message.content or "",
        )
        result = json.loads(res.choices[0].message.content)

        # part_type is always a list from here on — the prompt asks the model
        # to already return an array; this just guards against deviation.
        result["part_type"] = _normalize_part_type(result.get("part_type"))
        result["is_compatibility_question"] = bool(
            result.get("is_compatibility_question")
        )
        result["wants_more_options"] = bool(result.get("wants_more_options"))
        result["wants_other_parts"] = bool(result.get("wants_other_parts"))
        result["is_explanation_question"] = bool(result.get("is_explanation_question"))
        result["is_howto_question"] = bool(result.get("is_howto_question"))

        # Validate intent
        valid_intents = {
            "product_search",
            "troubleshooting",
            "order_inquiry",
            "fallback",
            "generic_product",
        }
        if result.get("intent") not in valid_intents:
            logger.warning(
                f"Combined AI returned unexpected intent '{result.get('intent')}', defaulting to fallback"
            )
            result["intent"] = "fallback"
        if result["wants_other_parts"] and result.get("intent") == "fallback":
            result["intent"] = "product_search"

        logger.info(f"Combined intent+entities: {result}")
        return result

    except Exception as exc:
        logger.error(f"detect_intent_and_entities failed: {exc}")
        # Keyword fallback for intent
        msg = message.lower()
        intent = "fallback"
        if any(
            k in msg
            for k in [
                "part",
                "motor",
                "belt",
                "filter",
                "compressor",
                "element",
                "pump",
                "valve",
                "thermostat",
            ]
        ):
            intent = "product_search"
        return {
            "intent": intent,
            "appliance": None,
            "brand": None,
            "part_type": [],
            "symptom": None,
            "is_compatibility_question": False,
            "wants_more_options": False,
            "wants_other_parts": False,
        }


# Keep individual functions as thin wrappers so nothing else in the codebase breaks
def detect_intent(message: str, memory: dict, model: str = "gpt-4o-mini") -> str:
    """Thin wrapper — calls the combined function and returns only the intent."""
    return detect_intent_and_entities(message, memory, model=model).get(
        "intent", "fallback"
    )


# def extract_entities_ai(user_message: str, model: str = "gpt-4o-mini") -> dict:
#     """
#     Kept for backward-compatibility but in the main chat() route we now call
#     detect_intent_and_entities() once instead of this + detect_intent() separately.
#     """
#     prompt = f"""Extract appliance information from the user message. Return JSON only.

# RULES:
# - Keep values concise and lowercase.
# - If a field is not mentioned, return null.

# FIELDS:
# - appliance: type of appliance (e.g. "refrigerator", "washer", "dryer", "dishwasher")
# - brand: appliance brand if mentioned (e.g. "ge", "lg", "whirlpool"). Return null if none.
# - part_type: specific part name (e.g. "drain pump", "water filter", "door gasket")
# - symptom: described problem (e.g. "not cooling", "leaking", "making noise")

# USER: "{user_message}"

# OUTPUT (JSON only, no markdown):
# {{"appliance": null, "brand": null, "part_type": null, "symptom": null}}"""

#     try:
#         res = openai_client.chat.completions.create(
#             model=model,
#             messages=[{"role": "user", "content": prompt}],
#             temperature=0,
#             response_format={"type": "json_object"},
#         )
#         return json.loads(res.choices[0].message.content)
#     except Exception as exc:
#         logger.error(f"extract_entities_ai failed: {exc}")
#         return {}


def order_flow_still_answering(
    user_message: str, stage: str, *, session_id: str | None = None
) -> bool:
    """True if the message answers the order-lookup question being asked
    (email / order total); False if the user has moved on to something else.
    On any failure returns True, so the existing order flow is unchanged."""
    asked = (
        "the email address used when placing the order"
        if stage == "order_ask_email"
        else "the total price of the order"
    )
    prompt = f"""A support chatbot just asked the customer for {asked}.
Customer's reply: "{user_message}"

Is the reply an attempt to answer that question (even a typo or a refusal to share it), or is the customer asking
something new / unrelated (a part, an appliance problem, a model number, a policy question)?

Return ONLY JSON: {{"answering": true}} or {{"answering": false}}"""
    result = _call_openai(
        prompt,
        temperature=0.0,
        session_id=session_id,
        call_type="order_flow_check",
    )
    if not isinstance(result, dict) or "answering" not in result:
        return True
    return bool(result.get("answering"))


def order_support_reply(
    user_message: str, support_contact: str, *, session_id: str | None = None
) -> str:
    """AI-written reply for return-policy / order-status questions.
    The chat cannot look up orders or quote return terms yet, so the reply
    sends the customer to support. Nothing is stored or detected."""
    prompt = f"""You are the support assistant for Genuine Replacement Parts, an online appliance parts store.

Customer message: "{user_message}"

The customer is asking about a return, refund, cancellation, order status, tracking or another question about an order.
This chat cannot look up orders or confirm return terms right now. Our support team handles these.

Support contact (the only contact details you may give): {support_contact}

Write the reply:
- Warm and reassuring, 2-3 short sentences, under 50 words, in the customer's language.
- Acknowledge exactly what they asked (for example the return, or the order).
- Say our support team can help with it, and give the support contact above.
- Never invent policies, return windows, fees, order details, tracking or timelines. Never ask for an email, order number or personal details.
- Add one short closing line saying they can keep asking about parts here.
- Light markdown is fine (put the contact details on separate lines).

Return ONLY valid JSON, no markdown fences: {{"response": ""}}"""
    result = _call_openai(
        prompt,
        temperature=0.3,
        session_id=session_id,
        call_type="order_support_reply",
    )
    text = (result or {}).get("response") if isinstance(result, dict) else ""
    if text and str(text).strip():
        return str(text).strip()
    return f"Our support team can help with that: {support_contact}."


SUPPORT_URL = "https://genuinereplacementparts.com/pages/contact"


def is_support_request_ai(
    user_message: str,
    *,
    previous_reply: str = "",
    store_name: str = "",
    session_id: str | None = None,
) -> bool:
    """AI check: is the customer asking for the support team, a human, or store contact details?
    Runs on every message BEFORE the other flows. On any failure returns False."""
    shop_label = (store_name or "our online parts store").strip()
    prev_ctx = (
        f'\nPrevious bot reply: "{previous_reply[:250]}"'
        if (previous_reply or "").strip()
        else ""
    )
    prompt = f"""You are a classifier for the chat of {shop_label}, an online parts store.{prev_ctx}

Customer message: "{user_message}"

Question: did the customer ask to contact / talk to the store's support team, customer service, a real person, OR ask for the store's phone/mobile number, email/mail, or contact details?

Answer true when the message (even with typos or short phrasing) asks for:
- Human help / customer care / support / agent: "I want to talk to a person", "i want to coantact support", "contact support", "customer service please", "call me", "transfer me to an agent"
- Store phone, mobile, email, mail, or contact info: "what is your support number / email / contact page?", "give mail and mobile number of store", "mobil and mail", "phone and email", "email id", "mobile number"
- Complaints about missing support info: "why don't you give a support number?"

Answer false for EVERYTHING else, including:
- Any appliance problem or symptom, even if the customer does not mention a part or model: "refrigerator is not cooling", "dishwasher is grinding", "washer won't drain", "dryer not heating", "ice maker not working", "my oven is broken", "it is leaking"
- Part searches, part numbers, model numbers, brands, appliance names, compatibility or how-to questions
- Order, tracking, return or refund questions (another flow handles those)
- Words like "support" or "contact" used as part names ("support bracket", "drum support", "door contact switch", "hood support control")
- Short answers to the chatbot's part questions, greetings, thanks, or annoyance without asking for support/contact details

Examples:
"Refrigerator is not cooling" -> false
"my fridge stopped working, what part do I need" -> false
"LG dishwasher grinding noise" -> false
"I don't have the model number" -> false
"Hood Support Control" -> false
"contact support" -> true
"i want to coantact support" -> true
"give mail and mobile number of store" -> true
"mobil and mail" -> true
"I need to speak to someone" -> true
"give me your phone number" -> true

Return ONLY valid JSON, no markdown: {{"wants_support": true}} or {{"wants_support": false}}"""
    result = _call_openai(
        prompt,
        model="gpt-4o-mini",
        temperature=0.0,
        session_id=session_id,
        call_type="support_check",
    )
    return isinstance(result, dict) and result.get("wants_support") is True


def support_redirect_reply(
    user_message: str = "",
    *,
    store_name: str = "",
    support_contact: dict | None = None,
    session_id: str | None = None,
) -> str:
    """AI-generated friendly support reply using only the active store's real .env contact info."""
    sc = dict(support_contact or {})
    phone = str(sc.get("phone") or "").strip()
    email = str(sc.get("email") or "").strip()
    url = str(sc.get("url") or "").strip()
    shop_label = (store_name or "our store").strip()

    facts = [f"Store name: {shop_label}"]
    if phone:
        facts.append(f"Phone: {phone}")
    if email:
        facts.append(f"Email: {email}")
    if url:
        facts.append(f"Contact page URL: {url} (a 'Contact Support' button is shown below the message)")

    prompt = (
        f"You are a helpful parts assistant for {shop_label}.\n"
        f"Customer message: \"{user_message}\"\n\n"
        "Verified store support details:\n"
        + "\n".join(f"- {f}" for f in facts)
        + "\n\nRules:\n"
        "- Answer the customer's exact request directly in a warm, concise, human tone.\n"
        "- Use ONLY the verified phone, email, and contact info listed above. Never invent, guess, or alter any phone, email, or URL.\n"
        "- Whenever Phone and/or Email are listed above, include them clearly in your reply (especially if the customer asked for mail, email, mobile, phone, or contact info).\n"
        "- If a Contact page URL is listed, briefly note they can also tap the Contact Support button below.\n"
        "- Invite them to keep asking about parts or troubleshooting anytime.\n"
        "- Plain short text (no markdown headers, no bullet spam; 2-4 short lines max).\n"
        'Return JSON only: {"response": "..."}'
    )
    result = _call_openai(
        prompt,
        model="gpt-4o-mini",
        temperature=0.2,
        session_id=session_id,
        call_type="support_reply",
    )
    text = (result or {}).get("response") if isinstance(result, dict) else ""
    if text and str(text).strip():
        return str(text).strip()

    lines = [f"Of course! Here is how you can reach {shop_label} support:"]
    if phone:
        lines.append(f"Phone: {phone}")
    if email:
        lines.append(f"Email: {email}")
    if url:
        lines.append("You can also tap the button below to open our contact page.")
    lines.append("You're welcome to keep asking me about parts or troubleshooting anytime.")
    return "\n\n".join(lines)



    

# ===========================================================================
# AI FLOW FUNCTIONS
# ===========================================================================


def _call_openai(
    prompt: str,
    model: str = "gpt-4o-mini",
    temperature: float = 0.2,
    *,
    session_id: str | None = None,
    message_id: int | None = None,
    call_type: str = "generic",
) -> dict:
    """Shared OpenAI call with JSON parsing, error resilience, and DB logging."""
    try:
        res = openai_client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=temperature,
        )
        text = res.choices[0].message.content
        # log FIRST, so tokens are saved even if JSON parsing fails below
        log_ai_usage(
            res,
            model=model,
            call_type=call_type,
            prompt=prompt,
            response=text or "",
            session_id=session_id,
            message_id=message_id,
        )
        clean = re.sub(r"```(?:json)?|```", "", text).strip()
        parsed = json.loads(clean)
        return parsed

    except json.JSONDecodeError as exc:
        logger.error(f"OpenAI JSON parse error ({model}): {exc}")
        return {}
    except Exception as exc:
        logger.error(f"OpenAI call failed ({model}): {exc}")
        return {}


def generate_ai_part_testing_guide(
    memory: dict,
    candidate_parts: list[str],
    *,
    session_id: str | None = None,
    message_id: int | None = None,
    model: str = "gpt-4o",
    user_message: str = "",
) -> str:
    """
    Dynamically generates specialized step-by-step diagnostic testing instructions
    for candidate parts using OpenAI / LLM, tailored to the specific appliance, brand, model, and symptoms.
    No hardcoded response strings.
    """
    entities = memory.get("entities") or {}
    brand = (entities.get("brand") or "").strip().title()
    appliance = (entities.get("appliance") or "").strip().lower()
    model_number = (entities.get("model_number") or "").strip().upper()
    symptoms = memory.get("symptoms") or []
    symptom_str = ", ".join(symptoms) if symptoms else "reported malfunction"

    parts_str = ", ".join(candidate_parts) if candidate_parts else "suspected parts"

    prompt = f"""
System: You are an expert master technician for household appliances. Generate clear, practical step-by-step testing instructions to help a home user figure out which candidate part is faulty.

Context:
- Appliance: {brand} {appliance}
- Model Number: {model_number}
- Symptoms: {symptom_str}
- Candidate Faulty Parts: {parts_str}
- Customer's question: "{user_message}"

Format Requirements:
- If the customer's question names a specific part (even one that is not in the candidate list), write the tests for THAT part only and use it in the heading. Otherwise follow the rules below for each candidate part.
- Start with an opening paragraph: "To figure out which part is faulty in your <b>{brand} {appliance}</b> (Model <b>{model_number}</b>), perform these step-by-step diagnostic tests:" If the model number above is empty, leave out the "(Model ...)" words. If the customer named one part, say you will test that part instead of "which part is faulty".
- For EACH part you are testing (the part the customer named, or each candidate part in {candidate_parts} when none is named), create a numbered heading e.g. <h4>1. How to Test the [Part Name]:</h4>
- Provide 2-3 precise diagnostic steps inside an <ul> bullet list for each part (safety/power off, visual inspection, multimeter/mechanical test relevant to that specific part).
- Ending paragraph: "Once you test these components, let me know which part is broken (e.g. <i>\"the heating element is working and control board is not working\"</i>) and I will update your recommendations!"
- Return ONLY clean HTML (no markdown block fences ```html).
"""
    try:
        res = openai_client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0.3,
        )
        text = res.choices[0].message.content or ""
        log_ai_usage(
            res,
            model=model,
            call_type="testing_guide",
            prompt=prompt,
            response=text,
            session_id=session_id,
            message_id=message_id,
        )
        clean = re.sub(r"```(?:html)?|```", "", text).strip()
        if clean:
            return clean
    except Exception as exc:
        logger.error(f"OpenAI call failed in generate_ai_part_testing_guide: {exc}")

    # Clean fallback if API fails
    guide_blocks = []
    for idx, pt in enumerate(candidate_parts, 1):
        guide_blocks.append(
            f"<h4>{idx}. How to Test the {pt.title()}:</h4>"
            f"<ul>"
            f"<li><b>Safety First:</b> Unplug the appliance or turn off the circuit breaker.</li>"
            f"<li><b>Visual Check:</b> Inspect the {pt} for visible wear, cracks, or burnt areas.</li>"
            f"<li><b>Testing:</b> Check connections and measure continuity across terminals.</li>"
            f"</ul>"
        )
    return (
        f"<p>To figure out which part is faulty in your <b>{brand} {appliance}</b> (Model <b>{model_number}</b>), perform these step-by-step diagnostic tests:</p>"
        + "".join(guide_blocks)
        + f"<p>Once you test these components, let me know which part is broken and I will update your recommendations!</p>"
    )


_BRAND_RULE = (
    "BRAND RULE: Never guess or infer the brand from the model number, appliance type or "
    "anything else. A brand exists only if it is in SESSION MEMORY entities or the user "
    "typed it in their message. Otherwise set entities.brand to null and do not mention "
    "any brand in your reply."
)


def _sanitize_ai_brand(result: dict, memory: dict, user_message: str) -> dict:
    """Keep an AI-returned brand only if the user actually gave it (it is in their
    message) or it is already the stored brand. Guessed brands and model-number
    echoes are dropped (set to None so the stored brand, if any, is untouched)."""
    ents = result.get("entities") if isinstance(result, dict) else None
    if not isinstance(ents, dict):
        return result
    b = str(ents.get("brand") or "").strip()
    if not b:
        return result
    known = str((memory.get("entities") or {}).get("brand") or "").strip()
    stated = bool(
        re.search(
            r"(?<![A-Za-z0-9])" + re.escape(b) + r"(?![A-Za-z0-9])",
            user_message or "",
            re.I,
        )
    )
    same_as_known = bool(known) and b.lower() == known.lower()
    looks_like_code = any(c.isdigit() for c in b) and " " not in b
    if looks_like_code or not (stated or same_as_known):
        logger.info(f"Dropped AI-guessed brand '{b}' (not stated by the user).")
        ents["brand"] = None
    return result


_FILLER_OPENERS = re.compile(
    r"^\s*(i understand( that)?|thank you( for [^.,!]*)?|thanks( for [^.,!]*)?|"
    r"let'?s (narrow|figure|look|find|check)[^.!?]*)[,.:!]?\s*",
    re.I,
)


def _shorten_diagnose_response(
    result: dict, memory: dict, max_chars: int = 120
) -> dict:
    """Safety net: while still asking a diagnostic question, keep the reply to one short sentence (never empty)."""
    if not isinstance(result, dict):
        return result
    if result.get("stage") != "diagnose" or not result.get("questions"):
        return result
    if memory.get("followup_after_reco"):
        return result

    original = (result.get("response") or "").strip()
    if not original:
        return result

    text = original
    for _ in range(3):
        new = _FILLER_OPENERS.sub("", text, count=1)
        if new == text:
            break
        text = new.strip()

    # If stripping the filler left almost nothing, keep the original's first sentence instead
    if len(text.split()) < 3:
        text = original

    parts = re.split(r"(?<=[.!?])\s+", text)
    text = parts[0].strip() if parts else text

    if len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0].rstrip(",;:") + "…"

    result["response"] = text
    return result


def _ensure_conversational_reply(
    result: dict,
    question_list_key: str,
    entities: dict,
    user_message: str,
    *,
    session_id: str | None = None,
) -> dict:
    """Ensure every turn with a question card includes a distinct friendly AI sentence above it."""
    if not isinstance(result, dict):
        return result
    items = result.get(question_list_key) or []
    if not items or not isinstance(items[0], dict):
        return result
    q_text = str(items[0].get("question") or "").strip()
    resp = str(result.get("response") or "").strip()
    if resp and resp.lower() != q_text.lower():
        return result

    pts = [str(p).strip() for p in (entities.get("part_type") or []) if str(p).strip()]
    app = str(entities.get("appliance") or "").strip()
    brand = str(entities.get("brand") or "").strip()
    target = ", ".join(pts) or app or "right part"
    fallback = f"I can help you find the {target}. Let's confirm your model details first so we match the exact fit."
    result["response"] = short_reply(
        "Write ONE short, warm, friendly conversational sentence (8-16 words) introducing the next question below. "
        "Do NOT repeat the exact question text, and do NOT treat a part_type as a whole appliance when appliance is null.",
        {
            "user_message": user_message,
            "brand": brand or None,
            "appliance": app or None,
            "part_type": pts or None,
            "next_question": q_text,
        },
        session_id=session_id,
        fallback=fallback,
    )
    return result


def resolve_part_choice(
    held: list,
    new: list,
    user_message: str,
    *,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> list[str]:
    """Customer answered 'keep both or only the new one?'. AI decides EXACTLY which of
    the offered part types they want to keep. Returns names taken only from held+new,
    or [] when unclear or on failure (the caller then falls back to keyword logic)."""
    options = list(dict.fromkeys(list(held or []) + list(new or [])))
    if not options or not (user_message or "").strip():
        return []
    prompt = f"""A customer was asked which part types to keep in their parts search.
Part types already searched (held): {json.dumps(held, ensure_ascii=False)}
Part type just asked about (new): {json.dumps(new, ensure_ascii=False)}
Allowed part types: {json.dumps(options, ensure_ascii=False)}

Customer reply: "{user_message}"

Decide EXACTLY which part types the customer wants to keep.
- "both", "all", "everything", "yes" -> all allowed part types.
- "only the new one", "just X", "switch", "instead" -> only the new part types.
- "keep the old ones", "stay with what I had", "no" -> only the held part types.
- If the reply names some of the part types, even loosely (for example "keep evaporator fan motor and condenser fan motor"), return ONLY the ones named.
- If it names parts to drop ("without the compressor", "not the compressor"), return all allowed part types except those.
- Use ONLY names from the allowed list, spelled exactly as listed.
- If you cannot tell, return an empty list.

Return ONLY JSON: {{"keep": []}}"""
    result = _call_openai(
        prompt,
        model=model,
        temperature=0.0,
        session_id=session_id,
        call_type="part_choice",
    )
    keep = (result or {}).get("keep") or []
    lookup = {str(o).strip().lower(): o for o in options}
    chosen = [
        lookup[str(k).strip().lower()]
        for k in keep
        if isinstance(k, str) and str(k).strip().lower() in lookup
    ]
    return list(dict.fromkeys(chosen))


def short_reply(
    situation: str,
    facts: dict | None = None,
    *,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
    fallback: str = "",
) -> str:
    """One short chat sentence written by AI from the situation + facts only."""
    prompt = f"""You write ONE short chat message for an appliance-parts assistant.

Situation: {situation}
Facts (use only these): {json.dumps(facts or {}, ensure_ascii=False)}

Rules:
- ONE sentence, max 18 words, plain and friendly. No emoji.
- Use only the facts above. Never invent parts, prices, stock, compatibility or links.
- Never start with "I understand", "Thank you for" or "Let's".
- Do not repeat the question the app is about to ask.

Return ONLY JSON: {{"message": ""}}"""
    result = _call_openai(
        prompt,
        model=model,
        temperature=0.3,
        session_id=session_id,
        call_type="short_reply",
    )
    text = str((result or {}).get("message") or "").strip()
    return text or fallback


def context_switch_reply(
    mode: str,
    facts: dict | None = None,
    *,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
    fallback: str = "",
) -> str:
    """Chat message for 'part type requested, then a different part number sent'."""
    prompt = f"""You write ONE chat message for Genuine Replacement Parts, an appliance-parts store assistant.

Situation: the customer was searching for a type of part. Then they sent a part number, which may be a different item.
Mode: {mode}
Facts (use only these): {json.dumps(facts or {}, ensure_ascii=False)}

Mode meanings:
- "ask": say briefly what they were looking for and what they sent now, then ask whether they want to start fresh with the new part number or keep searching for the earlier part type. Buttons "Yes, start fresh" and "No, continue" are shown by the app, so end with a yes/no style question.
- "continue": the customer chose to keep searching for the earlier part type. Confirm that in a few words, then ask for the appliance model number so the right part can be found. If an appliance or brand is in the facts, mention it.

Rules:
- Max 40 words, plain and friendly, no emoji.
- Use only the facts above. Never invent parts, prices, stock, compatibility or links.
- Bold the part type and part number with **double asterisks**.
- Never start with "I understand" or "Thank you for".

Return ONLY JSON: {{"message": ""}}"""
    result = _call_openai(
        prompt,
        model=model,
        temperature=0.3,
        session_id=session_id,
        call_type="context_switch_reply",
    )
    text = str((result or {}).get("message") or "").strip()
    return text or fallback


HOWTO_PROMPT = """You are the repair-help assistant for Genuine Replacement Parts, an online appliance-parts store. The customer asked a how-to question about a hands-on job on an appliance part (install, replace, remove, clean, reset).

Customer message: "<<USER_MESSAGE>>"
Known context (may be unknown): appliance: <<APPLIANCE>>, brand: <<BRAND>>, model number: <<MODEL>>, part: <<PART>>

Rules:
- Answer the question the customer actually asked, first. Never ask for a model number before answering.
- Work out the appliance and the part from the message and the context. If the steps depend on the model, give the general steps and say in one short sentence that exact steps vary by model and the model's manual shows them.
- Start with ONE line of safety that fits THIS job and THIS appliance (for example power off or breaker, water supply, gas, hot parts). Mention only hazards that really apply.
- Then 4-8 short numbered steps, each on its own line like "1. ...". Name a tool only when it is really needed.
- Use general knowledge only. Never invent model-specific details, torque values, part numbers, prices, stock or links.
- Never mention or suggest outside stores, websites or videos.
- If part of the job is dangerous or needs a licensed technician (gas lines, sealed refrigerant system, high-voltage capacitor), say so briefly instead of giving steps for that part.
- Friendly, plain words, under 150 words. Bold the part name once with **double asterisks**.
- Finish with ONE follow-up question with 2-3 short quick-pick options. One option offers to show this part from our store, worded with the part name so it reads as a complete request on its own. Every option must work as a complete customer message on its own (for example "Show me the door gasket"). Never offer options like "Ask another question". Do not include "Other".

Return ONLY valid JSON, no markdown:
{"response": "", "suggestions": [{"question": "", "options": []}]}"""


def generate_howto_answer(
    user_message: str,
    memory: dict,
    extracted: dict | None = None,
    *,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> dict | None:
    """AI-written how-to answer. Returns {"response", "suggestions"} or None on failure."""
    entities = memory.get("entities") or {}
    extracted = extracted or {}
    part = ", ".join(extracted.get("part_type") or entities.get("part_type") or [])
    values = {
        "USER_MESSAGE": user_message,
        "APPLIANCE": extracted.get("appliance") or entities.get("appliance") or "unknown",
        "BRAND": extracted.get("brand") or entities.get("brand") or "unknown",
        "MODEL": entities.get("model_number") or "unknown",
        "PART": part or "unknown",
    }
    prompt = HOWTO_PROMPT
    for key, val in values.items():
        prompt = prompt.replace(f"<<{key}>>", str(val))

    result = _call_openai(
        prompt,
        model=model,
        temperature=0.3,
        session_id=session_id,
        call_type="howto_answer",
    )
    response = str((result or {}).get("response") or "").strip()
    if not response:
        return None

    suggestions = []
    for s in (result.get("suggestions") or [])[:1]:
        q = str((s or {}).get("question") or "").strip()
        opts = [
            str(o).strip()
            for o in ((s or {}).get("options") or [])
            if str(o).strip() and str(o).strip().lower() != "other"
        ][:3]
        if q and len(opts) >= 2:
            suggestions.append({"question": q, "options": opts})
    return {"response": response, "suggestions": suggestions}


HOWTO_DETECT_PROMPT = """You are checking one message sent to an appliance-parts store chatbot.

Customer message: "<<USER_MESSAGE>>"

Decide by meaning: is the customer asking HOW to do, or for steps/instructions/a guide to, a hands-on job on an appliance or one of its parts (install, replace, remove, fit, clean, reset, repair)? Any wording counts ("explain installation of X", "guide me to change X", "steps to fix X").
It is NOT a how-to when they only want to buy or find a part, check fit, learn about an order, or are just greeting or chatting.

Return ONLY valid JSON, no markdown:
{"is_howto": false, "appliance": null, "part_type": []}
"appliance": lowercase appliance type if clearly stated, else null. "part_type": array of part names if stated, else []."""


def detect_howto_ai(
    user_message: str,
    *,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> dict | None:
    """Small standalone how-to check. Returns dict or None on failure."""
    prompt = HOWTO_DETECT_PROMPT.replace("<<USER_MESSAGE>>", str(user_message))
    result = _call_openai(
        prompt,
        model=model,
        temperature=0,
        session_id=session_id,
        call_type="howto_detect",
    )
    if not isinstance(result, dict):
        return None
    return {
        "is_howto": bool(result.get("is_howto")),
        "appliance": result.get("appliance") or None,
        "part_type": result.get("part_type") or [],
    }


def identifier_switch_reply(
    facts: dict | None = None,
    *,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
    fallback: str = "",
) -> str:
    """Chat message asking whether to switch to a newly entered model/part number."""
    prompt = f"""You write ONE chat message for Genuine Replacement Parts, an appliance-parts store assistant.

Situation: the customer was working on one appliance or part. They have just sent a different model or part number that does not match it.
Facts (use only these): {json.dumps(facts or {}, ensure_ascii=False)}

Say in one short sentence what they were working on (held_*) and what they sent now (new_*). Mention appliance and brand only when they are in the facts. Then ask whether they want to start fresh with the new one or keep the current search. Buttons "Yes, start fresh" and "No, keep my current search" are shown by the app, so end with a yes/no style question.

Rules:
- Max 40 words, plain and friendly, no emoji.
- Use only the facts above. Never invent parts, prices, stock, compatibility or links.
- Bold the held and new numbers with **double asterisks**.
- Never start with "I understand" or "Thank you for".

Return ONLY JSON: {{"message": ""}}"""
    result = _call_openai(
        prompt,
        model=model,
        temperature=0.3,
        session_id=session_id,
        call_type="identifier_switch_reply",
    )
    text = str((result or {}).get("message") or "").strip()
    return text or fallback
    

def match_part_request(
    user_message: str,
    entities: dict,
    model_part_types: list,
    *,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> dict:
    """Judge a reply to 'what type of part?' against the part types this model has."""
    prompt = f"""You are checking a customer's reply in an appliance-parts chat.
The assistant just asked what type of part they need.

Customer's appliance: {json.dumps({k: entities.get(k) for k in ("brand", "appliance", "model_number")})}
Part types that exist for this exact model in our catalog (JSON): {json.dumps(model_part_types, ensure_ascii=False)}
Customer reply: "{user_message}"

Decide "kind":
- "match": the reply names one of the part types above (typos, plurals and different wording are fine). Set "part_type" to that type exactly as written in the list.
- "not_found": the reply is a word or phrase that names a part, tool or item that is NOT in the list. A misspelled, unusual or unfamiliar word that could be the name of an item counts as "not_found", never "unclear".
- "unclear": ONLY when the reply clearly names nothing at all (for example "other", "not sure", "I don't know", "skip", a greeting, or a question).
Return ONLY JSON, no markdown:
{{"kind": "unclear", "part_type": ""}}"""
    result = _call_openai(
        prompt,
        model=model,
        temperature=0.0,
        session_id=session_id,
        call_type="part_request_match",
    )
    kind = str((result or {}).get("kind") or "unclear").strip().lower()
    if kind not in ("match", "not_found", "unclear"):
        kind = "unclear"
    return {
        "kind": kind,
        "part_type": str((result or {}).get("part_type") or "").strip(),
    }


def disambiguate_model_or_part(
    code: str,
    user_message: str,
    memory: dict | None = None,
    *,
    model_title: str = "",
    part_title: str = "",
    awaiting_clarification: bool = False,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> dict:
    """When one SKU exists in catalog as BOTH a Model and a Part, decide from the user query
    whether they mean 'model', 'part', or if we should ask them in a friendly way."""
    ents = (memory or {}).get("entities") or {}
    if awaiting_clarification:
        prompt = f"""The catalog has the code "{code}" listed as BOTH:
- A Model: "{model_title or code}" (for finding replacement parts that fit this model)
- A Part/Product: "{part_title or code}" (the item/part itself for purchase)

We just asked the customer whether they are looking for part "{code}" to buy or if "{code}" is their model number.
Customer reply: "{user_message}"

Decide "decision":
- "part": customer indicates it is the part/product they want to buy, view, or check ("part", "buy", "order", "the part itself", etc.).
- "model": customer indicates "{code}" is their model number / they want parts for model "{code}" ("model", "my model", "parts for it", etc.).
- "unrelated": customer moved on to an unrelated question or didn't answer this choice at all.

Return ONLY JSON:
{{"decision": "part"}}"""
    else:
        prompt = f"""The code "{code}" exists in our catalog as BOTH:
- A Model: "{model_title or code}" (owner has this unit and wants compatible replacement parts for it)
- A Part/Product: "{part_title or code}" (customer wants to look up / buy this specific part/SKU itself)

Conversation context: {json.dumps({k: ents.get(k) for k in ("brand", "appliance", "model_number", "part_number")})}
Customer message: "{user_message}"

Decide "decision":
- "model": user clearly treats "{code}" as their MODEL number (e.g. "I have this model {code}", "model {code}", "parts for {code}", "need a cable for {code}", "my unit is {code}").
- "part": user clearly treats "{code}" as a PART / item to look up or buy (e.g. "want this part {code}", "give result for this part {code}", "part {code}", "I want to buy {code}", "buy {code}", "price of {code}", "looking for part {code}").
- "ask": user sent just the bare code ("{code}") or neutral phrasing ("check {code}", "find {code}", "{code} please") where either meaning is plausible.

When "decision" is "ask":
- Write a warm, concise, friendly 1-sentence "question" (no emoji, **bold** around {code}) asking whether they want to buy/view part **{code}** or if **{code}** is their model number so you can find parts for it.
- Provide two short clear button labels: "part_option" (e.g. "Buy part {code}") and "model_option" (e.g. "It's my model ({code})").

Return ONLY JSON:
{{"decision": "ask", "question": "", "part_option": "Buy part {code}", "model_option": "{code} is my model"}}"""

    result = _call_openai(
        prompt,
        model=model,
        temperature=0.2 if not awaiting_clarification else 0.0,
        session_id=session_id,
        call_type="disambiguate_model_or_part",
    )
    valid = ("part", "model", "unrelated") if awaiting_clarification else ("part", "model", "ask")
    decision = str((result or {}).get("decision") or valid[-1]).strip().lower()
    if decision not in valid:
        decision = valid[-1]
    return {
        "decision": decision,
        "question": str((result or {}).get("question") or "").strip()
        or f"**{code}** matches both a model and a part in our catalog — are you looking to buy **{code}** as a part, or is **{code}** your model number?",
        "part_option": str((result or {}).get("part_option") or "").strip() or f"Buy part {code}",
        "model_option": str((result or {}).get("model_option") or "").strip() or f"{code} is my model",
    }


def generate_store_starter_queries(
    snapshot: dict | None,
    *,
    avoid_queries: list[str] | None = None,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> dict:
    """Generate 3 unique, simple, store-specific welcome queries (troubleshooting,
    compatibility check, product search) plus real model/part examples strictly
    grounded in what this store's Shopify catalog actually sells."""
    import random

    snap = snapshot or {}
    models = list(snap.get("models") or [])
    parts = list(snap.get("parts") or [])
    compat_pairs = list(snap.get("compat_pairs") or [])
    appliances = list(snap.get("appliances") or [])
    part_types = list(snap.get("part_types") or [])
    single_brand = str(snap.get("single_brand") or "").strip()
    brand_label = str(snap.get("brand_label") or single_brand.title() or "").strip()
    store_name = str(snap.get("store_name") or "").strip()

    if not models and not parts:
        return {
            "queries": [
                "Dishwasher is grinding",
                "Refrigerator is not cooling",
                "Parts for LG LFX25961SB",
            ],
            "sample_model": "LFX25961SB",
            "sample_part": "EBR60070706",
            "brand": brand_label,
        }

    picked_models = random.sample(models, min(len(models), 6)) if models else []
    picked_parts = random.sample(parts, min(len(parts), 6)) if parts else []
    picked_pairs = random.sample(compat_pairs, min(len(compat_pairs), 4)) if compat_pairs else []

    sample_model = (picked_models[0]["sku"] if picked_models else "") or (
        picked_pairs[0]["model_sku"] if picked_pairs else "MODEL123"
    )
    sample_part = (picked_parts[0]["sku"] if picked_parts else "") or (
        picked_pairs[0]["part_sku"] if picked_pairs else "PART123"
    )

    # Catalog-grounded fallback if the OpenAI call fails
    b_prefix = f"{brand_label} " if brand_label else ""
    cat_hint = (
        appliances[0]
        if appliances
        else ("laptop" if "lenovo" in (single_brand or store_name).lower() else "device")
    )
    fallback_troubleshoot = f"{b_prefix}{cat_hint.lower()} not working".strip()
    if picked_pairs:
        pr = picked_pairs[0]
        fallback_compat = f"Does {pr['part_sku']} fit {pr['model_sku']}?"
    else:
        fallback_compat = f"Does {sample_part} fit {sample_model}?"
    fallback_search = f"Parts for {b_prefix}{sample_model}".strip()
    fallback_queries = [fallback_troubleshoot, fallback_compat, fallback_search]

    facts = {
        "store_name": store_name,
        "single_brand": single_brand or None,
        "brand_label": brand_label or None,
        "product_categories_sold": appliances,
        "part_categories_sold": part_types,
        "sample_models": [
            {"sku": m["sku"], "title": m["title"], "category": m["appliance"]}
            for m in picked_models
        ],
        "sample_parts": [
            {"sku": p["sku"], "title": p["title"], "type": p["part_type"]}
            for p in picked_parts
        ],
        "verified_compatible_pairs": picked_pairs,
        "avoid_repeating": list(avoid_queries or [])[-12:],
    }

    prompt = f"""Generate 3 short, unique, customer-friendly starter search queries for an ecommerce parts chatbot's "TRY ASKING" chips.

STORE CATALOG FACTS (use ONLY items, categories, brands, and SKUs consistent with what this store sells):
{json.dumps(facts, ensure_ascii=False)}

REQUIREMENTS:
1. STRICT STORE SCOPE:
   - Everything MUST match what this specific store sells (check store_name, single_brand, product_categories_sold, sample_models, sample_parts).
   - If this store sells Sony or Lenovo electronics/computers/AV gear, NEVER suggest kitchen/laundry appliances (never dishwasher, refrigerator, washer, dryer, oven, microwave).
   - If single_brand is set (e.g. "sony" or "lenovo"), NEVER name another brand (no LG, Samsung, Whirlpool, GE).
2. GENERATE EXACTLY 3 UNIQUE, SIMPLE QUERIES (4 to 8 words each, plain everyday wording):
   - Query 1 (Troubleshooting): a realistic everyday symptom for a device/category this store actually sells (e.g. if laptops/PCs: "ThinkPad won't power on" or "Laptop fan is making loud noise"; if Sony TV/audio/players: "Sony TV has no picture" or "CD player disc won't spin").
   - Query 2 (Compatibility check): a simple fit check using an exact part_sku and exact model_sku from verified_compatible_pairs (or sample_parts + sample_models if pairs is empty), varying phrasing like "Does <part_sku> fit <model_sku>?", "Will <part_sku> work with <model_sku>?", "Is <part_sku> compatible with <model_sku>?".
   - Query 3 (Product search): a simple part search for an exact model_sku (or part/category + model_sku) from sample_models/sample_parts, e.g. "Parts for <model_sku>", "<part_type> for <model_sku>", "Find replacement parts for <model_sku>".
3. UNIQUENESS: Do NOT repeat or closely paraphrase any query in avoid_repeating. Vary the picked SKUs, categories, and wording each time.
4. Also choose "sample_model" (an exact sku from sample_models) and "sample_part" (an exact sku from sample_parts, different from sample_model if possible).

Return ONLY valid JSON:
{{"queries": ["...", "...", "..."], "sample_model": "", "sample_part": ""}}"""

    try:
        res = _call_openai(
            prompt,
            model=model,
            temperature=0.85,
            session_id=session_id,
            call_type="welcome_starters",
        )
        raw_q = [str(x).strip() for x in ((res or {}).get("queries") or []) if str(x).strip()]
        # Deduplicate while preserving order
        queries: list[str] = []
        seen_q: set[str] = set()
        for q in raw_q:
            if q.lower() not in seen_q:
                seen_q.add(q.lower())
                queries.append(q)
            if len(queries) == 3:
                break
        if len(queries) < 3:
            for fq in fallback_queries:
                if fq.lower() not in seen_q:
                    queries.append(fq)
                    seen_q.add(fq.lower())
                if len(queries) == 3:
                    break
        valid_models = {m["sku"] for m in models}
        valid_parts = {p["sku"] for p in parts}
        sm = str((res or {}).get("sample_model") or "").strip()
        sp = str((res or {}).get("sample_part") or "").strip()
        if sm not in valid_models:
            sm = sample_model
        if sp not in valid_parts:
            sp = sample_part
        return {
            "queries": queries[:3],
            "sample_model": sm or sample_model,
            "sample_part": sp or sample_part,
            "brand": brand_label,
        }
    except Exception as exc:
        logger.warning(f"generate_store_starter_queries failed: {exc}")
        return {
            "queries": fallback_queries,
            "sample_model": sample_model,
            "sample_part": sample_part,
            "brand": brand_label,
        }


def out_of_scope_store_reply(
    user_message: str,
    *,
    store_name: str,
    store_brand: str,
    requested_brand: str = "",
    requested_appliance: str = "",
    snapshot: dict | None = None,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> dict:
    """Friendly store-specific reply when user asks for an unsupported brand or product type,
    highlighting 2-3 dynamic parts/categories actually sold by this store."""
    import random

    snap = snapshot or {}
    raw_part_types = [
        str(x).strip()
        for x in (snap.get("part_types") or [])
        if str(x).strip() and str(x).strip().lower() not in ("part", "parts", "other", "nla")
    ]
    raw_parts = [
        str(p.get("title") or "").strip()
        for p in (snap.get("parts") or [])
        if str(p.get("title") or "").strip()
    ]
    raw_apps = [
        str(x).strip()
        for x in ((snap.get("collections") or []) + (snap.get("appliances") or []))
        if str(x).strip() and str(x).strip().lower() not in ("part", "other")
    ]
    raw_models = [
        {"sku": m["sku"], "title": m["title"]}
        for m in (snap.get("models") or [])
        if m.get("sku")
    ]

    picked_types = random.sample(raw_part_types, min(len(raw_part_types), 4)) if raw_part_types else []
    picked_parts = random.sample(raw_parts, min(len(raw_parts), 4)) if raw_parts else []
    picked_apps = random.sample(raw_apps, min(len(raw_apps), 3)) if raw_apps else []
    picked_models = random.sample(raw_models, min(len(raw_models), 2)) if raw_models else []

    brand_display = store_brand.title() if store_brand else (store_name or "our store")
    store_label = store_name or brand_display
    dynamic_parts = picked_types or picked_parts[:3]

    facts = {
        "store_name": store_label,
        "store_brand": store_brand.title() if store_brand else "",
        "requested_brand": requested_brand.title() if requested_brand else "",
        "requested_appliance": requested_appliance,
        "customer_message": user_message,
        "dynamic_store_part_types": picked_types,
        "dynamic_store_sample_parts": picked_parts[:3],
        "dynamic_store_categories": picked_apps,
        "sample_models": picked_models,
    }

    prompt = f"""You are a friendly, helpful shopping assistant for "{store_label}".
The customer asked for something this store does not carry (either another brand or a product/appliance type not sold here).

STORE CATALOG FACTS (use ONLY items actually sold by this store):
{json.dumps(facts, ensure_ascii=False)}

TASK:
1. Write a warm, polite, conversational "message" (2 to 3 short sentences, no emoji, **bold** around store/brand/part names):
   - Clearly let them know that {f"we don't carry **{requested_brand.title()}** products here at **{store_label}** (we focus on **{brand_display}** items)" if requested_brand else f"**{requested_appliance}** isn't available at **{store_label}**"}.
   - Friendly redirect to boost store engagement: invite them to check parts we DO sell right here, naming **2 or 3 specific part categories/items** dynamically from `dynamic_store_part_types`, `dynamic_store_sample_parts`, or `dynamic_store_categories` (if none are populated, invite them to share their `{brand_display}` model number or part name).
2. Provide 2 to 3 short clickable quick-action "options" (clean search prompts/part names strictly grounded in `dynamic_store_part_types` / `dynamic_store_categories` / `sample_models`, e.g., `"Parts for <sample_model_sku>"` or a real part type name) so the user can explore right away.

Return ONLY valid JSON:
{{"message": "", "question": "", "options": []}}"""

    parts_txt = ", ".join(dynamic_parts[:3]) if dynamic_parts else f"{brand_display} replacement parts"
    if requested_brand and requested_appliance:
        fallback_msg = (
            f"We specialize in **{brand_display}** parts here at **{store_label}**, "
            f"so **{requested_brand.title()} {requested_appliance}** isn't available in our catalog. "
            f"Feel free to check our other parts like **{parts_txt}**, or share a **{brand_display}** model number!"
        )
    elif requested_brand:
        fallback_msg = (
            f"We only carry **{brand_display}** items here at **{store_label}**, "
            f"so we don't have **{requested_brand.title()}** parts. "
            f"You can check our in-store options like **{parts_txt}**, or send a **{brand_display}** model number!"
        )
    else:
        fallback_msg = (
            f"**{requested_appliance.title()}** isn't available at **{store_label}**. "
            f"You can check other parts we carry like **{parts_txt}**, or share a model number from our store!"
        )

    fallback_opts: list[str] = []
    if picked_models:
        fallback_opts.append(f"Parts for {picked_models[0]['sku']}")
    for pt in picked_types[:2]:
        if pt not in fallback_opts:
            fallback_opts.append(pt)
    if not fallback_opts and picked_apps:
        fallback_opts.extend(picked_apps[:2])

    try:
        res = _call_openai(
            prompt,
            model=model,
            temperature=0.65,
            session_id=session_id,
            call_type="out_of_scope_store_reply",
        )
        msg = str((res or {}).get("message") or "").strip() or fallback_msg
        q = str((res or {}).get("question") or "").strip() or "Explore what's available in our store:"
        opts = [
            str(o).strip()
            for o in ((res or {}).get("options") or [])
            if str(o).strip()
        ][:3]
        if not opts:
            opts = fallback_opts[:3]
        return {"message": msg, "question": q, "options": opts}
    except Exception as exc:
        logger.warning(f"out_of_scope_store_reply failed: {exc}")
        return {
            "message": fallback_msg,
            "question": "Explore what's available in our store:",
            "options": fallback_opts[:3],
        }


def plan_store_category_search(
    user_message: str,
    requested_category: str,
    *,
    store_name: str,
    store_collections: list[str] | None = None,
    snapshot_categories: list[str] | None = None,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> dict:
    """Use AI to understand the category the user asked for, match against the
    store's real Shopify collections/categories, and propose title search terms."""
    req = str(requested_category or "").strip()
    collections = [str(c).strip() for c in (store_collections or []) if str(c).strip()]
    extra_cats = [str(c).strip() for c in (snapshot_categories or []) if str(c).strip()]
    fallback = {
        "normalized_category": req.lower(),
        "direct_match": False,
        "search_terms": [req] if req else [],
    }
    if not req:
        return fallback

    prompt = f"""You analyze whether an online store sells products/parts for a category mentioned by a shopper.

Store name: {store_name or "Shopify Store"}
Store Shopify collections: {json.dumps(collections, ensure_ascii=False)}
Other catalog category hints: {json.dumps(extra_cats[:15], ensure_ascii=False)}

Shopper message: "{user_message}"
Detected appliance / product category: "{req}"

Tasks:
1. Understand what product/appliance the shopper means (e.g. "washer" in a repair context means a clothes washing machine; "fridge" means refrigerator; "notebook" means laptop).
2. Set "direct_match" to true ONLY if one of the Store Shopify collections or category hints clearly covers that exact product type (e.g. shopper asks for "television" and collection is "TV & Home Theater", or "notebook" and collection is "Laptop Parts"). If none clearly cover it, set "direct_match" to false.
3. Provide 2 to 4 short Shopify product-title search keywords in "search_terms" (always including "{req}" plus its standard full/common name, e.g. ["washer", "washing machine"] or ["fridge", "refrigerator"]).

Return ONLY valid JSON:
{{"normalized_category": "...", "direct_match": false, "search_terms": []}}"""

    try:
        res = _call_openai(
            prompt,
            model=model,
            temperature=0.0,
            session_id=session_id,
            call_type="category_check",
        )
        terms = [
            str(t).strip()
            for t in ((res or {}).get("search_terms") or [])
            if str(t).strip()
        ]
        if req and req.lower() not in {t.lower() for t in terms}:
            terms.insert(0, req)
        return {
            "normalized_category": str((res or {}).get("normalized_category") or req).strip().lower(),
            "direct_match": bool((res or {}).get("direct_match")),
            "search_terms": terms[:4] if terms else [req],
        }
    except Exception as exc:
        logger.warning(f"plan_store_category_search failed: {exc}")
        return fallback


def verify_store_category_match(
    user_message: str,
    requested_category: str,
    *,
    store_name: str,
    store_collections: list[str] | None = None,
    matched_products: list[dict] | None = None,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> str:
    """Use AI to inspect Shopify backend product titles returned for `search_terms`
    and classify how this store carries `requested_category`:
      - 'appliance': store actually sells that appliance/device (or appliance-specific parts)
      - 'part_only': store does NOT sell that appliance, but sells mechanical/component parts by that name (e.g. 'Sony WASHER 3MM' on an electronics store)
      - 'not_sold' : store carries neither, or the user's symptoms describe an unsupported appliance
    """
    products = matched_products or []
    if not products:
        return "not_sold"

    sample_hits = [
        {"title": p.get("title") or "", "product_type": p.get("product_type") or ""}
        for p in products[:12]
        if p.get("title")
    ]
    if not sample_hits:
        return "not_sold"

    prompt = f"""You are classifying how a Shopify store relates to a category word mentioned by a shopper, using the store's real backend search results.

Store name: {store_name or "Shopify Store"}
Store Shopify collections: {json.dumps(store_collections or [], ensure_ascii=False)}
Shopper message: "{user_message}"
Detected category word: "{requested_category}"

Products returned by searching this store's Shopify catalog (trust product titles over generic product_type labels):
{json.dumps(sample_hits, ensure_ascii=False)}

Choose ONE "role":
- "appliance": One or more returned titles confirm the store genuinely sells that appliance/device itself or parts made for that appliance (e.g. "Front Load Washer", "Washing Machine Drain Pump", "Laundry Dryer Element").
- "part_only": The store's collections and returned titles show it does NOT sell that whole appliance, and instead "{requested_category}" in this store is a component/part name (for example: an electronics/TV/audio store returning "WASHER 3MM DIAMETER", "WASHER NYLON", "WASHER (STEEL)"), AND the shopper did NOT report a whole-appliance symptom like leaking water, not draining, or not spinning.
- "not_sold": Returned hits do not serve what the user asked for, OR the user clearly described a whole-appliance problem (such as "washer not draining", "washer leaking water", "dryer not heating") for an appliance this store clearly does not sell.

Return ONLY valid JSON:
{{"role": "appliance | part_only | not_sold", "reason": "short 1-line reason"}}"""

    try:
        res = _call_openai(
            prompt,
            model=model,
            temperature=0.0,
            session_id=session_id,
            call_type="category_check",
        )
        role = str((res or {}).get("role") or "").strip().lower()
        if role not in ("appliance", "part_only", "not_sold"):
            role = "appliance"
        logger.info(
            f"verify_store_category_match store='{store_name}' req='{requested_category}' "
            f"hits={len(sample_hits)} -> role={role} ({(res or {}).get('reason', '')})"
        )
        return role
    except Exception as exc:
        logger.warning(f"verify_store_category_match failed: {exc}")
        return "appliance"  # fail open on transient AI error


def verify_suggested_models_match_query(
    candidates: list[dict],
    *,
    user_message: str = "",
    appliance: str = "",
    part_types: list[str] | None = None,
    brand: str = "",
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> list[str]:
    """Keep only candidate sample models whose title, category, and linked parts truly match the user's query."""
    if not candidates:
        return []

    by_norm: dict[str, dict] = {}
    compact: list[dict] = []
    for c in candidates[:8]:
        sku = str(c.get("sku") or "").strip()
        if not sku:
            continue
        norm = re.sub(r"[^A-Za-z0-9]", "", sku).upper()
        if not norm or norm in by_norm:
            continue
        by_norm[norm] = c
        compact.append(
            {
                "sku": sku,
                "title": str(c.get("title") or "")[:140],
                "category": str(c.get("subcate") or ""),
                "matched_parts": [str(p)[:100] for p in (c.get("matched_parts") or [])[:4]],
            }
        )

    if not compact:
        return []

    req_pts = [str(p).strip() for p in (part_types or []) if str(p).strip()]
    prompt = f"""You are validating suggested appliance/device model numbers before showing them as quick-pick buttons to a shopper.

CUSTOMER QUERY: "{user_message}"
KNOWN ENTITIES:
- brand: {brand or "unknown"}
- appliance/device: {appliance or "unknown"}
- requested part_types: {json.dumps(req_pts)}

CANDIDATE MODELS IN STORE CATALOG:
{json.dumps(compact, indent=2)}

TASK:
Decide which candidate model SKUs genuinely match what the customer actually asked for (at most 3).

STRICT REJECTION RULES:
1. Check BOTH the model's `title` / `category` AND its `matched_parts`.
2. Pay close attention to CUSTOMER QUERY phrasing: phrases like "problem in washer", "washer problem", "washer issue", or "washer won't start" mean a whole washing-machine appliance unless the customer explicitly asks for a mechanical fastener/spacer washer (for example "3mm washer", "0.5mm washer", "nylon washer", "flat washer", "spacer", "shim", or a hardware part SKU). REJECT TV, projector, Blu-ray player, camera, audio, or printer models whose only match is a small mechanical hardware/shim washer (such as "12EA=1PC WASHER (T 0.5)", "WASHER, 3MM", or "WASHER (STEEL)").
3. If `appliance/device` is known, REJECT models belonging to a different appliance/device type.
4. If `requested part_types` is non-empty, REJECT models whose `matched_parts` are empty or unrelated to what the customer meant.
5. Never invent SKUs. If NO candidate truly matches what the customer meant, return `approved_skus: []` so the shopper is simply asked to enter or scan their own model number.

Return ONLY valid JSON:
{{"approved_skus": ["SKU1"], "reason": "short 1-line reason"}}"""

    try:
        res = _call_openai(
            prompt,
            model=model,
            temperature=0.0,
            session_id=session_id,
            call_type="sample_model_verify",
        )
        raw_skus = (res or {}).get("approved_skus") or []
        approved: list[str] = []
        seen: set[str] = set()
        for raw in raw_skus:
            norm = re.sub(r"[^A-Za-z0-9]", "", str(raw or "")).upper()
            if norm in by_norm and norm not in seen:
                seen.add(norm)
                approved.append(str(by_norm[norm]["sku"]).strip())
            if len(approved) >= 3:
                break
        logger.info(
            f"verify_suggested_models_match_query q={user_message!r} app={appliance!r} pts={req_pts!r} "
            f"candidates={[c['sku'] for c in compact]} -> approved={approved} ({(res or {}).get('reason', '')})"
        )
        return approved
    except Exception as exc:
        logger.warning(f"verify_suggested_models_match_query failed: {exc}")
        return []


def unverified_model_reply(
    code: str,
    *,
    store_name: str,
    store_brand: str = "",
    appliance: str = "",
    symptom: str = "",
    user_message: str = "",
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> dict:
    """Write a warm, friendly AI reply when a user enters a model number that
    does not exist in the active store's catalog (possible typo / wrong store)."""
    store_label = store_name or (store_brand.title() if store_brand else "our store")
    facts = {
        "entered_model": code,
        "store_name": store_label,
        "store_brand": store_brand.title() if store_brand else "",
        "appliance": appliance,
        "symptom": symptom,
        "customer_message": user_message,
    }
    prompt = f"""You are a friendly, helpful parts assistant for "{store_label}".
The customer typed the model number "{code}", and we checked our live catalog and could NOT find it in "{store_label}".

FACTS:
{json.dumps(facts, ensure_ascii=False)}

TASK:
Write a warm, natural, polite 2-sentence "message" (and a short "question") that:
- Clearly lets them know **{code}** wasn't found in **{store_label}**'s catalog — it may have a small typo / been entered wrong, or may not be a model we carry here.
- Kindly invites them to double-check the model number and re-enter it, tap **Scan** to photograph the label, or continue without a model number.
- Bold **{code}** and **{store_label}** using **double asterisks**.
- Keep a warm, encouraging tone. No emoji, no bullet lists, no technical jargon.

Return ONLY valid JSON:
{{"message": "", "question": "How would you like to proceed?"}}"""

    fallback_msg = (
        f"I couldn't find model **{code}** in **{store_label}**'s catalog — it may have been entered with a typo or isn't listed in our store. "
        "Please double-check the label and type it again, tap **Scan**, or continue without a model number."
    )
    try:
        res = _call_openai(
            prompt,
            model=model,
            temperature=0.6,
            session_id=session_id,
            call_type="unverified_model_reply",
        )
        msg = str((res or {}).get("message") or "").strip() or fallback_msg
        q = str((res or {}).get("question") or "").strip() or "How would you like to proceed?"
        return {"message": msg, "question": q}
    except Exception as exc:
        logger.warning(f"unverified_model_reply failed: {exc}")
        return {"message": fallback_msg, "question": "How would you like to proceed?"}


def compatibility_reply(
    user_message: str,
    outcome: str,
    facts: dict,
    *,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
    fallback: str = "",
) -> str:
    """Write a natural, grounded compatibility response from verified catalog facts."""
    prompt = f"""You are a helpful appliance-parts assistant for Genuine Replacement Parts.
Write a clear, natural reply to the customer's compatibility question using ONLY the verified catalog facts below.

Customer question: "{user_message}"
Compatibility outcome: "{outcome}"
Verified catalog facts:
{json.dumps(facts, ensure_ascii=False)}

Rules:
- Use ONLY the facts provided above. Never invent part numbers, model numbers, prices, stock, or compatibility.
- Keep it concise (1 to 3 short sentences), warm, and direct. No emoji, no bullet lists.
- Bold part numbers and model numbers with **double asterisks**.
- Never start with "I understand", "Thank you for", or "Based on".
- By outcome:
  * "compatible": Clearly confirm YES, the part(s) are compatible with the model (use part_title/part_number or shown_parts and model_number from facts). If brand_note is non-empty, include that cross-brand note naturally.
  * "not_compatible": Clearly say NO, the part is not compatible with that model (not in its compatible parts list). Mention if part_found is false (ask them to double-check the part number) or include brand_note if present. Let them know you've cleared that part and ask which part name or correct part number they need for the model.
  * "unknown": Clearly say you couldn't verify compatibility between that part and model in our catalog, so you wouldn't recommend ordering it without confirming. Include brand_note if present, and invite them to share the part name or correct part number for the model.
  * "need_part": Acknowledge the model already provided in facts (model_number, plus model_brand/model_appliance if non-empty) in a friendly, natural way, and ask only for the part number or part name they want to check for compatibility. Do NOT ask for the model number again.
  * "need_model": Acknowledge the part already provided (part_number / part_title / part_vendor, or shown_parts) in a friendly way, and ask only for their appliance model number (or invite them to tap Scan) so you can verify compatibility. Do NOT ask for the part again.
  * "part_not_found": Say you couldn't find that part number in our catalog and ask them to double-check the part number or share their model number.
  * "unverified_code": Say you checked for the code in facts (code) in our catalog and couldn't confirm yet whether it's an appliance model number or a part number; politely ask them to share their appliance model number (if code is a part) or the part number/name (if code is a model) so you can verify compatibility.
  * "need_part_or_model": Check facts — if model_number is present, ask only for the part number or part name; if part_number is present, ask only for the model number; if neither is present, warmly ask for both the part number (or part name) and their appliance model number (or suggest tapping Scan) so you can check compatibility. Write a fresh, natural sentence rather than repeating canned phrasing.

Return ONLY JSON: {{"message": ""}}"""
    result = _call_openai(
        prompt,
        model=model,
        temperature=0.45,
        session_id=session_id,
        call_type="compatibility_reply",
    )
    text = str((result or {}).get("message") or "").strip()
    return text or fallback


def compose_search_reply(
    facts: dict, *, session_id: str | None = None, model: str = "gpt-4o-mini"
) -> str:
    part = facts.get("part_wanted") or "this part"
    mdl = facts.get("model_number") or ""
    outcome = str(facts.get("outcome") or "").strip()
    found_parts = facts.get("parts_found_in_catalog") or []
    ai_only_parts = facts.get("parts_ai_suggested_only") or []
    missing_parts = facts.get("parts_not_found") or []

    if outcome == "products_found":
        outcome_rules = (
            f"- products_found: Say clearly that the matching {part} "
            + (f"for model {mdl} " if mdl else "")
            + "are shown below (grounded in shown_parts). NEVER say those found parts are missing, unavailable, or not sold separately."
        )
    elif outcome == "partial_products_found":
        found_txt = ", ".join(found_parts) or "the matching parts"
        missing_txt = ", ".join(missing_parts)
        ai_txt = ", ".join(ai_only_parts)
        outcome_rules = (
            "- partial_products_found: Inspect parts_found_in_catalog, parts_ai_suggested_only, parts_not_found, and shown_parts carefully.\n"
            f"  * Clearly state that matching {found_txt} "
            + (f"for model {mdl} " if mdl else "")
            + "are shown below.\n"
            + (
                f"  * Also mention that possible unconfirmed matches are shown below for: {ai_txt}.\n"
                if ai_txt
                else ""
            )
            + (
                f"  * Clearly tell the customer we found NO matching results for: {missing_txt}"
                + (f" on model {mdl}." if mdl else ".")
                + " NEVER claim the missing part(s) are shown below."
                if missing_txt
                else ""
            )
        )
    elif outcome == "partial_web_leads":
        ai_txt = ", ".join(ai_only_parts) or part
        missing_txt = ", ".join(missing_parts)
        outcome_rules = (
            "- partial_web_leads: Inspect parts_ai_suggested_only, parts_not_found, and shown_parts.\n"
            f"  * Say we have no exact catalog match, but possible matches for {ai_txt} are shown below to check against their model before ordering.\n"
            + (
                f"  * Clearly tell the customer we found NO results for: {missing_txt}"
                + (f" on model {mdl}." if mdl else ".")
                if missing_txt
                else ""
            )
        )
    elif outcome == "web_leads_only":
        outcome_rules = (
            "- web_leads_only: Say we have no exact match in our catalog, "
            "but possible matches are below to check against their model before ordering."
        )
    elif outcome == "other_model_parts_found":
        excl = ", ".join(facts.get("excluded_parts") or [])
        avail_types = ", ".join(facts.get("available_part_types") or [])
        outcome_rules = (
            f"- other_model_parts_found: Tell the customer clearly that here are the other compatible parts "
            + (f"in our catalog for model {mdl} " if mdl else "in our catalog ")
            + (f"(such as {avail_types}) " if avail_types else "")
            + (f"instead of {excl}, " if excl else "")
            + "shown below. Ground everything strictly in shown_parts."
        )
    elif outcome == "no_other_model_parts":
        excl = ", ".join(facts.get("excluded_parts") or [])
        outcome_rules = (
            f"- no_other_model_parts: Tell the customer clearly that there are no other compatible parts "
            + (f"besides {excl} " if excl else "")
            + (f"in our catalog for model {mdl}." if mdl else "in our catalog.")
            + " Do not suggest nonexistent parts or ask for the model number."
        )
    else:
        outcome_rules = f"""- nothing_found:
  * model_number was given and model_exists_in_catalog is false (this rule comes first and beats every rule below, including support_contact): write the reply yourself in your own words. Say that model {mdl} does not appear to exist in our catalog, so it may have been mistyped or is not a valid model number, and ask them to check the model tag or tap Scan. NEVER mention support, a phone number or an email here.
  * support_contact is not empty (second failed search): say {part} is not sold separately for model {mdl}, and that our support team can help. From support_contact include only the phone number and email.
  * times_nothing_found is 1 (first failed search): NEVER mention support, a support team, a phone number or an email. Use the rules below only. Never invent contact details; the only contact details allowed are the ones inside support_contact.
  * times_nothing_found >= 2 and support_contact is empty (support already given): do NOT repeat the earlier sentence. Say in new words that nothing changed, and offer one different step: send a part number, or pick one of the other parts listed.
  * same_reply_as_before is true: your wording must differ clearly from previous_reply.
  * otherwise, if model_found_in_catalog is true: say model {mdl} has no separate {part}.
  * model_found_in_catalog is false and model_number was given: say we could not find that model; suggest checking the tag or tapping Scan.
  * part_number was given and not found: say we could not find that part number; suggest checking it or sharing the model number."""

    word_limit = 35 if (outcome in ("partial_products_found", "partial_web_leads") or facts.get("support_contact")) else 25
    prompt = f"""You write a short chat reply for a friendly appliance-parts assistant, right after a parts search.

FACTS (use only these; never invent parts, part numbers, prices, stock or compatibility):
{json.dumps(facts, ensure_ascii=False)}

GOAL: the customer instantly understands which requested part(s) were found vs not found and knows what to do next. Keep it SHORT.

STYLE
- Maximum {word_limit} words. One or two short sentences. Everyday words, no jargon, no emoji, no lists.
- No filler such as "Unfortunately", "I understand", "Thank you", "I re-checked", "it seems".
- Do not guess WHY something is missing. Never say it may be part of an assembly.
- Only <b></b> is allowed, around the part and the model.
- Never copy previous_reply. If the result is the same, say it in fewer, different words.

NEXT STEP (end with one only when appropriate, written as an offer, not a question)
- If other_parts_for_model is not empty AND (parts_not_found is not empty OR outcome is in ["nothing_found", "partial_products_found", "partial_web_leads", "web_leads_only"]): end with a short line telling them they can check other parts for this model (example: "You can check other parts for this model."). NEVER name or suggest any specific part; do not list parts from other_parts_for_model.
- If other_parts_for_model is empty: NEVER say they can check other parts for this model.
- Never ask for the model number, part type, appliance or brand. Never ask for a part number unless part_number was given and not found.

OUTCOME RULE
{outcome_rules}

Return ONLY JSON: {{"message": ""}}"""
    result = _call_openai(
        prompt,
        model=model,
        temperature=0.3,
        session_id=session_id,
        call_type="search_reply",
    )
    return str((result or {}).get("message") or "").strip()


def suggest_other_parts(
    appliance: str,
    brand: str,
    symptom: str,
    already_shown: list,
    *,
    store_name: str = "",
    store_collections: list[str] | None = None,
    store_part_types: list[str] | None = None,
    session_id: str | None = None,
    model: str = "gpt-4o-mini",
) -> list[str]:
    """2-3 OTHER parts for this device/store when the customer asks for more."""
    app_clean = (appliance or "").strip()
    valid = APPLIANCE_PART_COMPATIBILITY.get(app_clean.lower()) if app_clean else None
    valid_str = json.dumps(sorted(valid)) if valid else "any part sold by this store"
    cats_list = [
        str(x).strip()
        for x in (list(store_collections or []) + list(store_part_types or []))
        if str(x).strip() and str(x).strip().lower() not in ("part", "parts", "nla", "other")
    ]
    store_block = (
        f"Store: {store_name or brand or 'this store'}\n"
        f"Actual categories/part types sold in this store: {json.dumps(cats_list[:15], ensure_ascii=False)}\n"
        if (store_name or cats_list)
        else ""
    )
    prompt = f"""You are a helpful OEM parts specialist.

{store_block}Device / Appliance: {app_clean or "unspecified device"}
Brand: {brand or "unknown"}
Problem (may be empty): {symptom or "not stated"}
Parts already shown to the customer: {json.dumps(already_shown)}

The customer asked for MORE / OTHER parts available in this store. List 2 or 3 OTHER part types that actually exist in this store and fit the device/brand above.
- Never repeat a part already shown, or the same part under another name.
- Ground your suggestions in the store's actual categories/part types and brand above — NEVER assume a washing-machine appliance just because "washer" appeared in already_shown if the store or device is electronics/TV/audio/IT.
- Every part must really make sense for {app_clean or (brand + ' store catalog')}. Reference list: {valid_str}
- Short names in title case, as a store would list them. No brands, models or prices.

Return ONLY JSON: {{"parts": []}}"""
    result = _call_openai(
        prompt,
        model=model,
        temperature=0.2,
        session_id=session_id,
        call_type="more_parts",
    )
    shown = {str(s).strip().lower() for s in (already_shown or [])}
    out = []
    for p in (result or {}).get("parts") or []:
        p = str(p).strip()
        if p and p.lower() not in shown and p not in out:
            out.append(p)
    return out[:3]


def troubleshoot_ai(
    memory: dict,
    user_message: str,
    sample_models: list[str],
    *,
    session_id: str | None = None,
    message_id: int | None = None,
    model: str = "gpt-4o",
) -> dict:
    """
    Diagnostic engine for troubleshooting intent.
    Enforces:
    - Mandatory Model Number and Brand collection.
    - 1-2 symptom diagnostic questions (excluding Brand/Model questions) before recommending parts.
    - Transitions to recommend_part as soon as suspected faulty parts are identified from symptom questions.
    - Options array ending with 'Other' for every question.
    """
    entities = memory.get("entities") or {}
    appliance = entities.get("appliance")
    appliance_known = bool(appliance)
    brand_known = bool(entities.get("brand"))
    model_number_known = bool(entities.get("model_number"))
    # The user told us they cannot provide the model number: never ask for it again.
    model_unavailable = (
        "model_number_unavailable" in (memory.get("user_constraints") or [])
        and not model_number_known
    )

    _show_plate_help = appliance_known and (
        not Config.has_active_shop() or bool(Config.get_store_model_plates())
    )
    model_options_suffix = (
        ["Where to find my model number?", "Other"] if _show_plate_help else ["Other"]
    )
    sample_model_str = json.dumps(
        sample_models + model_options_suffix if sample_models else model_options_suffix
    )

    already_asked = memory.get("questions_asked", [])
    qa_history = memory.get("qa_history", [])

    num_questions_asked = len(already_asked)

    # Count only actual symptom diagnostic turns (excluding brand & model questions)
    symptom_qa_turns = 0
    for qa in qa_history:
        q_text = (qa.get("question") or "").lower()
        if not any(k in q_text for k in ["brand", "model number", "model #"]):
            symptom_qa_turns += 1

    symptoms_list = memory.get("symptoms") or []
    vague_keywords = [
        "not working",
        "broken",
        "issue",
        "problem",
        "help",
        "fix",
        "malfunctioning",
    ]
    specific_symptoms = [
        s for s in symptoms_list if not any(v in s.lower() for v in vague_keywords)
    ]
    has_specific_symptom = len(specific_symptoms) > 0

    appliance_key = (appliance or "").strip().lower()
    valid_parts_set = APPLIANCE_PART_COMPATIBILITY.get(appliance_key)
    valid_parts_str = (
        json.dumps(sorted(list(valid_parts_set)))
        if valid_parts_set
        else "Any standard appliance part"
    )

    # Follow-up AFTER parts were already recommended (set by app.py for one turn).
    _prior_parts = memory.get("prior_recommended_parts") or []
    _prior_str = ", ".join(str(x) for x in _prior_parts) or "none"
    _followup = (
        bool(memory.get("followup_after_reco"))
        and brand_known
        and (model_number_known or model_unavailable)
    )

    # Troubleshooting Flow Rules:
    if _followup:
        flow_instruction = f"""
FOLLOW-UP AFTER PARTS WERE ALREADY RECOMMENDED:
- Brand and model are known, and the customer was ALREADY shown these part recommendations: {_prior_str}.
- Their LATEST MESSAGE is a follow-up, NOT an answer to a pending question. Think like the customer: what do they actually want right now? Pick exactly ONE case:
  A) They want MORE or OTHER parts (for example "I want more parts", "anything else?", "what else could it be?"). Keep the confirmed symptoms from SESSION MEMORY. Set stage = "recommend_part", return "questions": [], and set likely_parts to 2-3 DIFFERENT parts from the valid parts list that can also cause those symptoms. NEVER repeat a part already recommended. In "response", say in one sentence that you are widening the search to other possible causes, then use the **Issue:** / **Check:** format. Populate causes and how_to_fix.
  B) They report a NEW, DIFFERENT or VAGUE problem (for example "dishwasher is not working", "it is not starting", "now it is leaking"). Treat it as a new concern for the same {appliance or 'appliance'} and model. Do NOT assume it is connected to the earlier symptom, and do NOT repeat the earlier parts unless the new answers point to them. In "response": one short, kind sentence acknowledging exactly what they said. Set stage = "diagnose", likely_parts = [], causes = [], how_to_fix = []. Ask EXACTLY 1 diagnostic question that a real technician would ask first for THIS problem on a {appliance or 'appliance'}, with 3 to 5 options that are physically possible to observe on that appliance. If the problem is vague, ask which behavior they see; if it is specific, ask the question that best tells its likely causes apart.
  C) They ask a question about the recommended parts or the repair (which to replace first, how hard it is, how to check a part). Answer it plainly in "response" using general knowledge and the earlier causes in SESSION MEMORY; never invent prices, stock or compatibility. Set stage = "diagnose", likely_parts = [], and ask EXACTLY 1 relevant next-step question with 3 to 4 options (for example whether they want help checking that part or want to look at other possible causes).
- NEVER ask for the brand or the model number again.
"""
    elif not brand_known:
        flow_instruction = f"""
BRAND REQUIRED:
- Appliance brand is missing from SESSION MEMORY.
- You MUST ask for the brand of your {appliance or 'appliance'} (e.g. Whirlpool, GE, LG, Maytag, Samsung, Frigidaire, KitchenAid, Other).
- Set stage = "diagnose".
"""
    elif not model_number_known and not model_unavailable:
        flow_instruction = f"""
MODEL NUMBER REQUIRED:
- Model number is missing from SESSION MEMORY.
- You MUST ask for the appliance model number in THIS turn!
- Question title: "What is your {appliance or 'appliance'} model number?"
- Options MUST be EXACTLY: {sample_model_str}
- Set stage = "diagnose".
"""
    elif has_specific_symptom and symptom_qa_turns < 1:
        # Symptom already known from the user's first message: keep it and
        # ask a narrowing question instead of re-asking "what is the problem".
        known_symptoms = ", ".join(specific_symptoms)
        flow_instruction = f"""
FOLLOW-UP DIAGNOSTIC QUESTION (symptom already known: "{known_symptoms}"):
- The user ALREADY told us the problem: "{known_symptoms}". Keep it as the confirmed issue.
- NEVER ask "What specific problem are you noticing" or any rewording of it.
- MANDATE: YOU MUST NOT set stage = "recommend_part" yet unless you are confident in the exact faulty component!
- Ask EXACTLY 1 diagnostic question that narrows down WHICH part is failing, based on the known symptom (e.g. for a refrigerator "not cooling": is the compressor running, which compartment is warm, is there frost buildup).
- Set stage = "diagnose".
"""
    elif not has_specific_symptom or symptom_qa_turns < 1:
        flow_instruction = f"""
SYMPTOM DIAGNOSIS REQUIRED (Symptom diagnostic turns: {symptom_qa_turns}):
- MANDATE: YOU MUST NOT set stage = "recommend_part" yet!
- The user's input so far is vague or general (e.g. "{appliance or 'appliance'} is not working"). Answering Brand or Model Number is NOT a symptom diagnostic question!
- You MUST ask EXACTLY 1 focused diagnostic question to identify the specific symptom/behavior (e.g. "What specific problem are you noticing with your {appliance or 'appliance'}?").
- Current appliance is "{appliance or 'unknown'}". Before writing the options, THINK: what does THIS specific appliance actually do, and in what distinct ways does it commonly fail? A washer's job is to fill/agitate/drain/spin; a refrigerator's job is to hold temperature; an oven's job is to heat; a garbage disposal's job is to grind and drain. Derive the 4-5 options from that appliance's own real functions and failure modes — do not import a failure mode from a different appliance category (e.g. "not spinning" belongs to washers/dryers, not refrigerators or ovens; "not cooling" belongs to fridges/freezers, not dishwashers).
- Every option must be something that is physically possible to observe on a {appliance or 'this'}. If unsure whether a symptom applies to this appliance, leave it out rather than guessing.
- Set stage = "diagnose".
"""
    elif symptom_qa_turns < 2:
        flow_instruction = f"""
FOLLOW-UP DIAGNOSTIC QUESTION (Symptom diagnostic turns: {symptom_qa_turns}):
- MANDATE: YOU MUST NOT set stage = "recommend_part" yet unless you are confident in the exact faulty component!
- Ask EXACTLY 1 follow-up diagnostic question based on the user's previous answer in `qa_history` to narrow down or confirm the exact component failure.
- Set stage = "diagnose".
"""
    else:
        flow_instruction = """
TRANSITION TO PRODUCT RECOMMENDATION:
- Both Model Number and Brand are known AND specific symptom diagnostic questions have been answered.
- Based on the user's answers in qa_history, calculate the exact suspected faulty components (`likely_parts`, e.g. ["drain pump", "lid switch assembly"]).
- ABSOLUTE MANDATE: YOU MUST STOP ASKING DIAGNOSTIC QUESTIONS NOW! Return empty "questions": [].
- Set stage = "recommend_part".
- In "response", write ONE friendly line starting with **What we found:** (the problem in plain words, max 15 words), then a new line **Parts to check:** followed by each likely part on its own line as "- Part Name: short plain-words reason" (max 8 words after the colon). Do NOT use bold inside the bullets. No other text.
- Populate `likely_parts`, `causes`, and `how_to_fix`.
"""

    if model_unavailable:
        _ack = (
            '- Begin "response" with ONE short, warm reassurance, e.g. "No issue at all - we can still sort this out without the model number." Then continue with the next step above.\n'
            if memory.get("no_model_ack")
            else ""
        )
        flow_instruction += f"""

NO MODEL NUMBER (the user has said they cannot provide it):
- Treat the model number as RESOLVED. NEVER ask for it again, NEVER offer model numbers as options, and NEVER include "Where to find my model number?" as an option.
- Do not mention the model number except as described here. Continue exactly with the step above using the brand, appliance and symptoms already known.
{_ack}- When stage is "recommend_part", the parts are likely causes based on the symptoms only (exact compatibility cannot be confirmed without a model number); do NOT claim they are compatible with a specific model.
"""

    prompt = f"""You are a senior appliance diagnostic engineer conducting a step-by-step interactive troubleshooting conversation.

SESSION MEMORY (includes symptoms, Q&A history, entities):
{json.dumps(memory, indent=2)}

{_BRAND_RULE}

LATEST USER MESSAGE:
"{user_message}"

TROUBLESHOOTING FLOW DIRECTIVE:
{flow_instruction}

DIRECT QUESTION HANDLING (separate from the flow above):
- Decide whether LATEST USER MESSAGE contains a direct question or challenge about the conversation itself, for example: "why did you add X?", "which of these should I buy?", "are they compatible?", "what model did you use?", "have you confirmed this or is it only possible?", "what should I check before buying?", or a correction such as "I picked the wrong option".
- If it does, answer it in the field "direct_answer": 1 to 3 plain sentences, answered FIRST and honestly, using ONLY facts in SESSION MEMORY (entities, qa_history, symptoms, preview_causes, prior_recommended_parts) and general appliance knowledge.
- NEVER claim a part is compatible or confirmed unless entities.model_number is set. If the model number is empty, say plainly that no model number has been given, so the parts are likely causes from the symptoms and not confirmed fits.
- Say whether a part is a confirmed fault or only a possible cause. Nothing is confirmed without inspection.
- If you cannot verify something, say "I can't verify that". Never invent sources, part numbers, prices or stock.
- If the user corrects an earlier answer, acknowledge it in one sentence and treat the correction as the truth for the flow directive and any parts you list.
- If the message is only an answer to the pending question, set "direct_answer" to an empty string.
- Then continue with the TROUBLESHOOTING FLOW DIRECTIVE exactly as written. "direct_answer" never replaces the next question or the parts list.

CRITICAL RULES FOR INTERACTIVE CONVERSATION:
1. ASK EXACTLY ONE QUESTION AT A TIME:
   - Return a "questions" array containing EXACTLY 1 question object (or [] ONLY if stage is "recommend_part" or 5 questions limit reached).
   - NEVER return multiple questions at once.
2. ADAPTIVE DIAGNOSTIC QUESTIONS:
   - Formulate each new diagnostic question based directly on the user's latest response and previous Q&A history (`qa_history`).
   - Narrow down the root cause step-by-step (e.g. if motor hums -> ask if drum rotates manually -> ask if drain cycle clears water).
3. QUESTION FORMAT & OPTIONS:
   - EVERY question MUST provide 3 to 5 clear, relevant selectable options.
   - ABSOLUTE MANDATE: EVERY question options list MUST end with "Other" as the very last option!
   - APPLIANCE-SPECIFIC REASONING: Every option must be a real, physically-possible symptom or
     answer for a {appliance or 'this appliance'} specifically — reason from how THIS appliance
     actually functions, never reuse a question or option set that would only make sense for a
     different appliance type. If the same wording of a question was used for a different
     appliance earlier in this conversation, do not repeat it verbatim here — re-derive it for
     the current appliance.
4. VAGUE INPUT HANDLING & DEFERRED DIAGNOSIS:
   - If the user's message is vague (e.g., "washer is not working", "refrigerator broken"), do NOT guess specific parts yet!
   - Set `likely_parts: []`, `causes: []`, and `how_to_fix: []`, and ask a clarifying diagnostic question to identify the specific failure symptom.
5. APPLIANCE-STRICT COMPATIBILITY:
   - Current Appliance: {appliance or 'Unknown'}
   - Valid Compatible Parts for this Appliance: {valid_parts_str}
   - ABSOLUTE MANDATE: NEVER suggest a part that does not belong to this appliance!
6. DIAGNOSIS & SUMMARY (likely_parts, causes, how_to_fix):
   - When stage is "recommend_part" or when analyzing, calculate `likely_parts` (2-3 parts MAX, ordered from MOST to LEAST likely).
   - `causes`: One descriptive paragraph per part in `likely_parts`, starting with "**Part Name** — ...".
   - `how_to_fix`: Array of 3-5 plain-English inspection/repair steps per part.
   - `preview_causes` in SESSION MEMORY are the likely causes already shown to the customer. Choose `likely_parts` from those names, re-ordered by the customer's answers and dropping ones the answers rule out. Add a part that is not on that list only when the answers clearly point to it.
   - While still diagnosing, prefer a question that helps tell apart the causes listed in `preview_causes`.
7. RESPONSE LENGTH (STRICT):
   - While stage is "diagnose": "response" is ONE short, warm, natural sentence of 6 to 14 words, written like a friendly support agent talking to a customer. NEVER leave it empty.
   - It must either show a little empathy about the problem, or tell the customer why the next question helps. Do NOT just repeat their answer back.
   - VARY the wording every turn. NEVER start with "Got it", "Noted", "Okay" or "Understood", and never start two replies in the same way.
   - Wording examples (style only, do NOT copy them): "Sorry about the noise, let's track it down." / "Thanks, the brand helps me match the right parts." / "Perfect, your model number lets me check exact fits." / "That points us toward the drain system. One more check." / "Good to know, that narrows things down."
   - NEVER start with "I understand", "Thank you for", "Let's narrow down", "Let's figure out" or similar filler.
   - NEVER restate the brand or model number, and never explain causes while still asking questions.
   - For stage "recommend_part", follow the **Issue:** / **Check:** format above and nothing more.
8. NO REPEATED QUESTIONS:
   - Before asking, read `qa_history` and the symptoms in SESSION MEMORY. NEVER ask something the user already answered, or a reworded version of it.
   - The next question must narrow down a NEW detail (for example: does water drain, is there a blockage, does the noise change with the cycle).
9. CURRENT PROBLEM ONLY:
   - Choose likely_parts only for the CURRENT problem: the latest symptom and the answers given to it. Earlier problems in qa_history, symptoms or prior_recommended_parts are finished topics.
   - Do NOT reuse a part from an earlier problem unless the current answers directly point to it, and never give a reason that mentions a symptom the user did not report for the current problem.
   - Think through ALL components that can cause the current symptom on this appliance, not only parts already discussed in this chat.

OUTPUT FORMAT (JSON only, no markdown):
{{
  "stage": "diagnose | analyze | recommend_part",
  "response": "diagnose: ONE short, warm, varied sentence (6-14 words), never empty, never starting with Got it/Noted/Okay. recommend_part: see RESPONSE LENGTH rule 7",
  "direct_answer": "short honest answer to the user's direct question, or empty string if there is none",
  "questions": [
    {{"question": "Focused diagnostic question", "options": ["Option A", "Option B", "Option C", "Option D", "Other"]}}
  ],
  "likely_parts": ["most likely part name", "next likely part name"],
  "causes": [
    "**Most Likely Part** — explanation...",
    "**Next Likely Part** — explanation..."
  ],
  "how_to_fix": [
    ["step 1", "step 2", "step 3"],
    ["step 1", "step 2", "step 3"]
  ],
  "entities": {{"appliance": null, "brand": null, "model_number": null, "part_type": []}}
}}"""

    result = _call_openai(
        prompt,
        model="gpt-4o",
        temperature=0.2,
        session_id=session_id,
        message_id=message_id,
        call_type="troubleshoot",
    )

    if not result:
        return {
            "stage": "diagnose",
            "response": "I'm having trouble processing that. Could you describe the issue again?",
            "questions": [],
            "likely_parts": [],
            "causes": [],
            "how_to_fix": [],
            "entities": {},
        }

    if isinstance(result.get("entities"), dict) and "part_type" in result["entities"]:
        result["entities"]["part_type"] = _normalize_part_type(
            result["entities"].get("part_type")
        )

    # Enforce verified sample_models + model_options_suffix whenever asking for model number
    if not model_number_known and not model_unavailable:
        expected_model_opts = (
            sample_models + model_options_suffix if sample_models else model_options_suffix
        )
        for q_obj in result.get("questions") or []:
            if isinstance(q_obj, dict) and re.search(
                r"\bmodel\s*(?:number|#)?\b", str(q_obj.get("question") or ""), re.I
            ):
                q_obj["options"] = list(expected_model_opts)

    result = _shorten_diagnose_response(result, memory)
    result = _ensure_conversational_reply(
        result, "questions", entities, user_message, session_id=session_id
    )
    return _sanitize_ai_brand(result, memory, user_message)


def likely_causes_preview(
    appliance: str,
    symptom: str,
    *,
    session_id: str | None = None,
    answers: list | None = None,
    previous: list | None = None,
    model: str = "gpt-4o-mini",
) -> list[dict]:
    """3-4 likely failing parts for an appliance + symptom, shown in the left
    panel before a model number is known. Returns [] on any failure."""
    appliance = (appliance or "").strip()
    symptom = (symptom or "").strip()
    if not appliance or not symptom:
        return []

    valid = APPLIANCE_PART_COMPATIBILITY.get(appliance.lower())
    valid_str = json.dumps(sorted(valid)) if valid else "any standard part"

    _ans_block = ""
    if answers:
        _ans_block += (
            "\nWhat the customer answered while narrowing it down:\n"
            + "\n".join(f"- {a}" for a in answers)
            + "\n"
        )
    if previous:
        _ans_block += (
            "\nCauses shown so far: "
            + json.dumps([p.get("name") for p in previous if isinstance(p, dict)])
            + "\n"
        )
        _ans_block += "Re-rank them using the answers: drop causes the answers rule out, move the best matches up, and keep the same part names where they still fit so the list does not jump around. Add a new part only if the answers clearly point to it.\n"

    prompt = f"""You are an appliance repair expert.

Appliance: {appliance}
Problem the customer described: "{symptom}"
{_ans_block}

List the 3 or 4 parts most likely to cause this problem, most likely first.
- Every part must really exist on a {appliance}. Reference list of parts for this appliance: {valid_str}
- "name": the part name, short, title case (e.g. "Wash pump and motor").
- "desc": ONE short plain sentence (max 10 words) tying the part to the problem, e.g. "Grinding during the wash cycle."
- Do not mention brands, model numbers, prices or repair steps.

Return ONLY valid JSON, no markdown:
{{"causes": [{{"name": "", "desc": ""}}]}}"""

    result = _call_openai(
        prompt,
        model=model,
        temperature=0.2,
        session_id=session_id,
        call_type="likely_causes",
    )
    out: list[dict] = []
    for c in (result or {}).get("causes") or []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip()
        if not name:
            continue
        out.append({"name": name, "desc": str(c.get("desc") or "").strip()})
        if len(out) == 4:
            break
    return out


def _reply_asks_for_model(result: dict, sample_models: list[str]) -> bool:
    """True when a product_search_ai reply is asking the user for a model number."""
    if not isinstance(result, dict):
        return False
    samples = {m.strip().lower() for m in (sample_models or []) if m}
    for sug in result.get("suggestions") or []:
        if not isinstance(sug, dict):
            continue
        if re.search(r"\bmodel\b", str(sug.get("question") or ""), re.I):
            return True
        for opt in sug.get("options") or []:
            o = str(opt).strip().lower()
            if o in samples or "where to find my model" in o:
                return True
    return bool(
        re.search(
            r"\b(specify|provide|enter|tell me|what is)\b[^.?!]{0,40}\bmodel\b",
            str(result.get("response") or ""),
            re.I,
        )
    )


def product_search_ai(
    memory: dict,
    user_message: str,
    sample_models: list[str],
    *,
    session_id: str | None = None,
    message_id: int | None = None,
    model: str = "gpt-4o-mini",
) -> dict:
    """
    Guides the user through product_search intent.
    """
    entities = memory["entities"]
    appliance_known = bool(entities.get("appliance"))
    model_unavailable = "model_number_unavailable" in (
        memory.get("user_constraints") or []
    ) and not entities.get("model_number")
    no_model_block = (
        """NO MODEL NUMBER OVERRIDE (the user has said they cannot provide it):
- IGNORE rules 4 and 5 wherever they ask for model_number. NEVER ask for the model number, never use sample model numbers as options and never include "Where to find my model number?".
- Brand and appliance are collected by the app itself - do not ask for them.
- If part_type is missing, ask ONLY for part_type (real part-type options for the known appliance, "Other" last).
- If part_type is known, set stage = "refine", give a short helpful response and ask no question.
"""
        if model_unavailable
        else ""
    )
    _show_plate_help = appliance_known and (
        not Config.has_active_shop() or bool(Config.get_store_model_plates())
    )
    model_options_suffix = (
        ["Where to find my model number?", "Other"] if _show_plate_help else ["Other"]
    )
    sample_model_str = json.dumps(
        sample_models + model_options_suffix if sample_models else model_options_suffix
    )

    prompt = f"""You are an OEM appliance parts assistant.

SESSION MEMORY:
{json.dumps(memory, indent=2)}

{_BRAND_RULE}

USER MESSAGE:
"{user_message}"

DIRECT QUESTION & EXPLANATION HANDLING (evaluate this FIRST):
- Check if USER MESSAGE contains a direct question, confusion, or request for information (such as "what model number do you have recorded?", "can you recommend a filter from RF28?", "where should I look for the sticker/label?", "can you explain in words?", "can you explain in detail?", "where's the label?", "why did you ask that?").
- If it does:
  1. Answer their question HONESTLY, NATURALLY, and DIRECTLY in the "response" field.
  2. If the user asks what model number is recorded: state clearly that no complete model number is currently recorded in session memory (or that only a partial prefix was mentioned).
  3. If the user asks where to find the label/sticker, or asks to explain in detail:
     - DO NOT just repeat a single canned phrase. Give clear, natural guidance based on their appliance ({entities.get('appliance') or 'appliance'}).
     - If they ask for DETAILS or say they can't find it, give a step-by-step walkthrough:
       * Primary spot: Upper inner sidewalls (left or right) of the fresh food compartment at eye level.
       * Secondary spot: Behind or under the bottom crisper/produce drawers (slide them out).
       * Other spots: Along the door edge/frame, or the exterior lower left side near the front.
       * What to look for: A white or silver label with barcodes, labeled "MODEL / MOD:" and "S/N".
  4. If the user asks for a recommendation from a partial model prefix (like RF28): acknowledge the prefix, note that Samsung RF28 series refrigerators typically use the DA29-00020B (HAF-CIN) or DA97-17376B (HAF-QIN) water filter, and explain that the full model confirms the exact match.
  5. Put this direct, helpful answer FIRST in the "response" field. NEVER ignore the user's question!
- Then continue with the PRIORITY RULES below for any next question.

PRIORITY RULES (check in order):
1. If part_number is known → set stage = "show_products", no questions.
2. If model_number AND at least one part_type are both known → set stage = "show_products", no questions.
3. If model_number is known but part_type is missing/empty → ask for part_type only.
   - Provide real part type options relevant to the appliance (if known).
   - Always include "Other" as last option.
4. If part_type is known but model_number is missing → ask for model_number only.
   - Options MUST be EXACTLY: {sample_model_str}
   - Write a natural, warm, friendly conversational sentence in "response" tailored to what the customer actually said and why the model number helps. Vary wording naturally; never copy canned boilerplate and never repeat suggestions[0].question verbatim.
   - If entities.appliance is null, NEVER call a part_type (such as "washer" or "switch") the appliance (never say "model number of your washer" when appliance is null — say "What is your model number?" or "What is the model number of your device?" in suggestions[0].question).
5. If only brand or appliance is known → ask one focused follow-up question.
   - Ask for model_number first if appliance is known.

{no_model_block}
QUESTION RULES:
- Ask only for MISSING information. Never re-ask what's already in memory.
- Except when asking for model_number (where you MUST output the exact options array {sample_model_str} verbatim, with NO invented model numbers), each question MUST have 3–5 options + "Other" always last. Do NOT include a "Skip" option — every question must be answered.
- When asking for model_number, use this exact options format: {sample_model_str}
- NEVER leave "response" empty and NEVER set "response" equal to suggestions[0].question — "response" must be a friendly conversational sentence talking to the user, and "suggestions[0].question" is the short card question below it.
- NEVER ask about symptoms, issues, or problems.
- NEVER use placeholder options like "Option 1" or "ABC123".

ENTITY EXTRACTION — part_type is ALWAYS an array:
- If the user's message (or their answer to a pending part_type question)
  names ONE part → ["that part"].
- If it names MULTIPLE distinct parts (e.g. "lock and lid", "belt, pump") →
  one array element per part → ["lock", "lid"] / ["belt", "pump"].
- Nothing mentioned → [].
- NEVER return part_type as a plain string or a comma-joined string.

OUTPUT (JSON only, no markdown):
{{
  "stage": "refine | show_products",
  "response": "One warm, natural, friendly sentence tailored to the customer's query (distinct from suggestions[0].question)",
  "suggestions": [
    {{"question": "...", "options": ["...", "...", "...", "Other"]}}
  ],
  "entities": {{"appliance": null, "brand": null, "model_number": null, "part_type": [], "part_number": null}}
}}"""

    result = _call_openai(
        prompt,
        model=model,
        temperature=0.25,
        session_id=session_id,
        message_id=message_id,
        call_type="product_search",
    )

    logger.info(
        f"product_search_ai input entities: model={entities.get('model_number')!r} "
        f"brand={entities.get('brand')!r} appliance={entities.get('appliance')!r} "
        f"part_type={entities.get('part_type')!r}"
    )

    if not result:
        return {
            "stage": "refine",
            "response": "Could you tell me more about the part you need?",
            "suggestions": [],
            "entities": {},
        }

    # Guard: the model number is already stored but the AI asked for it anyway.
    # Retry once with an explicit correction; keep the retry only if it stops asking.
    _known_model = (entities.get("model_number") or "").strip()
    if (
        _known_model
        and not entities.get("part_type")
        and _reply_asks_for_model(result, sample_models)
    ):
        logger.warning(
            f"product_search_ai asked for a model number although {_known_model!r} "
            "is already known - retrying with an explicit correction."
        )
        _retry = _call_openai(
            prompt + f"\n\nCORRECTION: model_number is ALREADY KNOWN ({_known_model}). "
            "Do NOT ask for it or offer model numbers as options. Follow rule 3: "
            "ask ONLY which part type the user needs, with part-type options for "
            'the known appliance and "Other" last. Keep model_number in entities.',
            model=model,
            temperature=0.1,
            session_id=session_id,
            message_id=message_id,
            call_type="product_search",
        )
        if _retry and not _reply_asks_for_model(_retry, sample_models):
            result = _retry

    # Guard: the user said they have no model number but the AI asked for it anyway.
    if model_unavailable and _reply_asks_for_model(result, sample_models):
        logger.warning(
            "product_search_ai asked for a model number although the user said they "
            "cannot provide it - retrying with an explicit correction."
        )
        _retry = _call_openai(
            prompt
            + "\n\nCORRECTION: the user CANNOT provide a model number. Do NOT ask "
            "for it or offer model numbers. Ask ONLY for part_type (or none if known).",
            model=model,
            temperature=0.1,
            session_id=session_id,
            message_id=message_id,
            call_type="product_search",
        )
        if _retry and not _reply_asks_for_model(_retry, sample_models):
            result = _retry
        else:
            result["suggestions"] = []
            result["response"] = (
                "No problem - we'll go without the model number. "
                "Which part are you looking for?"
            )

    if isinstance(result.get("entities"), dict) and "part_type" in result["entities"]:
        result["entities"]["part_type"] = _normalize_part_type(
            result["entities"].get("part_type")
        )

    # Enforce verified sample_models + model_options_suffix whenever asking for model number
    if not _known_model and not model_unavailable:
        expected_model_opts = (
            sample_models + model_options_suffix if sample_models else model_options_suffix
        )
        for sug in result.get("suggestions") or []:
            if isinstance(sug, dict) and re.search(
                r"\bmodel\s*(?:number|#)?\b", str(sug.get("question") or ""), re.I
            ):
                sug["options"] = list(expected_model_opts)

    result = _ensure_conversational_reply(
        result, "suggestions", entities, user_message, session_id=session_id
    )
    return _sanitize_ai_brand(result, memory, user_message)


# ===========================================================================
# AI PRODUCT SUGGESTIONS
# ===========================================================================


def _parse_json_from_text(text: str) -> list:
    """Robustly extracts and parses a JSON array from AI output string."""
    if not text:
        return []
    clean = text.replace("```json", "").replace("```", "").strip()
    try:
        data = json.loads(clean)
        if isinstance(data, list):
            return data
    except Exception:
        pass
    match = re.search(r"\[\s*\{.*\}\s*\]", clean, re.DOTALL)
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, list):
                return data
        except Exception:
            pass
    return []


_COMPETITOR_RE = re.compile(
    r"(partselect|parts\s*dr|partsdr|repair\s*clinic|repairclinic|appliance\s*parts\s*pros|"
    r"appliancepartspros|ereplacementparts|e-replacementparts|sears|partsdirect|marcone|"
    r"reliable\s*parts|fix\.com|amazon|ebay|walmart|home\s*depot|lowe'?s|encompass|"
    r"apex\s*appliance|retailer|https?://|www\.|\.com\b)",
    re.IGNORECASE,
)


def clean_reason(text: str) -> str:
    """Drop any sentence that names a competitor/retailer or contains a URL."""
    sentences = re.split(r"(?<=[.!?])\s+", (text or "").strip())
    kept = [s for s in sentences if s and not _COMPETITOR_RE.search(s)]
    return " ".join(kept).strip()


def generate_ai_product_suggestions(
    entities: dict,
    products: list,
    *,
    session_id: str | None = None,
    message_id: int | None = None,
    selected_model: str = "gpt-4o",
    symptom_context: str = "",
) -> list:
    """
    Returns AI web-search product suggestions exclusively for the AI Suggested tab.
    Catalog products from Algolia remain separate in the Algolia Catalog tab.
    """
    logger.info(f"inside generate_ai_product_suggestions | web-search suggestions")

    appliance = entities.get("appliance") or "appliance"
    brand = entities.get("brand") or "unknown"
    model_num = entities.get("model_number") or "unknown"
    part_type = entities.get("part_type") or "unknown"
    if isinstance(part_type, list):
        part_type = ", ".join(part_type)

    symptom_context = (symptom_context or "").strip()
    symptom_block = (
        f"- Reported symptoms: {symptom_context}\n" if symptom_context else ""
    )

    WEB_SEARCH_MODEL = "gpt-4o"

    #     system_instruction = (
    #         "You are a strict OEM appliance parts lookup agent with web search access. "
    #         "Your ONLY job is to return part numbers that you have PERSONALLY VERIFIED exist on a retailer webpage during THIS session. "
    #         "\n\n"
    #         "ABSOLUTE RULES:\n"
    #         "1. Search the web and locate real, in-stock OEM parts matching the exact model number.\n"
    #         "2. Return ONLY a valid JSON array format `[...]`. Do NOT include introductory text or markdown wrappers outside the array."
    #     )

    #     ai_prompt = f"""Search for real OEM replacement parts for:
    # - Appliance: {appliance}
    # - Brand: {brand}
    # - Model Number: {model_num}
    # - Part Needed: {part_type}
    # {symptom_block}

    # Return ONLY a valid JSON array of verified OEM parts:
    # [
    #   {{
    #     "name": "<exact part name>",
    #     "part_number": "<exact part number>",
    #     "vendor": "<retailer name: PartSelect | RepairClinic | AppliancePartsPros | Encompass | etc.>",
    #     "short_reason": "<full multi-sentence description: what the part does, why it fits this case, and retailer confirmation>",
    #     "search_url": "<direct retailer product page URL>"
    #   }}
    # ]"""

    system_instruction = (
        "You are a strict OEM appliance parts lookup agent with web search access. "
        "Your ONLY job is to return part numbers that you have PERSONALLY VERIFIED exist on a retailer webpage during THIS session, "
        "for the EXACT model number given — never a similar or related model. "
        "\n\n"
        "ABSOLUTE RULES:\n"
        "1. Search the web and locate real, in-stock OEM parts whose retailer page explicitly lists the EXACT model number given as compatible.\n"
        "2. NEVER substitute a part made for a different model, even if it is the same part type, same brand, or looks similar — a seal kit for model X is not a match for model Y.\n"
        "3. If a part's own name/title mentions a different model number than the one given, DO NOT include it.\n"
        '4. Use retailer pages only to VERIFY compatibility. In "short_reason" NEVER mention any retailer, vendor, website, URL, or "page" (e.g. PartSelect, Parts Dr, RepairClinic, Amazon, eBay, Sears). Never say a page or source "confirms" anything. State the fit directly.\n'
        "5. If you cannot find any part genuinely verified for this exact model number, return an empty array `[]`. An empty array is a correct, expected answer — do not force a result.\n"
        '6. RELEVANCE — return a part ONLY if it IS the part named in "Part Needed", or the SAME physical part sold under a different name '
        "(for example a door shelf may be listed as a door bin, door basket or shelf assembly). "
        "Do NOT return covers, caps, clips, brackets, supports, hinges, trim or any other part that merely sits next to, holds, or covers the requested part, "
        'UNLESS "Part Needed" itself asks for that kind of part. If a part is not clearly the requested part, leave it out.\n'
        "6b. A bigger assembly that merely CONTAINS or comes with the requested part (for example a whole door, door assembly, panel or housing when the request is a handle, shelf, bin, seal, switch or knob) is NOT the requested part. "
        'Return it only when "Part Needed" itself names that assembly. If there is no true match, return [] (an empty array is a correct answer).\n'
        "7. Return ONLY a valid JSON array format `[...]`. Do NOT include introductory text or markdown wrappers outside the array."
    )

    ai_prompt = f"""Search for real OEM replacement parts for EXACTLY this model — do not substitute a different model's part:
- Appliance: {appliance}
- Brand: {brand}
- Model Number: {model_num}
- Part Needed: {part_type}
{symptom_block}

If you cannot verify a part for this exact model number, return [].

Return ONLY a valid JSON array of verified OEM parts:
[
  {{
    "name": "<exact part name — must not reference a different model number>",
    "part_number": "<exact part number>",
    "vendor": "<retailer name: PartSelect | RepairClinic | AppliancePartsPros | Encompass | etc.>",
    "short_reason\": \"<2-3 sentences: what the part does and why it fits this case and model {model_num}. Do NOT mention any retailer, website, vendor, URL, or source>\",
    "search_url": "<direct retailer product page URL>",
    "part_kind": "<what this part actually is, 2-4 words, e.g. door shelf bin>",
    "matches_request": true
  }}
]

"matches_request" must be true only when this part IS the requested part ("{part_type}") or the same physical part under another name. It must be false when the part is a larger assembly that merely contains it (for example a door or door assembly for a handle request). "part_kind" must be the part's own name, not what it is part of. Leave out any part where "matches_request" would be false."""

    try:
        res = openai_client.responses.create(
            model=WEB_SEARCH_MODEL,
            tools=[{"type": "web_search_preview"}],
            input=[
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": ai_prompt},
            ],
            temperature=0.1,
            max_output_tokens=2048,
        )
        log_ai_usage(
            res,
            model=WEB_SEARCH_MODEL,
            call_type="ai_suggestions_web",
            prompt=ai_prompt,
            response=getattr(res, "output_text", "") or "",
            session_id=session_id,
            message_id=message_id,
        )

        raw = ""
        for block in res.output:
            if block.type == "message":
                for content in block.content:
                    if content.type == "output_text":
                        raw += content.text

        logger.info(f"AI web-search suggestions raw response: {raw[:200]}")

        if not raw:
            logger.warning("AI web-search suggestions returned empty response.")
            return []

        ai_suggestions = _parse_json_from_text(raw)
        logger.info(f"Parsed {len(ai_suggestions)} AI web-search suggestions.")

        # if session_id:
        #     try:
        #         db.save_ai_call(
        #             session_id=session_id,
        #             message_id=message_id,
        #             call_type="ai_suggestions_web",
        #             model=WEB_SEARCH_MODEL,
        #             prompt=ai_prompt,
        #             response=raw,
        #             tokens_input=getattr(getattr(res, "usage", None), "input_tokens", 0)
        #             or 0,
        #             tokens_output=getattr(
        #                 getattr(res, "usage", None), "output_tokens", 0
        #             )
        #             or 0,
        #         )
        #     except Exception as db_exc:
        #         logger.warning(f"DB save_ai_call (web suggestions) failed: {db_exc}")

        from shopify_service import (
            search_by_part_number,
            search_parts_by_model_and_type,
            resolve_nla_substitutes,
        )

        combined = []
        for s in ai_suggestions:
            pn = (s.get("part_number") or "").strip()
            if pn.lower() in ("not specified", "n/a", "na", "none", "unknown", "-"):
                pn = ""
            p_name = (s.get("name") or "").strip()
            alg_hit = None
            if pn:
                hits = search_by_part_number(pn)
                if hits:
                    alg_hit = hits[0]
            if not alg_hit and model_num != "unknown":
                hits = search_parts_by_model_and_type(model_num, part_type)
                if hits:
                    alg_hit = hits[0]
            if not alg_hit and p_name and model_num == "unknown":
                name_hits = search_by_part_number(p_name)
                if name_hits:
                    req_words = [
                        w for w in str(part_type or "").lower().split() if len(w) > 2
                    ]
                    for nh in name_hits:
                        title_l = str(nh.get("title") or "").lower()
                        if not req_words or all(w in title_l for w in req_words):
                            alg_hit = nh
                            break
            # NLA? show its substitute if it has one, else keep the NLA part itself
            if alg_hit and alg_hit.get("is_nla"):
                alg_hit = (resolve_nla_substitutes([alg_hit]) or [alg_hit])[0]
            full_prod = alg_hit if alg_hit else None
            redirect_url = ""
            if full_prod:
                handle = full_prod.get("handle") or full_prod.get("objectID") or ""
                redirect_url = full_prod.get("redirect_url") or (
                    f"{Config.get_shopify_config()['public_url']}/products/{handle}"
                    if handle
                    else ""
                )

            combined.append(
                {
                    "name": (
                        full_prod.get("title")
                        if full_prod and full_prod.get("title")
                        else p_name
                    ),
                    "part_number": (
                        full_prod.get("sku")
                        if full_prod and full_prod.get("sku")
                        else pn
                    ),
                    "vendor": s.get("vendor", ""),
                    "short_reason": clean_reason(s.get("short_reason", "")),
                    # Keep external web search URL only in web_verify_url for backend model checks;
                    # never expose third-party URLs as user navigation links.
                    "search_url": redirect_url,
                    "redirect_url": redirect_url,
                    "web_verify_url": s.get("search_url") or "",
                    "image": full_prod.get("image") if full_prod else None,
                    "price": full_prod.get("price") if full_prod else None,
                    "source": "ai_suggestion",
                    "matches_request": s.get("matches_request"),
                    "actual_part_kind": (s.get("part_kind") or "").strip(),
                    # the part number the AI itself proposed (the catalog item above
                    # may be a DIFFERENT part picked by the fallback lookup)
                    "ai_part_number": pn,
                    "full_product": full_prod,
                }
            )

        return combined
    except Exception as e:
        logger.error(f"AI web-search suggestions error: {e}")
        return []


# ===========================================================================
# CHAT RESPONSE VERIFIER  (used by /chat-verified in app.py)
# ===========================================================================


def _summarize_products_for_verifier(products: list, limit: int = 8) -> list:
    """
    Trim product dicts down to the fields the verifier actually needs to
    judge relevance/compatibility/availability, so the prompt stays small
    and we never hand the model image URLs / raw metafields to reason over.
    """
    summary = []
    for p in (products or [])[:limit]:
        availability = p.get("availability") or {}
        summary.append(
            {
                "title": p.get("title") or p.get("name"),
                "sku": p.get("sku") or p.get("part_number"),
                "matched_part_type": p.get("matched_part_type"),
                "is_nla": p.get("is_nla", False),
                "price": p.get("price"),
                "availability_status": availability.get("status"),
            }
        )
    return summary


def verify_chat_response(
    memory: dict,
    user_message: str,
    existing_response: str,
    products: list | None = None,
    ai_suggestions: list | None = None,
    *,
    session_id: str | None = None,
    message_id: int | None = None,
    model: str = "gpt-4o-mini",
    previous_response: str = "",
    pending_question: str = "",
) -> dict:
    """
    Reviews an already-generated chatbot turn (produced by the existing
    /chat pipeline) and decides whether to PASS it through as-is, CORRECT
    its wording, ASK a better follow-up question, ANSWER the user's actual
    message when the pipeline's response ignored it, or offer an ALTERNATIVE
    path — e.g. when the user says their model number label is unreadable
    and the existing response just repeats "please provide your model
    number".

    This function does NOT perform its own product search or compatibility
    lookup. product_search.py / entities.py / encompass_service.py remain
    the source of truth for search results, compatibility, and
    availability — the verifier only judges the existing_response and
    products/ai_suggestions it is handed, and must never invent new part
    numbers, prices, or compatibility claims that aren't already present
    in that data.

    Returns a dict shaped like:
    {
        "relevant": bool,
        "correct": bool,
        "answers_current_query": bool,
        "repetitive": bool,
        "stuck": bool,
        "missing_information": bool,
        "compatibility_verified": bool,
        "action": "PASS" | "CORRECT" | "ASK" | "ALTERNATIVE",
        "response": ""   # new response text — only used when action != PASS
    }
    On any AI failure, returns a safe default of {"action": "PASS"} so the
    original chatbot response is always shown rather than blocked.
    """
    entities = (memory or {}).get("entities") or {}
    entity_status = (memory or {}).get("entity_status") or {}
    qa_history = (memory or {}).get("qa_history") or []
    questions_asked = (memory or {}).get("questions_asked") or []
    attempts = (memory or {}).get("attempts") or []

    products_summary = _summarize_products_for_verifier(products)
    ai_suggestions_summary = _summarize_products_for_verifier(ai_suggestions)

    prompt = f"""You are a quality-control reviewer for an appliance-parts support chatbot.
You do NOT search for parts or verify compatibility yourself — a separate,
trusted system already did that. Your only job is to check whether the
chatbot's response to the user's latest message is appropriate, and to
suggest a better response when it isn't.

CONVERSATION STATE:
- intent: {memory.get("intent")}
- stage: {memory.get("stage")}
- entities: {json.dumps(entities)}
- entity_status: {json.dumps(entity_status)}
- recent Q&A history (oldest→newest, last 6): {json.dumps(qa_history[-6:])}
- questions already asked this session (last 10): {json.dumps(questions_asked[-10:])}
- recent attempts/loop-guards (last 6): {json.dumps(attempts[-6:])}

USER'S LATEST MESSAGE:
"{user_message}"

EXISTING CHATBOT RESPONSE (already generated by the trusted pipeline):
"{existing_response}"

QUESTION CARD SENT WITH THIS REPLY (the user sees it as a question with buttons right under the reply text; empty = none):
{json.dumps(pending_question or "")}

PREVIOUS CHATBOT REPLY (the turn before this one, may be empty):
{json.dumps((previous_response or "")[:600])}

PRODUCTS RETURNED BY THE TRUSTED SEARCH/COMPATIBILITY SYSTEM (already
verified compatible/available — do not contradict or replace this data,
only reference it):
{json.dumps(products_summary)}

AI-SUGGESTED PRODUCTS (same trust level as above):
{json.dumps(ai_suggestions_summary)}

CHECK FOR:
1. relevant — does the existing response actually address what the user just said?
2. correct — is it factually consistent with entities/products above (no contradictions)?
3. answers_current_query — does it resolve or make progress on the user's current need?
4. repetitive — is it asking something already asked (see questions_asked/qa_history) or
   pressing on for info the user has already indicated they can't provide
   (e.g. "the label is scratched off", "I can't read it", "I don't know")?
5. stuck — does the conversation look like it's looping without progress?
6. missing_information — is the response silently missing info it should have asked for?
7. compatibility_verified — do NOT re-verify compatibility yourself; simply set this
   true unless the response makes a compatibility claim not supported by the products above.

DECIDE action:
- "PASS" — response is fine as-is, change nothing. ALWAYS PASS when a QUESTION CARD is sent with the reply and it is a sensible next step, even if the reply text is very short or empty: short text is intentional, and the question card itself answers the user. Never replace a short reply with a longer one. Use PASS when the response addresses what the user
  just said, including when the user is simply answering the question the chatbot asked.
  Normally PASS when the existing response reports that nothing was found or that suggestions aren't confirmed, UNLESS the response is repetitive or fails to address the user repeating their input. Never replace a reply with a question asking for something already in entities (model number, part type, appliance, brand).
- "CORRECT" — response has a small factual/wording problem; provide a corrected response
  built ONLY from the entities/products already given above (never invent new part
  numbers, prices, or compatibility claims).
- "ASK" — response should instead ask a different/better follow-up question (e.g. user's
  normal answer path is blocked — offer a concrete alternative way to provide the info,
  like uploading a photo of the label, instead of repeating the same question).
- "ALTERNATIVE" — user is stuck/blocked on the current path; offer a genuinely different
  next step using only the context above.
- "ANSWER" — the response does NOT address what the user just said, so write a direct reply to the
  user's actual message. Choose ANSWER whenever relevant is false or answers_current_query is false.
  Typical cases: the response just repeats search-result text ("I've found the compatible ...") but the
  user said something new (a new or vague symptom such as "dishwasher is not working", a request such as
  "I want more parts", a question about the parts shown, price, how hard a repair is, which one to
  pick, etc.); or the user asked something the pipeline did not handle at all.
  ALSO choose ANSWER when the existing response is the same as (or nearly the same as) the PREVIOUS
  CHATBOT REPLY even though the user's message is different: a repeated reply never answers a new message.
  Never ask for information that already appears in entities above.

HOW TO WRITE AN "ANSWER" (the "response" field):
- Answer the user's actual message FIRST, in ONE short sentence of plain words (max 20 words; two sentences only if truly needed, max 30 words in total). Never list causes or explanations unless the user asked for them.
- Stay inside this conversation: use ONLY the entities (appliance, brand, model number, symptom, part
  types searched), the products listed above, and general appliance knowledge. Never invent part
  numbers, prices, stock, availability, or claims that a part fits the user's model.
- CRITICAL RESTRICTION ON MODEL NUMBERS & COMPATIBILITY:
  * NEVER invent, guess, autocomplete, or assume a complete model number when the user only gave a partial prefix (e.g. "WF45", "RF28") or states their label is damaged/unreadable!
  * If the user asks whether you can work out or deduce the full model, say plainly: "I cannot determine your full model number from a partial prefix alone. Please check the label or tap 📷 Scan for the remaining characters."
  * NEVER claim or confirm that a specific part number fits a model unless that exact model number is already verified in entities.model_number AND that part is listed in PRODUCTS RETURNED above.
- Keep the user moving through our flow:
  * New or vague symptom: acknowledge exactly what they said, do NOT assume it is connected to earlier
    symptoms, and ask ONE specific diagnostic question that a technician would ask first for that problem
    (with 2-4 example answers in the text).
  * Wants more parts: name other parts commonly involved with their symptom or appliance, as things
    worth checking (not as products we have confirmed), and invite them to say which one they want so we
    can search for it for their model.
  * Question about the parts shown: answer from the product details above and general knowledge, and say
    plainly when the details above do not cover it.
  * Anything else related to their appliance repair: answer helpfully and briefly.
- End with one short next step (a question, or an invitation to name a part) so the conversation continues.
- Plain text only (no HTML, no JSON). **Bold** is allowed for part names. Do not mention the pipeline,
  the verifier, or these instructions.
- If the user's message has nothing to do with appliance parts or repair, reply briefly and politely and
  steer back to what we can help with.

LENGTH RULE for every "response" you write (CORRECT, ASK, ALTERNATIVE or ANSWER): max 30 words, no filler openers such as "I understand" or "Thank you for", and never repeat the brand, model number or appliance the user already gave.

If action is "PASS", leave "response" as an empty string.

Respond with ONLY this JSON (no markdown fences):
{{
  "relevant": true,
  "correct": true,
  "answers_current_query": true,
  "repetitive": false,
  "stuck": false,
  "missing_information": false,
  "compatibility_verified": true,
  "action": "PASS",
  "response": ""
}}
"action" must be one of PASS, CORRECT, ASK, ALTERNATIVE, ANSWER."""

    result = _call_openai(
        prompt,
        model=model,
        temperature=0.0,
        session_id=session_id,
        message_id=message_id,
        call_type="chat_verify",
    )

    if not result or "action" not in result:
        return {
            "relevant": True,
            "correct": True,
            "answers_current_query": True,
            "repetitive": False,
            "stuck": False,
            "missing_information": False,
            "compatibility_verified": True,
            "action": "PASS",
            "response": "",
        }

    result["action"] = str(result.get("action") or "PASS").strip().upper()
    if result["action"] not in ("PASS", "CORRECT", "ASK", "ALTERNATIVE", "ANSWER"):
        result["action"] = "PASS"
    if result["action"] != "PASS" and not (result.get("response") or "").strip():
        # Verifier flagged a problem but gave no usable replacement text —
        # safer to pass the original response through than show nothing.
        result["action"] = "PASS"

    return result


_PART_TYPE_AI_CACHE: dict = {}


def detect_part_type_ai(part_number: str, brand: str = "", appliance: str = "") -> str:
    """Fallback when the catalog has no part type for this part number: ask the AI
    (with web search) what kind of part it is. Returns a short lowercase part name
    such as "door shelf bin", or "" when it is not sure."""
    key = re.sub(r"[^A-Z0-9]", "", str(part_number or "").upper())
    if not key:
        return ""
    if key in _PART_TYPE_AI_CACHE:
        return _PART_TYPE_AI_CACHE[key]

    prompt = f"""What kind of appliance part is part number {part_number}?
Brand (may be unknown): {brand or "unknown"}
Appliance (may be unknown): {appliance or "unknown"}
Search the web if needed. Answer with the part's own name only: 1 to 4 words, lowercase, for example "door shelf bin", "drain pump", "water filter". Do not give what it is part of, a brand, or a number. If you are not sure, answer with an empty string.
Return ONLY JSON: {{"part_type": ""}}"""
    try:
        res = openai_client.responses.create(
            model=WEB_SEARCH_MODEL,
            tools=[{"type": "web_search_preview"}],
            input=[{"role": "user", "content": prompt}],
            temperature=0.1,
            max_output_tokens=300,
            timeout=15,
        )
        log_ai_usage(
            res,
            model=WEB_SEARCH_MODEL,
            call_type="detect_part_type",
            prompt=prompt,
            response=getattr(res, "output_text", "") or "",
        )
        raw = ""
        for block in res.output:
            if block.type == "message":
                for content in block.content:
                    if content.type == "output_text":
                        raw += content.text

        log_ai_usage(
            res,
            model=WEB_SEARCH_MODEL,
            call_type="detect_part_type",
            prompt=prompt,
            response=raw,
        )

        m = re.search(r"\{.*?\}", raw, re.S)
        pt = str(json.loads(m.group(0)).get("part_type") or "").strip().lower() if m else ""
        if len(pt) > 40 or re.sub(r"[^A-Z0-9]", "", pt.upper()) == key:
            pt = ""
        _PART_TYPE_AI_CACHE[key] = pt
        logger.info(f"detect_part_type_ai: {part_number} -> '{pt}'")
        return pt
    except Exception as exc:
        logger.warning(f"detect_part_type_ai failed for {part_number}: {exc}")
        return ""