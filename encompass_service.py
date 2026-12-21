"""
encompass_service.py — Encompass inventory/availability lookups.
"""

import os
import re
from dotenv import load_dotenv
import logging
import requests
from concurrent.futures import ThreadPoolExecutor
from config import Config

load_dotenv()

logger = logging.getLogger(__name__)

ENCOMPASS_URL = Config.ENCOMPASS_URL
JSONUSER = os.getenv("JSONUSER")
JSONPASSWORD = os.getenv("JSONPASSWORD")
CUSTOMERNUMBER = os.getenv("CUSTOMERNUMBER")
CUSTOMERPASSWORD = os.getenv("CUSTOMERPASSWORD")


# ===========================================================================
# ENCOMPASS AVAILABILITY
# ===========================================================================


def get_encompass_availability(barcode: str, catalog_sku: str = "") -> dict:
    try:
        payload = {
            "settings": {
                "jsonUser": JSONUSER,
                "jsonPassword": JSONPASSWORD,
                "customerNumber": CUSTOMERNUMBER,
                "customerPassword": CUSTOMERPASSWORD,
                "userCountryCode": "US",
                "displayCurrencyCode": "USD",
                "remoteIPAddress": "0.0.0.0",
                "serverName": "simplyparts.com",
                "programName": "JSON.WEB.ITEM.INFORMATION",
            },
            "data": {"basePN": str(barcode)},
        }
        res = requests.post(ENCOMPASS_URL, json=payload, timeout=5)
        item = res.json().get("data", {})

        top_base_pn = str(item.get("basePN", "") or "")
        top_part_num = str(item.get("partNumber", "") or "")
        qty = int(item.get("availableQuantity", 0))
        eta_raw = (item.get("partETA") or "").strip().lower()
        eta_original = item.get("partETA")

        repl_mfg_obj = item.get("manufacturer") or {}
        repl_mfg_name = str(repl_mfg_obj.get("name", "") or "")

        orig_obj = item.get("originalPart") or {}
        orig_base_pn = str(orig_obj.get("basePN", "") or "")
        orig_part_num = str(orig_obj.get("partNumber", "") or "")
        orig_mfg_name = str(orig_obj.get("manufacturerName", "") or "")

        is_substituted = bool(
            (orig_base_pn and top_base_pn != orig_base_pn)
            or (top_base_pn and top_base_pn != str(barcode))
        )

        if is_substituted:
            effective_orig_sku = catalog_sku or orig_part_num
            is_same_part_number = bool(
                top_part_num
                and effective_orig_sku
                and top_part_num.strip().upper() == effective_orig_sku.strip().upper()
            )

            if is_same_part_number and repl_mfg_name:
                substitute_part = f"{repl_mfg_name} {top_part_num}".strip()
            else:
                substitute_part = top_part_num or top_base_pn

            repl_available = qty > 0

            if repl_available:
                status = "substitute_available"
            elif "no longer available" in eta_raw:
                status = "substitute_out_of_stock"
            elif eta_raw:
                status = "substitute_backorder"
            else:
                status = "substitute_out_of_stock"

            repl_handle = ""
            if repl_mfg_name and top_part_num:
                mfg_slug = re.sub(r"[^a-z0-9]+", "-", repl_mfg_name.lower()).strip("-")
                pn_slug = re.sub(r"[^a-z0-9]+", "-", top_part_num.lower()).strip("-")
                repl_handle = f"{mfg_slug}-{pn_slug}"

            repl_price = None
            if top_part_num:
                try:
                    from shopify_service import search_by_part_number

                    hits = search_by_part_number(top_part_num)
                    for h in hits:
                        vendor = str(h.get("vendor") or "").strip().lower()
                        if repl_mfg_name and repl_mfg_name.lower() in vendor:
                            repl_price = h.get("price")
                            break
                    if not repl_price:
                        for h in hits:
                            if h.get("price") and float(h.get("price")) > 0:
                                repl_price = h.get("price")
                                break
                except Exception as ex:
                    logger.warning(
                        f"Could not fetch replacement price for {top_part_num}: {ex}"
                    )

            return {
                "status": status,
                "is_substituted": True,
                "original_part_number": orig_part_num or catalog_sku,
                "original_base_pin": orig_base_pn or str(barcode),
                "original_manufacturer": orig_mfg_name,
                "replacement_part_number": top_part_num,
                "replacement_base_pin": top_base_pn,
                "replacement_manufacturer": repl_mfg_name,
                "replacement_handle": repl_handle,
                "replacement_url": (
                    f"{Config.get_shopify_config()['public_url']}/products/{repl_handle}"
                    if repl_handle
                    else ""
                ),
                "replacement_price": repl_price,
                "replacement_qty": qty,
                "replacement_eta": eta_original,
                "replacement_available": repl_available,
                "is_same_part_number": is_same_part_number,
                "substitute_part": substitute_part,
                "substitute": substitute_part,
                "qty": qty,
                "eta": eta_original,
                "message": (
                    f"Original part unavailable. Replacement {substitute_part} is "
                    f"{'in stock' if repl_available else 'on backorder'}."
                ),
            }

        if qty > 0:
            return {
                "status": "in_stock",
                "qty": qty,
                "eta": eta_original,
                "is_substituted": False,
            }

        if "no longer available" in eta_raw:
            return {"status": "out_of_stock", "is_substituted": False}

        if "no eta" in eta_raw or "factory backorder" in eta_raw:
            return {"status": "backorder", "eta": None, "is_substituted": False}

        if eta_raw:
            return {
                "status": "backorder_with_eta",
                "eta": eta_original,
                "orderable": True,
                "is_substituted": False,
            }

        return {"status": "out_of_stock", "is_substituted": False}

    except Exception as exc:
        logger.error(f"Encompass error: {exc}")
        return {"status": "error"}


def enrich_with_availability(products: list, limit: int = 8) -> list:
    """
    OPTIMIZED: all Encompass HTTP calls run in parallel via ThreadPoolExecutor.
    Previously sequential — this saves up to 4 seconds for 8 products.
    """
    enriched = list(products)  # preserve order / avoid mutation surprises

    def _fetch_one(args):
        i, product = args
        sku = str(product.get("sku") or product.get("part_number") or "")
        if i >= limit:
            product["availability"] = {"status": "not_checked"}
            return
        barcode = product.get("barcode")
        if not barcode:
            product["availability"] = {"status": "no_barcode"}
            return
        availability = get_encompass_availability(barcode, catalog_sku=sku)
        if availability["status"] == "out_of_stock" and product.get(
            "inventory_available"
        ):
            availability["status"] = "limited_stock"
        product["availability"] = availability

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(Config.wrap_context(_fetch_one), enumerate(enriched)))

    return enriched
