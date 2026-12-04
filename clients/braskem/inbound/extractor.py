"""
Braskem Inbound — single-PDF extraction, validation, and row-building.

The user uploads ONE combined PDF that contains:
  - Commercial Invoice (CI)
  - Packing List (PL)
  - Bill of Lading (B/L)
  - Optionally Certificate of Origin (COO) and/or Arrival Notice / Customs (AN/CUS)

Rows are built at the (Container, LOT/Batch) level: if a single container
carries multiple lots/batches on the Packing List, one output row is emitted
per lot/batch.
"""

import re
from datetime import datetime

from helpers.doc_common import (
    dump_json,
    fix_container_id,
    get_country_code,
    normalize_container_type,
    s,
)
from helpers.gemini_client import call_gemini

# TMS "Unit" dropdown accepts only: BBG, BAG, CARTON. Braskem ships big bags.
FIXED_UNIT = "BBG"
FIXED_WAREHOUSE = "KALISHOEK 1793 [6281]"
FIXED_INVOICE_FROM = 1
FIXED_INVOICE_TOTAL = 1
TOLERANCE_KG = 1.0

# TMS "UnitPrice UOM" dropdown accepts only: Tons, Lbs, KGM.
UOM_MAP = {
    "TO": "Tons", "T": "Tons", "TN": "Tons", "TON": "Tons", "TONS": "Tons", "MT": "Tons", "MTS": "Tons",
    "TONNE": "Tons", "TONNES": "Tons",
    "KG": "KGM", "KGS": "KGM", "KGM": "KGM", "KILO": "KGM", "KILOS": "KGM",
    "LB": "Lbs", "LBS": "Lbs", "POUND": "Lbs", "POUNDS": "Lbs",
}
UOM_ALLOWED = ("Tons", "Lbs", "KGM")

# TMS "Incoterms" dropdown accepts only: C&F, DDP, CFR, CIF, FOB (term only, no place).
INCOTERM_ALLOWED = ("C&F", "DDP", "CFR", "CIF", "FOB")
INCOTERM_ALIASES = {"CNF": "C&F", "C+F": "C&F", "C & F": "C&F", "C AND F": "C&F"}


def normalize_incoterm(raw):
    """'CIF ANTWERP' -> 'CIF'; 'CNF' / 'C AND F' -> 'C&F'. Unknown terms returned as printed."""
    text = " ".join(str(raw or "").upper().split())
    if not text:
        return ""
    for alias, value in INCOTERM_ALIASES.items():
        if text.startswith(alias):
            return value
    for term in INCOTERM_ALLOWED:
        if text == term or text.startswith(term + " ") or text.startswith(term + ","):
            return term
    return text
TOLERANCE_AMOUNT = 0.05

COUNTRY_NAME_TO_CODE = {
    "USA": "US",
    "U.S.A.": "US",
    "UNITED STATES": "US",
    "UNITED STATES OF AMERICA": "US",
    "BRAZIL": "BR",
    "BRASIL": "BR",
    "NETHERLANDS": "NL",
    "THE NETHERLANDS": "NL",
    "BELGIUM": "BE",
    "GERMANY": "DE",
    "FRANCE": "FR",
    "SPAIN": "ES",
    "ITALY": "IT",
    "MEXICO": "MX",
    "CHINA": "CN",
    "INDIA": "IN",
    "SOUTH KOREA": "KR",
    "KOREA": "KR",
    "JAPAN": "JP",
    "SAUDI ARABIA": "SA",
    "QATAR": "QA",
    "SINGAPORE": "SG",
    "UNITED KINGDOM": "GB",
    "UK": "GB",
    "TURKEY": "TR",
    "CANADA": "CA",
}

