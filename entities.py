
"""
entities.py — Session memory defaults, brand/appliance constants, and entity
extraction / merging / context-switch logic for the OEM Appliance Assistant.
"""

import re
import copy
import logging

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
BRAND_LIST = {
    "acer",
    "aeonair",
    "affinity",
    "air king",
    "airquest",
    "airtouch",
    "aiwa",
    "akai",
    "amana",
    "american standard",
    "apple",
    "apw wyott",
    "arcoaire",
    "armstrong",
    "asus",
    "audiovox",
    "avanti",
    "beko",
    "bertazzoni",
    "bosch",
    "bose",
    "braun",
    "breville",
    "broan",
    "brother",
    "bunn",
    "canon",
    "casio",
    "coleman",
    "comfortmaker",
    "compaq",
    "cuisinart",
    "dacor",
    "daewoo",
    "daikin",
    "danby",
    "dell",
    "delonghi",
    "denon",
    "dewalt",
    "electrolux",
    "emerson",
    "epson",
    "frigidaire",
    "fujitsu",
    "garmin",
    "ge",
    "google",
    "haier",
    "hamilton beach",
    "hisense",
    "hitachi",
    "hobart",
    "honda",
    "hoover",
    "hotpoint",
    "hp",
    "husqvarna",
    "ikea",
    "intel",
    "jbl",
    "jvc",
    "kenmore",
    "kitchenaid",
    "lg",
    "lenovo",
    "lexmark",
    "magic chef",
    "maytag",
    "microsoft",
    "midea",
    "mitsubishi",
    "napoleon",
    "nec",
    "nespresso",
    "nokia",
    "norelco",
    "nutone",
    "panasonic",
    "philips",
    "pioneer",
    "polaroid",
    "rca",
    "ricoh",
    "roper",
    "ryobi",
    "samsung",
    "sanyo",
    "sharp",
    "sony",
    "toshiba",
    "vizio",
    "whirlpool",
    "yamaha",
}

# Sentinel value sent by the frontend when the user taps "Skip"
SKIP_ANSWER = "skip"

DEFAULT_MEMORY: dict = {
    "intent": None,  # troubleshooting | product_search | order_inquiry | fallback
    "stage": "intake",  # intake | diagnose | analyze | recommend_part | refine | show_products
    # order stages: order_ask_name | order_ask_email | order_lookup
    "diagnostic_round": 0,
    "questions_asked": [],  # tracks question text already surfaced to avoid repeats
    "qa_history": [],  # tracks list of {"question": str, "answer": str} pairs
    "answers": [],
    "entities": {
        "appliance": None,
        "brand": None,
        "model_number": None,
        "part_type": [],
        "part_number": None,
    },
    "symptoms": [],
    "preview_causes": [],  # likely-causes list shown in the left panel before a model is known
    "preview_key": None,  # "appliance|symptom" the list was built for (avoids repeat AI calls)
    # NOTE: model→parts resolution is cached process-wide in algolia.py
    # (prefetch_parts_for_model / get_parts_for_model_blocking), not here —
    # it depends only on the model number, so every session benefits from
    # one warm, not just the session that first looked it up.
    # ── Order-inquiry fields ──────────────────────────────────────────────────
    "order_customer_name": None,
    "order_customer_email": None,
    "order_price": None,
    # ── Context-switch handshake ──────────────────────────────────────────────
    "pending_context_switch": None,  # None | dict (see detect_context_switch)
    # ── Pending-question tracking (for AI-context-aware entity extraction) ────
    "pending_question": None,  # str | None — the last question posed to the user, still unanswered
    "pending_options": [],  # list[str] — options shown alongside pending_question (minus "Other"/"Skip")
    "awaiting_field": None,  # str | None — which entities field pending_question was trying to fill
    # ── AI Decision Engine fields ─────────────────────────────────────────────
    "goal": None,  # find_part | diagnose_issue | check_compatibility | check_order | general_help
    "entity_status": {
        "appliance": "unknown",  # unknown | provided | verified | unavailable | inferred
        "brand": "unknown",
        "model_number": "unknown",
        "part_type": "unknown",
        "part_number": "unknown",
    },
    "user_constraints": [],  # e.g. ["model_number_unavailable", "label_unreadable"]
    "attempts": [],  # list of {"action": str, "field": str, "timestamp": ...} to prevent loops
    "decision": None,  # last validated output from AI Decision Engine
}

# ---------------------------------------------------------------------------
UNIVERSAL_PARTS: set[str] = {
    "power cord",
    "cord",
    "power cable",
    "power wire",
    "plug",
    "electric cord",
    "wire harness",
    "harness",
    "wire",
    "wiring",
    "wire connector",
    "fuse",
    "thermal fuse",
    "inline fuse",
    "screw",
    "bolt",
    "nut",
    "washer",
    "clip",
    "clamp",
    "bracket",
    "mount",
    "mounting bracket",
    "knob",
    "dial",
    "button",
    "switch",
    "relay",
    "overload",
    "capacitor",
    "timer",
    "control board",
    "board",
    "main board",
    "display board",
    "module",
    "circuit board",
    "sensor",
    "thermistor",
    "temperature sensor",
    "probe",
    "terminal",
    "terminal block",
    "foot",
    "leg",
    "leveling leg",
    "levelling leg",
    "glide",
    "handle",
    "door handle",
    "seal",
    "gasket",
    "door gasket",
    "light bulb",
    "bulb",
    "lamp",
    "light",
    "touch up paint",
    "paint",
    "manual",
    "user manual",
    "filter",
    "hose",
    "drain hose",
    "fill hose",
    "pipe",
    "tube",
    "tubing",
}

# ---------------------------------------------------------------------------
# Appliance <-> Part-type compatibility map
# ---------------------------------------------------------------------------
APPLIANCE_PART_COMPATIBILITY: dict[str, set[str]] = {
    "refrigerator": {
        "water filter",
        "air filter",
        "ice maker",
        "compressor",
        "thermostat",
        "door gasket",
        "gasket",
        "fan motor",
        "evaporator fan motor",
        "condenser fan motor",
        "water inlet valve",
        "door shelf",
        "shelf",
        "crisper drawer",
        "drawer",
        "light bulb",
        "defrost heater",
        "defrost thermostat",
        "temperature sensor",
        "start relay",
        "capacitor",
        "door hinge",
        "hinge",
        "shelf bracket",
        "ice bin",
        "basket",
        "freezer basket",
        "dispenser",
        "control board",
        "defrost timer",
        "timer",
        "handle",
        "door handle",
        "cold control",
        "overload",
        "wire harness",
        "harness",
        "filter",
        "water line",
        "ice dispenser",
        "auger",
        "auger motor",
        "fan blade",
        "drain pan",
        "drip pan",
        "power cord",
        "power cable",
        "cord",
    },
    "dishwasher": {
        "drain pump",
        "wash pump",
        "spray arm",
        "door gasket",
        "gasket",
        "door latch",
        "control board",
        "water inlet valve",
        "heating element",
        "thermostat",
        "timer",
        "rack",
        "roller",
        "basket",
        "detergent dispenser",
        "float switch",
        "door spring",
        "door hinge",
        "tub",
        "circulation pump",
        "fill hose",
        "drain hose",
        "hose",
        "chopper",
        "impeller",
        "sump",
        "door seal",
        "tine",
        "rack slide",
        "wheel",
        "power cord",
        "power cable",
        "cord",
    },
    "washer": {
        "drain pump",
        "water inlet valve",
        "door gasket",
        "gasket",
        "belt",
        "motor",
        "lid switch",
        "door latch",
        "control board",
        "agitator",
        "suspension rod",
        "shock absorber",
        "bearing",
        "seal",
        "tub",
        "drum",
        "capacitor",
        "pressure switch",
        "timer",
        "clutch",
        "coupler",
        "fill hose",
        "drain hose",
        "hose",
        "stator",
        "rotor",
        "shift actuator",
        "actuator",
        "power cord",
        "power cable",
        "cord",
        "pleirs",
    },
    "dryer": {
        "heating element",
        "thermal fuse",
        "thermostat",
        "belt",
        "drum roller",
        "idler pulley",
        "motor",
        "door gasket",
        "gasket",
        "door switch",
        "control board",
        "moisture sensor",
        "igniter",
        "gas valve",
        "drum seal",
        "lint filter",
        "filter",
        "vent",
        "vent hose",
        "blower wheel",
        "wheel",
        "felt seal",
        "seal",
        "power cord",
        "power cable",
        "cord",
        "power cord kit",
        "terminal block",
    },
    "oven": {
        "heating element",
        "bake element",
        "broil element",
        "thermostat",
        "igniter",
        "door gasket",
        "gasket",
        "door hinge",
        "control board",
        "temperature sensor",
        "door spring",
        "oven rack",
        "rack",
        "burner cap",
        "burner grate",
        "gas valve",
        "door glass",
        "probe",
        "power cord",
        "power cable",
        "cord",
        "power cord kit",
        "terminal block",
    },
    "range": {
        "heating element",
        "bake element",
        "broil element",
        "thermostat",
        "igniter",
        "door gasket",
        "gasket",
        "door hinge",
        "control board",
        "temperature sensor",
        "burner cap",
        "burner grate",
        "gas valve",
        "drip pan",
        "coil element",
        "surface element",
        "knob",
        "power cord",
        "power cable",
        "cord",
        "power cord kit",
        "terminal block",
    },
    "microwave": {
        "magnetron",
        "diode",
        "capacitor",
        "door switch",
        "turntable motor",
        "turntable tray",
        "turntable",
        "control board",
        "fan motor",
        "light bulb",
        "door gasket",
        "waveguide cover",
        "high voltage transformer",
        "fuse",
        "latch",
        "power cord",
        "power cable",
        "cord",
    },
    "freezer": {
        "compressor",
        "thermostat",
        "door gasket",
        "gasket",
        "fan motor",
        "defrost heater",
        "defrost thermostat",
        "start relay",
        "control board",
        "door hinge",
        "shelf",
        "basket",
        "key",
        "power cord",
        "power cable",
        "cord",
    },
    "ice maker": {
        "ice maker module",
        "water inlet valve",
        "ice bin",
        "auger motor",
        "evaporator",
        "thermostat",
        "control board",
        "water filter",
        "water line",
        "tubing",
        "power cord",
        "power cable",
        "cord",
    },
    "air conditioner": {
        "compressor",
        "fan motor",
        "capacitor",
        "thermostat",
        "filter",
        "air filter",
        "control board",
        "relay",
        "contactor",
        "evaporator coil",
        "condenser coil",
        "drain pan",
        "drain pump",
        "remote",
        "exhaust hose",
        "power cord",
        "power cable",
        "cord",
    },
    "laptop": {
        "battery",
        "charger",
        "ac adapter",
        "power adapter",
        "power cord",
        "keyboard",
        "screen",
        "display",
        "lcd",
        "hinge",
        "fan",
        "cooling fan",
        "motherboard",
        "system board",
        "dc jack",
        "charging port",
        "ram",
        "memory",
        "ssd",
        "hard drive",
        "trackpad",
        "touchpad",
        "speaker",
        "webcam",
        "bezel",
        "bottom cover",
    },
    "desktop": {
        "power supply",
        "motherboard",
        "system board",
        "cooling fan",
        "fan",
        "ram",
        "memory",
        "ssd",
        "hard drive",
        "power cord",
        "graphics card",
        "heatsink",
    },
    "monitor": {
        "power board",
        "power cord",
        "ac adapter",
        "main board",
        "stand",
        "lcd panel",
        "screen",
        "display",
        "hdmi cable",
        "displayport cable",
        "button board",
    },
    "tablet": {
        "battery",
        "charger",
        "ac adapter",
        "screen",
        "display",
        "charging port",
        "speaker",
        "power button",
        "keyboard",
    },
    "chromebook": {
        "battery",
        "charger",
        "ac adapter",
        "keyboard",
        "screen",
        "display",
        "hinge",
        "touchpad",
        "charging port",
        "motherboard",
        "system board",
        "speaker",
    },
    "tv": {
        "power board",
        "power supply board",
        "main board",
        "t-con board",
        "led backlight strip",
        "backlight",
        "remote",
        "remote control",
        "stand",
        "power cord",
        "speaker",
        "ir sensor",
    },
    "television": {
        "power board",
        "power supply board",
        "main board",
        "t-con board",
        "led backlight strip",
        "backlight",
        "remote",
        "remote control",
        "stand",
        "power cord",
        "speaker",
    },
    "audio": {
        "remote",
        "remote control",
        "power cord",
        "ac adapter",
        "speaker",
        "amplifier board",
        "hdmi board",
        "cable",
    },
    "camera": {
        "battery",
        "charger",
        "lens",
        "ac adapter",
        "usb cable",
        "viewfinder",
        "lcd screen",
        "door cover",
    },
}