_EXTRACTION_PROMPT = """You are a shipping-document data extractor for Braskem inbound shipments.
This single PDF contains multiple pages covering:
  - Commercial Invoice (CI)
  - Packing List (PL)
  - Bill of Lading (B/L / Multimodal Bill of Lading)
  - Optionally Certificate of Origin (COO) and/or Arrival Notice / Customs document (AN/CUS)

Read EVERY page carefully and return ONLY a valid JSON object (no markdown, no commentary).

Extract:
1. "invoice": from the Commercial Invoice:
   - "invoice_number": Invoice Number (e.g. "929835316")
   - "invoice_date": "CREATED ON" date as printed (e.g. "04 NOV 2026")
   - "po_number": Purchase Order / Orden de Compra (e.g. "4504837144")
   - "origin_country": Country of Origin as printed (e.g. "USA")
   - "port_of_origin": Port of Origin (e.g. "HOUSTON TX,US")
   - "incoterms": Incoterms as printed (e.g. "CIF ANTWERP")
   - "currency": Invoice currency code (e.g. "USD", "EUR")
   - "unit_price": Unit Price (FOB) as a plain number (note: Braskem uses '.' for thousands and ',' for decimals, e.g. "$1.946,2348 /TO" -> 1946.2348)
   - "unit_price_uom": Unit of measure of the unit price / quantity (e.g. "TO", "TON", "KG", "MT")
   - "amount_fob": Subtotal FOB / Line Total FOB as a plain number (e.g. "$243.279,35" -> 243279.35)
   - "freight_costs": Ocean Freight as a plain number (e.g. "$5.545,00" -> 5545.0)
   - "insurance_costs": Insurance as a plain number (e.g. "$1.175,65" -> 1175.65)
   - "invoice_total": Invoice Total as a plain number (e.g. "$250.000,00" -> 250000.0)
   - "total_gross_kg": Total Gross Weight in KG as a plain number (e.g. "127.500,000 KG" -> 127500.0)

2. "packing_list": from the Packing List:
   - "po_number": Purchase Order / Orden de Compra (e.g. "4504837144")
   - "total_packages": Total Packages / Paquetes as a plain integer (e.g. 100)
   - "total_gross_kg": Total Gross Weight in KG as a plain number (e.g. 127500.0)
   - "lines": EVERY row from the Packing List table. IMPORTANT: If the same container appears on multiple rows with different Batch/Lot values, keep them as SEPARATE entries in "lines" (do NOT merge them), each with its OWN batch, packages and weights.
     A container carrying two lots is often printed with the container number (and seal) ONLY on its first row and a BLANK container cell on the next row(s): those next rows belong to the SAME container as the row above, so repeat that container number on them. Never shift a lot or its weights onto a different container.
     Each entry:
     {
       "container": "Container number (4 letters + 7 digits, e.g. TGHU9727364)",
       "product_code": "Product code (e.g. from CODE/CÓDIGO: 'UTEC3040 B25', or product code if no CODE label)",
       "lot": "Batch / Lote (e.g. TXAUPH0311)",
       "qty_bags": 0,
       "gross_weight_kg": 0.0,
       "net_weight_kg": 0.0
     }

3. "bill_of_lading": from the Bill of Lading:
   - "bl_number": B/L No. / Document No.
   - "port_of_loading": Port of Loading
   - "summary_container_type": Container type from summary if stated (e.g. "5 X 40HC" -> "40HC")
   - "total_gross_kg": Total Gross Weight in KG as a plain number
   - "manifest_qty": Manifest Qty / total bags if stated (plain integer)
   - "containers": list of containers on the B/L:
     {
       "container": "Container number (e.g. OOCU4843200)",
       "container_type": "Container type/size description (e.g. \"40' HIGH CUBE CONTAINER SLAC\")",
       "qty_bags": 0,
       "gross_weight_kg": 0.0
     }
     "qty_bags" here is the BAG count printed in that container's description (e.g. "20 BAG" -> 20), NOT the
     "No. of Packages" column (that column counts the container itself and is usually 1).

4. "arrival_notice": ONLY if an Arrival Notice or Customs (AN/CUS) page is present in the PDF (otherwise null):
   - "containers": list of {"container": "...", "qty": 0}

NUMBER FORMATTING RULES:
- Braskem Commercial Invoice and Packing List use European decimals: '.' is the thousands separator and ',' is the decimal separator (e.g. "25.500,000" = 25500.0, "1.946,2348" = 1946.2348, "243.279,35" = 243279.35).
- Bill of Lading uses US decimals: ',' is the thousands separator and '.' is the decimal separator (e.g. "25,500.00" = 25500.0).
- Convert ALL numbers in the JSON output to standard plain JSON numbers (dots for decimals, no thousands separators, no currency symbols).

Return ONLY this JSON structure:
{
  "invoice": {
    "invoice_number": "",
    "invoice_date": "",
    "po_number": "",
    "origin_country": "",
    "port_of_origin": "",
    "incoterms": "",
    "currency": "",
    "unit_price": 0.0,
    "unit_price_uom": "",
    "amount_fob": 0.0,
    "freight_costs": 0.0,
    "insurance_costs": 0.0,
    "invoice_total": 0.0,
    "total_gross_kg": 0.0
  },
  "packing_list": {
    "po_number": "",
    "total_packages": 0,
    "total_gross_kg": 0.0,
    "lines": [
      {
        "container": "",
        "product_code": "",
        "lot": "",
        "qty_bags": 0,
        "gross_weight_kg": 0.0,
        "net_weight_kg": 0.0
      }
    ]
  },
  "bill_of_lading": {
    "bl_number": "",
    "port_of_loading": "",
    "summary_container_type": "",
    "total_gross_kg": 0.0,
    "manifest_qty": 0,
    "containers": [
      {
        "container": "",
        "container_type": "",
        "qty_bags": 0,
        "gross_weight_kg": 0.0
      }
    ]
  },
  "arrival_notice": null
}"""