# ---------------------------------------------------------------------------
# Brand validation / alphanumeric code detection
# ---------------------------------------------------------------------------
def validate_brand(message: str) -> str | None:
    """
    Whole-word brand match against BRAND_LIST.

    NOTE: previously this used a plain substring check (`brand in msg`), which
    caused false positives like matching brand "ge" inside the word
    "refrigerator" (...refri-GE-rator...), or "lg" inside other words. That
    made the assistant silently default/override the brand to "ge" on almost
    any refrigerator message. Word-boundary regex matching fixes this.

    Brands are checked longest-first so multi-word brands (e.g. "american
    standard") take priority over any shorter brand that might otherwise
    match a substring of them.
    """
    msg = message.lower()
    for brand in sorted(BRAND_LIST, key=len, reverse=True):
        if re.search(r"\b" + re.escape(brand) + r"\b", msg):
            return brand
    return None


def detect_appliance_mention(message: str) -> str | None:
    """
    Whole-word appliance match against the known appliance keys
    (APPLIANCE_PART_COMPATIBILITY). Mirrors validate_brand(): cheap, local,
    no AI call. Used to decide — BEFORE any short-circuit to Algolia — whether
    the current message introduces appliance context that didn't exist before.

    Checked longest-first so multi-word appliances (e.g. "air conditioner",
    "ice maker") take priority over any shorter appliance name that might
    otherwise match a substring of them.
    """
    msg = message.lower()
    for appliance in sorted(APPLIANCE_PART_COMPATIBILITY.keys(), key=len, reverse=True):
        if re.search(r"\b" + re.escape(appliance) + r"\b", msg):
            return appliance
    return None


_SHORT_NON_CODE_TOKENS = {
    "1ST", "2ND", "3RD", "4TH", "5TH", "6TH", "7TH", "8TH", "9TH",
    "2D", "3D", "4K", "8K", "10K", "HD", "4G", "5G", "AC", "DC",
    "TV", "CD", "PC", "DVD", "USB", "LED", "LCD", "OK", "NO",
    "12V", "24V", "110V", "120V", "220V", "240V",
    "5W", "10W", "15W", "20W", "25W", "50W", "60W", "100W",
    "50HZ", "60HZ", "24H", "48H",
}


def detect_alphanumeric_codes(user_message: str, awaiting_model: bool = False) -> dict:
    """
    Regex-based detection of potential part/model codes.
    Returns raw detections to be verified by Algolia.
    When the message holds 2+ codes, they are also returned in order under
    "candidates" so verify_with_algolia can classify each one.
    """
    matches = list(re.finditer(r"\b[A-Za-z0-9\-\/]{2,}\b", user_message))
    detected: dict = {"model_number": None, "part_number": None}
    candidates: list = []

    # Known OEM part number patterns (e.g. DC97-20620A, DA29-00020B, WPW10190965, etc.)
    _OEM_PART_RE = re.compile(
        r"^(?:(?:DA|DC|DE|DG|BN|AH|DB)\d{2}[A-Za-z0-9\-]|"
        r"(?:WR|WD|WB|WH|WE|WS|WJ)\d{2}[A-Za-z0-9]|"
        r"(?:WP|W10|W11)\d{6,}|"
        r"(?:AGU|EBR|MBL|MAN|COV|ACQ|MDX|ABT|AJU|EAU|EBR)\d{6,})",
        re.IGNORECASE,
    )

    for m in matches:
        word = m.group(0)
        # label words ("Model Number :", "Part Number :") are not codes
        if word.lower() in ("number", "numbers", "model", "models", "appliance", "type", "brand"):
            continue
        prefix_text = user_message[: m.start()].strip().lower()
        has_digits = any(c.isdigit() for c in word)
        has_alpha = any(c.isalpha() for c in word)
        has_upper = any(c.isupper() for c in word)

        # Context indicators in the text immediately before the word
        is_labeled_part = bool(
            re.search(
                r"\b(?:part\s*(?:#|no\.?|number)?|sku|item\s*#?|p\/?n)\s*[:#]?\s*$",
                prefix_text,
            )
        )
        is_labeled_model = bool(
            re.search(
                r"\b(?:model\s*(?:#|no\.?|number)?|mod\b|mod\s*[:#])\s*[:#]?\s*$",
                prefix_text,
            )
        )

        # Short 2-4 char tokens (e.g. Sony '2MH', '6W', '5M7', 'Y470') are accepted
        # only when labeled OR when they have digits + uppercase letters and aren't
        # common electrical ratings/resolutions/ordinals (4K, 12V, 2nd, etc.).
        if len(word) < 5:
            if word.upper() in _SHORT_NON_CODE_TOKENS:
                continue
            if not (is_labeled_part or is_labeled_model):
                if not (has_digits and has_upper):
                    continue

        # A label ("part ...", "model ...") only makes the next word a code when the
        # word itself looks like a code. Plain words such as "compatible" or
        # "available" are not codes.
        if (is_labeled_part or is_labeled_model) and not (
            has_digits or word.isupper() or "-" in word or "/" in word
        ):
            continue

        if is_labeled_part:
            detected["part_number"] = word
            candidates.append(word)
        elif is_labeled_model:
            detected["model_number"] = word
            candidates.append(word)
        elif _OEM_PART_RE.match(word):
            detected["part_number"] = word
            candidates.append(word)
        elif has_digits and has_alpha:
            detected["model_number"] = word
            candidates.append(word)
        elif (word.isdigit() and len(word) >= 6) or (
            "-" in word
            and sum(c.isdigit() for c in word) >= 6
            and re.fullmatch(r"\d+(?:-\d+)+", word)
        ):
            detected["part_number"] = word
            candidates.append(word)

    # Bot just asked for the model number and the whole reply is one code-like
    # token with no digits (e.g. "REFUS/SVC", "OA"): still try it as a model.
    if awaiting_model and not detected["model_number"] and not detected["part_number"]:
        _msg = user_message.strip()
        if (
            re.fullmatch(r"[A-Za-z0-9\-\/]{2,30}", _msg)
            and _msg.upper() not in _SHORT_NON_CODE_TOKENS
            and (_msg.isupper() or "/" in _msg or "-" in _msg)
        ):
            detected["model_number"] = _msg
            candidates.append(_msg)

    if len(candidates) > 1:
        detected["candidates"] = candidates
    return detected


def ensure_default_memory_fields(memory: dict) -> dict:
    """Ensures memory dict contains all AI Decision Engine fields."""
    if "symptoms" not in memory or not isinstance(memory["symptoms"], list):
        memory["symptoms"] = []
    if "questions_asked" not in memory or not isinstance(
        memory["questions_asked"], list
    ):
        memory["questions_asked"] = []
    if "qa_history" not in memory or not isinstance(memory["qa_history"], list):
        memory["qa_history"] = []
    if "goal" not in memory:
        memory["goal"] = None
    if "entity_status" not in memory or not isinstance(memory["entity_status"], dict):
        memory["entity_status"] = {
            "appliance": "unknown",
            "brand": "unknown",
            "model_number": "unknown",
            "part_type": "unknown",
            "part_number": "unknown",
        }
    else:
        for k, v in (memory.get("entities") or {}).items():
            if k in memory["entity_status"] and memory["entity_status"][k] == "unknown":
                if v:
                    memory["entity_status"][k] = "provided"
    if "user_constraints" not in memory or not isinstance(
        memory["user_constraints"], list
    ):
        memory["user_constraints"] = []
    if "attempts" not in memory or not isinstance(memory["attempts"], list):
        memory["attempts"] = []
    if "decision" not in memory:
        memory["decision"] = None
    return memory


def apply_controlled_entity_updates(
    memory: dict,
    entity_updates: dict | None = None,
    status_updates: dict | None = None,
    user_constraints: list | None = None,
    goal: str | None = None,
    decision: dict | None = None,
) -> dict:
    """
    Controlled entity-update mechanism using SET, CLEAR, and KEEP.
    Does NOT let AI directly mutate memory structure; validates action per entity field.
    Also syncs memory['entity_status'], memory['user_constraints'], memory['goal'], and memory['decision'].
    """
    memory = ensure_default_memory_fields(memory)

    if goal:
        memory["goal"] = goal

    if decision:
        memory["decision"] = decision

    if user_constraints:
        for c in user_constraints:
            if c and c not in memory["user_constraints"]:
                memory["user_constraints"].append(c)

    if entity_updates and isinstance(entity_updates, dict):
        for field, item in entity_updates.items():
            if field not in memory["entities"]:
                continue

            action = "KEEP"
            val = None

            if isinstance(item, dict):
                action = item.get("action", "KEEP").upper()
                val = item.get("value")
            elif item is None:
                action = "KEEP"
            else:
                action = "SET"
                val = item

            if action == "CLEAR":
                if field == "part_type":
                    memory["entities"]["part_type"] = []
                else:
                    memory["entities"][field] = None
                memory["entity_status"][field] = "unknown"
                logger.info(f"Controlled Entity Update: CLEAR {field}")

            elif action == "SET":
                if field == "part_type":
                    if not val:
                        pt_list = []
                    elif isinstance(val, str):
                        pt_list = [val.strip()]
                    elif isinstance(val, list):
                        pt_list = [str(p).strip() for p in val if p]
                    else:
                        pt_list = [str(val).strip()]
                    memory["entities"]["part_type"] = list(dict.fromkeys(pt_list))
                else:
                    memory["entities"][field] = str(val).strip() if val else None

                if memory["entities"][field]:
                    memory["entity_status"][field] = "provided"
                else:
                    memory["entity_status"][field] = "unknown"
                logger.info(
                    f"Controlled Entity Update: SET {field} = {memory['entities'][field]}"
                )

            elif action == "KEEP":
                pass

    if status_updates and isinstance(status_updates, dict):
        valid_statuses = {"unknown", "provided", "verified", "unavailable", "inferred"}
        for field, st in status_updates.items():
            if field in memory["entity_status"] and st in valid_statuses:
                memory["entity_status"][field] = st
                logger.info(f"Entity status updated: {field} -> {st}")

    return memory


def is_same_part_type(pt1: str, pt2: str) -> bool:
    """Checks whether two part type strings refer to the same part type or if
    one is an abbreviation / subset / plural of the other (e.g. 'filter' vs
    'water filter', 'handle' vs 'door handle', 'shelf' vs 'shelves')."""
    if not pt1 or not pt2:
        return False
    s1 = str(pt1).strip().lower().rstrip("s")
    s2 = str(pt2).strip().lower().rstrip("s")
    if s1 == s2:
        return True
    if s1.endswith("shelve") and s2.endswith("shelf"):
        return True
    if s2.endswith("shelve") and s1.endswith("shelf"):
        return True

    w1 = {w.rstrip("s") for w in s1.split()}
    w2 = {w.rstrip("s") for w in s2.split()}
    ignore = {"replacement", "part", "parts", "genuine", "oem", "assembly"}
    w1 -= ignore
    w2 -= ignore
    if not w1 or not w2:
        return False

    if w1 <= w2 or w2 <= w1:
        # Check opposing modifiers (e.g. air filter vs water filter, inlet vs drain pump)
        opposing = [
            ({"air"}, {"water"}),
            ({"inlet"}, {"drain"}),
            ({"upper"}, {"lower"}),
            ({"freezer"}, {"refrigerator", "fridge"}),
            ({"evaporator"}, {"condenser"}),
        ]
        for opt_a, opt_b in opposing:
            if (w1 & opt_a and w2 & opt_b) or (w1 & opt_b and w2 & opt_a):
                return False
        return True
    return False


def merge_entities(memory: dict, new_data: dict, source: str = "ai") -> dict:
    """
    source:
        - "verified" → trusted (Algolia)
        - "ai"       → unverified extraction

    Writing rules per field:
        symptom    – always appended (never overwritten)
        part_type  – accumulated (AI-safe)
        appliance  – written freely by AI; update if a new value arrives
        brand      – written freely by AI; update if a new value arrives
        model_number / part_number – written if source is verified or key missing
    """

    for key, value in new_data.items():
        if not value:
            continue

        if key == "symptom":
            if value not in memory["symptoms"]:
                memory["symptoms"].append(value)

        elif key == "part_type":
            incoming = [value] if isinstance(value, str) else value
            existing_pt = memory["entities"].get("part_type") or []
            if isinstance(existing_pt, str):
                existing_pt = [existing_pt]
            # A part_number locked in from an earlier turn only applies to
            # the specific part the user named then. If they're now asking
            # about a different part_type, that old part_number is stale —
            # clear it so the search broadens (MODEL/GENERAL route) instead
            # of silently re-returning the same old SKU.
            # If incoming is just a more general mention of an already held specific part
            # (e.g. incoming=['filter'] while existing_pt=['water filter']), keep the specific one.
            merged_pts = []
            for inc in incoming:
                inc_clean = str(inc).strip()
                matched_specific = None
                for ext in existing_pt:
                    if is_same_part_type(inc_clean, ext) and len(ext.split()) > len(inc_clean.split()):
                        matched_specific = ext
                        break
                if matched_specific:
                    merged_pts.append(matched_specific)
                else:
                    merged_pts.append(inc_clean)
            incoming = merged_pts

            if (
                existing_pt
                and not all(any(is_same_part_type(p, e) for e in existing_pt) for p in incoming)
                and memory["entities"].get("part_number")
            ):
                logger.info(
                    f"part_type changed from {existing_pt} to {incoming} — "
                    f"clearing stale part_number {memory['entities'].get('part_number')!r}."
                )
                memory["entities"]["part_number"] = None
            memory["entities"]["part_type"] = list(dict.fromkeys(incoming))

        elif key == "appliance":
            existing_appliance = memory["entities"].get("appliance")
            if existing_appliance and existing_appliance.lower() != value.lower():
                logger.info(
                    f"Appliance changed from '{existing_appliance}' to '{value}' — clearing stale model_number, part_number, part_type, and symptoms."
                )
                memory["entities"]["model_number"] = None
                memory["entities"]["part_number"] = None
                memory["entities"]["part_type"] = []
                memory["symptoms"] = []
                memory["diagnostic_round"] = 0
                memory["questions_asked"] = []
                memory["answers"] = []
                memory["stage"] = "intake"
            memory["entities"]["appliance"] = value

        elif key == "brand":
            existing_brand = memory["entities"].get("brand")
            if existing_brand and existing_brand.lower() != value.lower():
                logger.info(
                    f"Brand changed from '{existing_brand}' to '{value}' — clearing stale model_number and part_number."
                )
                memory["entities"]["model_number"] = None
                memory["entities"]["part_number"] = None
            memory["entities"]["brand"] = value

        else:
            if source == "verified":
                memory["entities"][key] = value
            elif key in memory["entities"] and not memory["entities"].get(key):
                memory["entities"][key] = value

    return memory