def parse_number(value, default: float = 0.0) -> float:
    """Parse a number that may already be int/float, or a US/European formatted string."""
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return float(value)

    txt = str(value).strip()
    txt = re.sub(r"[^\d,.\-]", "", txt)
    if not txt or txt in ("-", ".", ","):
        return default

    has_comma = "," in txt
    has_dot = "." in txt

    if has_comma and has_dot:
        # Whichever appears last is the decimal separator.
        if txt.rfind(",") > txt.rfind("."):
            txt = txt.replace(".", "").replace(",", ".")
        else:
            txt = txt.replace(",", "")
    elif has_comma:
        parts = txt.split(",")
        # e.g. "25,500" (thousands) vs "125,50" (decimal)
        if len(parts) == 2 and len(parts[1]) == 3 and parts[0].lstrip("-").isdigit():
            # Ambiguous 3-digit group; on Braskem PL/CI 3-digit decimals like "25,500" or "125,000" are usually decimals
            # unless > 1000, but Gemini is instructed to return plain floats anyway.
            txt = txt.replace(",", ".")
        else:
            txt = txt.replace(",", ".")
    elif has_dot:
        parts = txt.split(".")
        # Multiple dots like "1.250.000" -> thousands separators
        if len(parts) > 2:
            txt = txt.replace(".", "")

    try:
        return float(txt)
    except ValueError:
        return default


def format_price(value: float, decimals: int) -> str:
    """Price/amount for the OP: no thousands separator, comma as the decimal
    mark (1946.2348 -> "1946,2348", 243279.35 -> "243279,35"). Written as
    text so Excel shows it exactly like this whatever the PC's locale."""
    if not value:
        return ""
    return f"{value:.{decimals}f}".replace(".", ",")


def parse_int(value, default: int = 0) -> int:
    val = parse_number(value, float(default))
    return int(round(val))


def format_invoice_date(raw: str) -> str:
    """Convert extracted invoice date (e.g. '04 NOV 2026') to 'DD/MM/YYYY'."""
    txt = s(raw).strip()
    if not txt:
        return ""

    # Normalize multiple spaces and common separators
    cleaned = re.sub(r"\s+", " ", txt)
    formats = (
        "%d %b %Y",
        "%d %B %Y",
        "%d-%b-%Y",
        "%d-%B-%Y",
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%m/%d/%Y",
        "%b %d, %Y",
        "%B %d, %Y",
    )
    for fmt in formats:
        try:
            return datetime.strptime(cleaned, fmt).strftime("%d/%m/%Y")
        except ValueError:
            continue
    return txt


def resolve_origin_country_code(origin_country: str, port_of_origin: str = "", port_of_loading: str = "") -> str:
    """Resolve 2-letter ISO country code from country name or port."""
    upper = s(origin_country).strip().upper()
    if len(upper) == 2 and upper.isalpha():
        return upper
    if upper in COUNTRY_NAME_TO_CODE:
        return COUNTRY_NAME_TO_CODE[upper]
    for key, code in COUNTRY_NAME_TO_CODE.items():
        if key in upper:
            return code
    for port in (port_of_origin, port_of_loading):
        code = get_country_code(port)
        if code and code != "??":
            return code
    return upper or ""