# ---------------------------------------------------------------------------
# Context switch detection
# ---------------------------------------------------------------------------
def check_part_appliance_compatibility(
    appliance: str | None, part_types: list[str]
) -> list[str]:
    if not appliance or not part_types:
        return []

    appliance_key = appliance.strip().lower()
    valid_parts = APPLIANCE_PART_COMPATIBILITY.get(appliance_key)

    if valid_parts is None:
        return []

    incompatible = []
    for pt in part_types:
        pt_lower = pt.strip().lower()
        is_universal = any(u in pt_lower or pt_lower in u for u in UNIVERSAL_PARTS)
        if is_universal:
            continue

        is_compatible = any(
            pt_lower in valid.lower() or valid.lower() in pt_lower
            for valid in valid_parts
        )
        if not is_compatible:
            incompatible.append(pt)

    return incompatible


def filter_parts_by_appliance(appliance: str | None, parts: list[str]) -> list[str]:
    """Return only parts that are compatible with the appliance."""
    if not appliance or not parts:
        return parts or []

    appliance_key = appliance.strip().lower()
    valid_parts = APPLIANCE_PART_COMPATIBILITY.get(appliance_key)
    if valid_parts is None:
        return parts

    compatible = []
    for pt in parts:
        pt_lower = pt.strip().lower()
        is_universal = any(u in pt_lower or pt_lower in u for u in UNIVERSAL_PARTS)
        is_compatible = is_universal or any(
            pt_lower in valid.lower() or valid.lower() in pt_lower
            for valid in valid_parts
        )
        if is_compatible:
            compatible.append(pt)
        else:
            logger.warning(
                f"Filtered out incompatible part '{pt}' for appliance '{appliance}'"
            )
    return compatible


def infer_awaiting_field(
    entities: dict, question_text: str | None = None
) -> str | None:
    """
    Best-effort guess at which single entities field the app's last
    question was trying to fill, preferring explicit cues in `question_text`
    before falling back to priority-rule inference on `entities`.
    """
    q = str(question_text or "").strip().lower()
    if q:
        if re.search(r"\bmodel\s*(?:number|no\.?|#)?\b", q):
            return "model_number"
        if re.search(r"\bpart\s*(?:number|no\.?|#)\b", q):
            return "part_number"
        if re.search(r"\b(?:which|what)\s+part(?:\s+type)?\b|\bpart\s+type\b", q):
            return "part_type"
        if re.search(r"\b(?:which|what)\s+brand\b|\bbrand\b", q) and "model" not in q:
            return "brand"
        if re.search(r"\b(?:which|what)\s+(?:type\s+of\s+)?appliance\b", q):
            return "appliance"

    if entities.get("part_number"):
        return None
    model_known = bool(entities.get("model_number"))
    part_known = bool(entities.get("part_type"))
    if model_known and not part_known:
        return "part_type"
    if part_known and not model_known:
        return "model_number"
    if not entities.get("appliance"):
        return "appliance"
    if not entities.get("brand"):
        return "brand"
    if not model_known:
        return "model_number"
    return None


# ---------------------------------------------------------------------------
# "I don't have the model number" handling (deterministic - no AI call)
# ---------------------------------------------------------------------------
NO_MODEL_CONSTRAINT = "model_number_unavailable"

_NEG = r"(?:do(?:es)?\s*n(?:o|')?t|cannot|can\s*not|can'?t|cant|unable\s+to|not\s+able\s+to|couldn'?t|could\s+not|haven'?t|have\s+not|havent|never\s+had)"

_NO_MODEL_PATTERNS = [
    # "I don't have / know / can't find ... model | label | plate | sticker"
    _NEG
    + r"\s+(?:have|know|find|see|locate|read|get|remember|got|seem\s+to\s+find)\b[^.?!]{0,40}\b(?:model|label|plate|sticker|tag)\b",
    # "no model number", "no idea about the model"
    r"\bno\s+model(?:\s*(?:number|no\.?|#))?\b",
    r"\bno\s+(?:idea|clue)\b[^.?!]{0,30}\bmodel\b",
    # "model number is not available / unknown / missing"
    r"\bmodel(?:\s*(?:number|no\.?|#))?\s+(?:is\s+|was\s+)?(?:not\s+(?:available|visible|readable|there|known|known\s+to\s+me)|unknown|missing|unavailable|n/?a)\b",
    # damaged / unreadable label
    r"\b(?:label|plate|sticker|tag)\b[^.?!]{0,30}\b(?:damaged|scratched|worn|faded|peeled|torn|missing|unreadable|illegible|rubbed|gone|painted|covered)\b",
    r"\b(?:damaged|scratched|worn|faded|peeled|torn|missing|unreadable|illegible)\b[^.?!]{0,20}\b(?:label|plate|sticker|tag)\b",
    # "can't read the rest", "cannot make out the rest", "label starts with ... can't read the rest"
    r"\b(?:can'?t|cannot|unable\s+to)\s+(?:read|make\s+out|see|find|tell)\s+(?:the\s+)?(?:rest|remaining|full|entire|whole)\b",
    r"\b(?:can'?t|cannot|unable\s+to)\s+(?:read|make\s+out|see)\b[^.?!]{0,40}\b(?:rest|label|tag|model)\b",
    r"\bwithout\s+(?:the\s+|a\s+|my\s+)?model\b",
]

# Short replies that only mean "no" when the app has just asked for the model number.
_BARE_NO_REPLY = re.compile(
    r"^\s*(?:no|nope|nah|none|n/?a|unknown|not\s+sure|no\s+idea|"
    r"(?:i\s+)?"
    + _NEG
    + r"(?:\s+(?:have|know|find|see|read|locate|get|remember)"
    + r"(?:\s+(?:it|that|one|any|this|the\s+model|model(?:\s*(?:number|no\.?|#))?))?)?)"
    r"[\s.!,]*(?:sorry|thanks|though)?[\s.!]*$",
    re.IGNORECASE,
)


def model_number_unavailable(memory: dict) -> bool:
    """True when the user has told us they cannot provide a model number."""
    return NO_MODEL_CONSTRAINT in ((memory or {}).get("user_constraints") or [])


def mark_model_number_unavailable(memory: dict) -> None:
    cons = memory.setdefault("user_constraints", [])
    if not isinstance(cons, list):
        cons = memory["user_constraints"] = []
    if NO_MODEL_CONSTRAINT not in cons:
        cons.append(NO_MODEL_CONSTRAINT)
    status = memory.get("entity_status")
    if isinstance(status, dict):
        status["model_number"] = "unavailable"


def clear_model_number_unavailable(memory: dict) -> None:
    """Forget the 'no model number' state (a model was given/scanned, or the appliance changed)."""
    cons = memory.get("user_constraints")
    if isinstance(cons, list) and NO_MODEL_CONSTRAINT in cons:
        cons[:] = [c for c in cons if c != NO_MODEL_CONSTRAINT]
        status = memory.get("entity_status")
        if isinstance(status, dict) and status.get("model_number") == "unavailable":
            status["model_number"] = "unknown"
    memory.pop("no_model_flow", None)
    memory.pop("no_model_ack", None)
    memory.pop("model_help_pending", None)


def _last_question_was_about_model(memory: dict) -> bool:
    qs = [memory.get("pending_question")]
    asked = memory.get("questions_asked") or []
    if asked:
        qs.append(asked[-1])
    if any(re.search(r"\bmodel\b", str(q or ""), re.I) for q in qs):
        return True
    return memory.get("awaiting_field") == "model_number"


def detect_no_model_number(message: str, memory: dict) -> bool:
    """
    Does this message say the user does not have / cannot find / cannot read
    their model number?  Pure regex so it cannot be talked out of it by an LLM.
    """
    msg = (message or "").strip()
    if not msg:
        return False
    for pat in _NO_MODEL_PATTERNS:
        if re.search(pat, msg, re.IGNORECASE):
            return True
    if _BARE_NO_REPLY.match(msg) and _last_question_was_about_model(memory):
        return True
    return False


def track_pending_question(memory: dict, suggestions: list | None) -> dict:
    """
    Records the question + options just shown to the user (if any), and
    which entities field they're meant to answer, so the NEXT turn's AI
    intent/entity-extraction call can be given explicit pending-question
    context instead of trying to interpret a short reply cold.

    Call this right before returning any response that carries
    `suggestions` with a pending question, and also (with suggestions=[])
    whenever a turn resolves to show_products / a different intent, so
    stale pending-question context doesn't leak into an unrelated turn.
    """
    if suggestions:
        first = suggestions[0] or {}
        memory["pending_question"] = first.get("question")
        memory["pending_options"] = [
            str(o)
            for o in (first.get("options") or [])
            if str(o).strip().lower() not in ("other", "skip")
        ]
    else:
        memory["pending_question"] = None
        memory["pending_options"] = []
    memory["awaiting_field"] = infer_awaiting_field(
        memory.get("entities") or {},
        question_text=memory.get("pending_question"),
    )
    return memory


def detect_context_switch(
    memory: dict, new_entities: dict, user_message: str
) -> dict | None:
    old_entities = memory.get("entities", {})
    has_prior_context = bool(
        old_entities.get("appliance")
        or old_entities.get("brand")
        or old_entities.get("model_number")
        or old_entities.get("part_type")
        or old_entities.get("part_number")
    )

    if not has_prior_context:
        return None

    changes: dict = {}
    switch_type: str | None = None
    incompatible_parts: list[str] = []

    old_model = (old_entities.get("model_number") or "").strip().lower()
    new_model = (new_entities.get("model_number") or "").strip().lower()
    old_part = (old_entities.get("part_number") or "").strip().lower()
    new_part = (new_entities.get("part_number") or "").strip().lower()

    same_model_or_part = bool(
        (old_model and (new_model == old_model or not new_model))
        or (old_part and (new_part == old_part or not new_part))
    )
    has_locked_part = bool((old_part or old_model) and not same_model_or_part)

    old_appliance = (old_entities.get("appliance") or "").strip().lower()
    new_appliance = (new_entities.get("appliance") or "").strip().lower()
    if (
        new_appliance
        and new_appliance != old_appliance
        and (old_appliance or has_locked_part)
    ):
        changes["appliance"] = (old_appliance, new_appliance)
        switch_type = "appliance_change"

    old_brand = (old_entities.get("brand") or "").strip().lower()
    new_brand = (new_entities.get("brand") or "").strip().lower()
    if new_brand and new_brand != old_brand and (old_brand or has_locked_part):
        changes["brand"] = (old_brand, new_brand)
        switch_type = (
            "full_switch" if switch_type == "appliance_change" else "brand_change"
        )

    effective_appliance = new_appliance or old_appliance
    new_parts = new_entities.get("part_type")
    if new_parts:
        if isinstance(new_parts, str):
            new_parts = [new_parts]
        incompatible_parts = check_part_appliance_compatibility(
            effective_appliance, new_parts
        )

    if incompatible_parts and not switch_type:
        switch_type = "part_incompatible"

    if not switch_type and not incompatible_parts:
        return None

    old_ctx_parts = []
    if old_brand:
        old_ctx_parts.append(old_brand.title())
    if old_appliance:
        old_ctx_parts.append(old_appliance)
    old_part_ref = old_entities.get("part_number") or old_entities.get("model_number")
    if old_ctx_parts:
        old_ctx = " ".join(old_ctx_parts)
    elif old_part_ref:
        old_ctx = f"part {old_part_ref}"
    else:
        old_ctx = "your current appliance"

    new_ctx_parts = []
    if changes.get("brand"):
        new_ctx_parts.append(changes["brand"][1].title())
    if changes.get("appliance"):
        new_ctx_parts.append(changes["appliance"][1])
    new_ctx = " ".join(new_ctx_parts)

    if switch_type == "part_incompatible":
        part_list = ", ".join(incompatible_parts)
        effective_appliance_display = effective_appliance or "this appliance"
        message = (
            f"Heads up — a **{part_list}** is not typically found on a **{effective_appliance_display}**. "
            f"Would you like to continue searching for a {part_list} anyway, "
            f"or were you thinking of a different appliance?"
        )
    elif switch_type == "appliance_change":
        message = (
            f"It looks like you've switched from a **{old_ctx}** to a **{new_ctx}**. "
            f"Would you like to start a new search for the {new_ctx}, "
            f"or continue where we left off with the {old_ctx}?"
        )
    elif switch_type == "brand_change":
        old_b = changes["brand"][0]
        old_b_str = f"from **{old_b.title()}** " if old_b else ""
        new_b = changes["brand"][1].title()
        message = (
            f"I noticed the brand changed {old_b_str}to **{new_b}**. "
            f"Would you like to start fresh for the {new_ctx or new_b}, "
            f"or keep the current context?"
        )
    else:  # full_switch
        message = (
            f"It looks like you've switched from a **{old_ctx}** to a **{new_ctx}**. "
            f"Would you like to start a new search for the {new_ctx}, "
            f"or continue with the current context?"
        )

    return {
        "type": switch_type,
        "changed_fields": changes,
        "incompatible_parts": incompatible_parts,
        "new_entities": new_entities,
        "message": message,
        "suggested_action": "continue_or_switch",
    }