def extract_document(pdf_path: str) -> dict:
    """Run Gemini extraction on the combined Braskem PDF."""
    data = call_gemini(
        prompt=_EXTRACTION_PROMPT,
        pdf_path=pdf_path,
        max_output_tokens=32768,
        call_label="braskem_inbound_combined",
    )
    dump_json(pdf_path, "braskem_extracted.json", data)
    return data if isinstance(data, dict) else {}


def build_rows(data: dict) -> list[dict]:
    """Build the 26-column output rows, one row per (Container, LOT/Batch)."""
    inv = data.get("invoice") or {}
    pl = data.get("packing_list") or {}
    bl = data.get("bill_of_lading") or {}
    an = data.get("arrival_notice") or {}

    # Index B/L containers by normalized container ID for Container Type lookup
    bl_by_container: dict[str, dict] = {}
    fallback_ctype = normalize_container_type(s(bl.get("summary_container_type")))
    if fallback_ctype == "??":
        fallback_ctype = ""

    for c in bl.get("containers") or []:
        cid, _ = fix_container_id(s(c.get("container")))
        if not cid:
            continue
        ctype = normalize_container_type(s(c.get("container_type")))
        if ctype == "??":
            ctype = fallback_ctype
        bl_by_container[cid] = {
            "container_type": ctype,
            "qty_bags": parse_int(c.get("qty_bags"), 0),
            "gross_weight_kg": parse_number(c.get("gross_weight_kg"), 0.0),
        }

    # Index Arrival Notice / Customs qty by normalized container ID if present
    an_qty_by_container: dict[str, int] = {}
    if isinstance(an, dict):
        for c in an.get("containers") or []:
            cid, _ = fix_container_id(s(c.get("container")))
            if cid:
                an_qty_by_container[cid] = parse_int(c.get("qty"), 0)

    # Invoice & shared header values
    origin_code = resolve_origin_country_code(
        s(inv.get("origin_country")),
        s(inv.get("port_of_origin")),
        s(bl.get("port_of_loading")),
    )
    po_number = s(pl.get("po_number")).strip() or s(inv.get("po_number")).strip()
    invoice_number = s(inv.get("invoice_number")).strip()
    invoice_date = format_invoice_date(s(inv.get("invoice_date")))
    unit_price = round(parse_number(inv.get("unit_price"), 0.0), 4)
    unit_price_uom = s(inv.get("unit_price_uom")).strip().upper().rstrip(".")
    # Invoice prints "/TO" (tonnes) -> "Tons" (TMS dropdown value).
    unit_price_uom = UOM_MAP.get(unit_price_uom.lstrip("/").strip(), unit_price_uom)
    invoice_currency = s(inv.get("currency")).strip().upper()
    amount_fob = round(parse_number(inv.get("amount_fob"), 0.0), 2)
    freight_costs = round(parse_number(inv.get("freight_costs"), 0.0), 2)
    insurance_costs = round(parse_number(inv.get("insurance_costs"), 0.0), 2)
    invoice_total = round(parse_number(inv.get("invoice_total"), 0.0), 2)
    incoterms = normalize_incoterm(inv.get("incoterms"))

    pl_lines = pl.get("lines") or []
    if not pl_lines and bl.get("containers"):
        # Fallback if Packing List lines weren't extracted
        pl_lines = [
            {
                "container": c.get("container", ""),
                "product_code": "",
                "lot": "",
                "qty_bags": c.get("qty_bags", 0),
                "gross_weight_kg": c.get("gross_weight_kg", 0.0),
            }
            for c in bl.get("containers") or []
        ]

    rows: list[dict] = []
    last_cid = ""
    for line in pl_lines:
        cid, _ = fix_container_id(s(line.get("container")))
        # Second lot of a container printed with a blank container cell ->
        # same container as the row above.
        cid = cid or last_cid
        last_cid = cid
        bl_info = bl_by_container.get(cid, {})
        ctype = bl_info.get("container_type") or fallback_ctype

        qty_bags = parse_int(line.get("qty_bags"), 0)
        if not qty_bags and bl_info.get("qty_bags"):
            qty_bags = bl_info["qty_bags"]

        gross_kg = round(parse_number(line.get("gross_weight_kg"), 0.0), 3)
        if not gross_kg and bl_info.get("gross_weight_kg"):
            gross_kg = round(bl_info["gross_weight_kg"], 3)

        an_custom_pkg = an_qty_by_container.get(cid)
        if not an_custom_pkg:
            an_custom_pkg = qty_bags

        rows.append({
            "container": cid,
            "container_type": ctype,
            "product_code": s(line.get("product_code")).strip(),
            "lot": s(line.get("lot")).strip(),
            "qty_bags": qty_bags,
            "unit": FIXED_UNIT,
            "gross_kg": gross_kg,
            "article_no": "",
            "item_no": "",
            "an_custom_packages": an_custom_pkg,
            "origin_country_code": origin_code,
            "drop_off_warehouse": FIXED_WAREHOUSE,
            "po_number": po_number,
            "invoice_number": invoice_number,
            "invoice_from": FIXED_INVOICE_FROM,
            "invoice_total": FIXED_INVOICE_TOTAL,
            "invoice_date": invoice_date,
            "unit_price": format_price(unit_price, 4),
            "unit_price_uom": unit_price_uom,
            "invoice_currency": invoice_currency,
            "invoice_amount_fob": format_price(amount_fob, 2),
            "freight_costs": format_price(freight_costs, 2),
            "insurance_costs": format_price(insurance_costs, 2),
            "total_fob_cif_antwerp": format_price(invoice_total, 2),
            "incoterms": incoterms,
            "other_remarks": "",
        })

    return rows