def apply_context_switch(memory: dict, switch_info: dict) -> dict:
    new_entities = switch_info.get("new_entities", {})
    changed_fields = switch_info.get("changed_fields", {})
    switch_type = switch_info.get("type")

    current_intent = memory.get("intent") or "troubleshooting"

    if "appliance" in changed_fields or switch_type in (
        "appliance_change",
        "full_switch",
    ):
        memory["entities"] = copy.deepcopy(DEFAULT_MEMORY["entities"])
        memory["stage"] = "diagnose"
        memory["intent"] = current_intent
        memory["diagnostic_round"] = 0
        memory["questions_asked"] = []
        memory["qa_history"] = []
        memory["answers"] = []
        memory["symptoms"] = []
        memory["pending_context_switch"] = None

    elif "brand" in changed_fields or switch_type == "brand_change":
        memory["entities"]["brand"] = None
        memory["entities"]["model_number"] = None
        memory["entities"]["part_number"] = None
        memory["entities"]["part_type"] = None
        # A brand change without a matching new appliance mention means the
        # old appliance can no longer be trusted either (e.g. new brand +
        # unrecognized/unsupported appliance) — clear it so stale values
        # like a previous "clothes washer" don't survive under the new brand.
        if not new_entities.get("appliance"):
            memory["entities"]["appliance"] = None
        memory["stage"] = "diagnose"
        memory["intent"] = current_intent
        memory["questions_asked"] = []
        memory["qa_history"] = []
        memory["symptoms"] = []
        memory["pending_context_switch"] = None

    # Any context switch invalidates whatever question/options were pending
    # before it — the next AI extraction call should not be told "the app
    # was waiting on part_type" using a question that referred to the old
    # appliance/brand.
    memory["pending_question"] = None
    memory["pending_options"] = []
    memory["awaiting_field"] = None

    memory = merge_entities(memory, new_entities, source="ai")

    new_brand = new_entities.get("brand")
    if new_brand and new_brand in BRAND_LIST:
        memory["entities"]["brand"] = new_brand

    return memory


def handle_entity_change_request(user_message: str, memory: dict) -> dict | None:
    """
    Detects explicit requests from the user to change, reset, or switch an entity
    (brand, model_number, appliance, part_type) or start over the conversation completely.

    Returns a response dict if handled, or None if no explicit entity change request.
    """
    msg = user_message.lower().strip()

    # 1. Global Reset / Start Over
    if re.search(
        r"\b(start\s+over|start\s+fresh|reset\s+all|reset\s+chat|clear\s+session|start\s+new\s+chat|reset\s+conversation)\b",
        msg,
    ) or msg in ("reset", "start over", "start fresh"):
        memory["entities"] = copy.deepcopy(DEFAULT_MEMORY["entities"])
        memory["symptoms"] = []
        memory["stage"] = "intake"
        memory["intent"] = None
        memory["diagnostic_round"] = 0
        memory["questions_asked"] = []
        memory["answers"] = []
        memory["pending_context_switch"] = None

        response_text = "Got it! I've reset the conversation. Tell me your appliance issue, model number, brand, or part number."
        return {
            "response": response_text,
            "intent": "product_search",
            "stage": "intake",
            "entity_reset": True,
            "field": "all",
            "suggestions": [
                {
                    "question": "What appliance are you working with?",
                    "options": [
                        "Refrigerator",
                        "Washer",
                        "Dryer",
                        "Dishwasher",
                        "Oven / Range",
                        "Other",
                    ],
                }
            ],
            "products": [],
            "ai_suggestions": [],
            "entities": memory["entities"],
        }

    ALTER_VERBS = r"(?:change|update|modify|alter|switch|replace|edit|reset|different|instead|wrong|incorrect|new|fresh)"

    # 2. Brand Change / Update Request
    is_brand_change = bool(
        re.search(rf"\b{ALTER_VERBS}\s+(?:the|my|this|a|an)?\s*brand\b", msg)
        or re.search(
            r"\b(want|would\s+like)\s+to\s+(?:change|update|modify|alter|switch|replace|edit|reset)\s+(?:the|my|this|a|an)?\s*brand\b",
            msg,
        )
        or re.search(r"\buse\s+(?:a\s+different\s+|another\s+)?brand\b", msg)
        or re.search(r"\bbrand\s+(is\s+)?(wrong|incorrect|different)\b", msg)
    )

    # 3. Model Number Change / Update Request
    is_model_change = bool(
        re.search(
            rf"\b{ALTER_VERBS}\s+(?:the|my|this|a|an)?\s*(model\s*number|model\s*no|model#|model)\b",
            msg,
        )
        or re.search(
            r"\b(want|would\s+like)\s+to\s+(?:change|update|modify|alter|switch|replace|edit|reset)\s+(?:the|my|this|a|an)?\s*(model\s*number|model\s*no|model#|model)\b",
            msg,
        )
        or re.search(r"\buse\s+(?:a\s+different\s+|another\s+)?model\b", msg)
        or re.search(r"\bmodel\s+(is\s+)?(wrong|incorrect|different)\b", msg)
    )

    # 4. Appliance Change / Update Request
    is_appliance_change = bool(
        re.search(
            rf"\b{ALTER_VERBS}\s+(?:the|my|this|a|an)?\s*(appliance|machine|device)\b",
            msg,
        )
        or re.search(
            r"\b(want|would\s+like)\s+to\s+(?:change|update|modify|alter|switch|replace|edit|reset)\s+(?:the|my|this|a|an)?\s*(appliance|machine|device)\b",
            msg,
        )
        or re.search(
            r"\b(change|update|switch|replace|alter|modify)\s+(?:appliance\s+)?(?:to\s+a\s+|to\s+)?(refrigerator|fridge|washer|washing\s+machine|dryer|dishwasher|oven|range|freezer|microwave|ice\s+maker|air\s+conditioner)\b",
            msg,
        )
        or re.search(r"\buse\s+(?:a\s+different\s+|another\s+)?appliance\b", msg)
        or re.search(r"\bappliance\s+(is\s+)?(wrong|incorrect|different)\b", msg)
    )

    # 5. Part Type Change / Update Request
    is_part_change = bool(
        re.search(
            rf"\b{ALTER_VERBS}\s+(?:the|my|this|a|an)?\s*(part\s*type|part|component)\b",
            msg,
        )
        or re.search(
            r"\b(want|would\s+like)\s+to\s+(?:change|update|modify|alter|switch|replace|edit|reset)\s+(?:the|my|this|a|an)?\s*(part\s*type|part|component)\b",
            msg,
        )
        or re.search(r"\buse\s+(?:a\s+different\s+|another\s+)?part\b", msg)
        or re.search(r"\bpart\s+(is\s+)?(wrong|incorrect|different)\b", msg)
    )

    if not (
        is_brand_change or is_model_change or is_appliance_change or is_part_change
    ):
        return None

    # ===== Handle Brand Change =====
    if is_brand_change:
        new_brand = validate_brand(msg)
        if new_brand:
            memory["entities"]["brand"] = new_brand
            memory["entities"]["model_number"] = None
            memory["entities"]["part_number"] = None
            memory["stage"] = "intake"
            response_text = f"Got it! I've updated your brand to **{new_brand.title()}**. What model number or part can I help you find?"
            suggestions = []
        else:
            memory["entities"]["brand"] = None
            memory["entities"]["model_number"] = None
            memory["entities"]["part_number"] = None
            memory["stage"] = "intake"
            response_text = "Sure! What brand is your appliance?"
            suggestions = [
                {
                    "question": "What brand is your appliance?",
                    "options": ["Samsung", "Whirlpool", "GE", "LG", "Maytag", "Other"],
                }
            ]

        return {
            "response": response_text,
            "intent": memory.get("intent") or "product_search",
            "stage": memory.get("stage", "intake"),
            "entity_reset": True,
            "field": "brand",
            "suggestions": suggestions,
            "products": [],
            "ai_suggestions": [],
            "entities": memory["entities"],
        }

    # ===== Handle Model Change =====
    if is_model_change:
        codes = detect_alphanumeric_codes(user_message)
        new_model = codes.get("model_number")
        if new_model:
            memory["entities"]["model_number"] = new_model
            memory["entities"]["part_number"] = None
            response_text = f"Got it! Updated model number to **{new_model}**. What part or issue can I help you find?"
            suggestions = []
        else:
            memory["entities"]["model_number"] = None
            memory["entities"]["part_number"] = None
            response_text = "Sure! What is your appliance's model number?"
            suggestions = []

        return {
            "response": response_text,
            "intent": memory.get("intent") or "product_search",
            "stage": memory.get("stage", "intake"),
            "entity_reset": True,
            "field": "model_number",
            "suggestions": suggestions,
            "products": [],
            "ai_suggestions": [],
            "entities": memory["entities"],
        }

    # ===== Handle Appliance Change =====
    if is_appliance_change:
        new_appliance = detect_appliance_mention(msg)
        if new_appliance:
            memory["entities"] = copy.deepcopy(DEFAULT_MEMORY["entities"])
            memory["entities"]["appliance"] = new_appliance
            memory["symptoms"] = []
            memory["stage"] = "intake"
            memory["intent"] = None
            response_text = f"Got it! Switched appliance to **{new_appliance.title()}**. What brand, model number, or issue can I help you with?"
            suggestions = []
        else:
            memory["entities"] = copy.deepcopy(DEFAULT_MEMORY["entities"])
            memory["symptoms"] = []
            memory["stage"] = "intake"
            memory["intent"] = None
            response_text = "Sure! What appliance type are you working with?"
            suggestions = [
                {
                    "question": "What appliance type are you working with?",
                    "options": [
                        "Refrigerator",
                        "Washer",
                        "Dryer",
                        "Dishwasher",
                        "Oven / Range",
                        "Other",
                    ],
                }
            ]

        return {
            "response": response_text,
            "intent": "product_search",
            "stage": "intake",
            "entity_reset": True,
            "field": "appliance",
            "suggestions": suggestions,
            "products": [],
            "ai_suggestions": [],
            "entities": memory["entities"],
        }

    # ===== Handle Part Type Change =====
    if is_part_change:
        memory["entities"]["part_type"] = []
        memory["symptoms"] = []

        part_suggestions_map = {
            "refrigerator": [
                "Water Filter",
                "Ice Maker",
                "Door Gasket",
                "Compressor",
                "Fan Motor",
                "Other",
            ],
            "dishwasher": [
                "Drain Pump",
                "Spray Arm",
                "Door Gasket",
                "Door Latch",
                "Control Board",
                "Other",
            ],
            "washer": [
                "Drain Pump",
                "Water Inlet Valve",
                "Belt",
                "Door Gasket",
                "Motor",
                "Other",
            ],
            "dryer": [
                "Heating Element",
                "Thermal Fuse",
                "Belt",
                "Drum Roller",
                "Thermostat",
                "Motor",
                "Other",
            ],
            "oven": [
                "Heating Element",
                "Thermostat",
                "Door Gasket",
                "Igniter",
                "Control Board",
                "Other",
            ],
            "range": [
                "Heating Element",
                "Igniter",
                "Burner Cap",
                "Control Board",
                "Thermostat",
                "Other",
            ],
            "microwave": [
                "Magnetron",
                "Door Switch",
                "Turntable Motor",
                "Control Board",
                "Capacitor",
                "Other",
            ],
            "freezer": [
                "Compressor",
                "Door Gasket",
                "Thermostat",
                "Fan Motor",
                "Defrost Heater",
                "Other",
            ],
        }
        appliance = (memory["entities"].get("appliance") or "").strip().lower()
        opts = part_suggestions_map.get(appliance)

        if opts:
            response_text = (
                f"Sure! What part type do you need for your {appliance.title()}?"
            )
            suggestions = [
                {
                    "question": f"What part type do you need for your {appliance.title()}?",
                    "options": opts,
                }
            ]
        else:
            response_text = "Sure! What part type or symptom are you looking for?"
            suggestions = []

        return {
            "response": response_text,
            "intent": memory.get("intent") or "product_search",
            "stage": memory.get("stage", "intake"),
            "entity_reset": True,
            "field": "part_type",
            "suggestions": suggestions,
            "products": [],
            "ai_suggestions": [],
            "entities": memory["entities"],
        }

    return None