def validate(data: dict, rows: list[dict]) -> list[str]:
    """Cross-document validation checks surfaced to the user."""
    warnings: list[str] = []
    inv = data.get("invoice") or {}
    pl = data.get("packing_list") or {}
    bl = data.get("bill_of_lading") or {}

    if not rows:
        warnings.append("[X] No container/lot rows could be extracted from the PDF.")
        return warnings

    # 1. Required invoice fields
    missing = [
        label for key, label in (
            ("invoice_number", "Invoice Number"),
            ("invoice_date", "Invoice Date"),
            ("unit_price", "Unit Price"),
            ("currency", "Invoice Currency"),
        )
        if not inv.get(key)
    ]
    if missing:
        warnings.append(f"[!] Missing Commercial Invoice fields: {', '.join(missing)}")

    uom = rows[0].get("unit_price_uom", "")
    if uom not in UOM_ALLOWED:
        warnings.append(f"[X] UnitPrice UOM \"{uom or '(blank)'}\" is not a TMS dropdown value "
                        f"({' / '.join(UOM_ALLOWED)}) — pick the right one in the Excel.")

    inco = rows[0].get("incoterms", "")
    if inco not in INCOTERM_ALLOWED:
        warnings.append(f"[X] Incoterms \"{inco or '(blank)'}\" is not a TMS dropdown value "
                        f"({' / '.join(INCOTERM_ALLOWED)}) — pick the right one in the Excel.")

    # 2. Container set comparison (PL vs B/L)
    pl_cids = {r["container"] for r in rows if r["container"]}
    bl_cids = {
        fix_container_id(s(c.get("container")))[0]
        for c in (bl.get("containers") or [])
        if s(c.get("container")).strip()
    }
    if bl_cids:
        only_pl = sorted(pl_cids - bl_cids)
        only_bl = sorted(bl_cids - pl_cids)
        if only_pl or only_bl:
            parts = []
            if only_pl:
                parts.append(f"only on Packing List: {', '.join(only_pl)}")
            if only_bl:
                parts.append(f"only on B/L: {', '.join(only_bl)}")
            warnings.append(f"[!] Container mismatch ({'; '.join(parts)})")
        else:
            warnings.append(f"[OK] All {len(pl_cids)} containers match between Packing List and B/L.")

    # 2b. Per container vs the B/L (bags and gross; a container with several
    #     lots is compared on the sum of its rows). Catches a lot or weight
    #     placed on the wrong container, which the totals below cannot see.
    bl_map = {}
    for c in bl.get("containers") or []:
        cid = fix_container_id(s(c.get("container")))[0]
        if cid:
            bl_map[cid] = (parse_int(c.get("qty_bags"), 0), parse_number(c.get("gross_weight_kg"), 0.0))
    per_cid: dict[str, list] = {}
    for r in rows:
        agg = per_cid.setdefault(r["container"], [0, 0.0, 0])
        agg[0] += r["qty_bags"]
        agg[1] += r["gross_kg"]
        agg[2] += 1
    for cid, (bags, gross, n_lots) in per_cid.items():
        if cid not in bl_map:
            continue
        bl_bags, bl_gross = bl_map[cid]
        problems = []
        if bl_bags > 1 and bags != bl_bags:
            problems.append(f"bags {bags} vs B/L {bl_bags}")
        if bl_gross and abs(gross - bl_gross) > TOLERANCE_KG:
            problems.append(f"gross {gross:,.2f} vs B/L {bl_gross:,.2f} kg")
        lots = f" ({n_lots} lots)" if n_lots > 1 else ""
        if problems:
            warnings.append(f"[X] {cid}{lots}: {'; '.join(problems)} — check the Packing List rows for this container.")
        else:
            warnings.append(f"[OK] {cid}{lots}: {bags} bags, {gross:,.2f} kg = B/L.")

    seen_pairs = set()
    for r in rows:
        key = (r["container"], r["lot"])
        if key in seen_pairs:
            warnings.append(f"[!] {r['container']} lot {r['lot'] or '(blank)'} appears on more than one row — "
                            f"check the Packing List for a repeated line.")
        seen_pairs.add(key)
        if not r["container"]:
            warnings.append(f"[X] Lot {r['lot'] or '(blank)'} has no container number — fill it in from the Packing List.")
        if not r["lot"]:
            warnings.append(f"[!] {r['container']}: LOT is blank on one row.")

    # 3. Bags / packages total check
    row_qty = sum(r["qty_bags"] for r in rows)
    pl_qty = parse_int(pl.get("total_packages"), 0)
    bl_qty = parse_int(bl.get("manifest_qty"), 0)
    if pl_qty and row_qty != pl_qty:
        warnings.append(f"[!] Qty Bags sum ({row_qty}) does not match Packing List total ({pl_qty}).")
    elif bl_qty and row_qty != bl_qty:
        warnings.append(f"[!] Qty Bags sum ({row_qty}) does not match B/L Manifest Qty ({bl_qty}).")
    elif pl_qty or bl_qty:
        warnings.append(f"[OK] Total Qty Bags ({row_qty}) matches document totals.")

    # 4. Gross weight check
    row_gross = round(sum(r["gross_kg"] for r in rows), 2)
    pl_gross = parse_number(pl.get("total_gross_kg"), 0.0)
    inv_gross = parse_number(inv.get("total_gross_kg"), 0.0)
    bl_gross = parse_number(bl.get("total_gross_kg"), 0.0)
    gross_mismatches = []
    for doc_name, doc_val in (("Packing List", pl_gross), ("Invoice", inv_gross), ("B/L", bl_gross)):
        if doc_val and abs(row_gross - doc_val) > TOLERANCE_KG:
            gross_mismatches.append(f"{doc_name}={doc_val:,.2f} kg")
    if gross_mismatches:
        warnings.append(f"[!] Gross weight sum ({row_gross:,.2f} kg) differs from {', '.join(gross_mismatches)}.")
    elif pl_gross or inv_gross or bl_gross:
        warnings.append(f"[OK] Total Gross Weight ({row_gross:,.2f} kg) matches documents.")

    # 5. Invoice math check: FOB + Freight + Insurance == Invoice Total
    fob = parse_number(inv.get("amount_fob"), 0.0)
    freight = parse_number(inv.get("freight_costs"), 0.0)
    insurance = parse_number(inv.get("insurance_costs"), 0.0)
    total = parse_number(inv.get("invoice_total"), 0.0)
    if total and fob:
        calc = round(fob + freight + insurance, 2)
        if abs(calc - total) > TOLERANCE_AMOUNT:
            warnings.append(
                f"[!] Invoice math check: FOB ({fob:,.2f}) + Freight ({freight:,.2f}) + "
                f"Insurance ({insurance:,.2f}) = {calc:,.2f} != Invoice Total ({total:,.2f})."
            )
        else:
            warnings.append(f"[OK] Invoice totals verified (FOB + Freight + Insurance = {total:,.2f}).")

    return warnings
