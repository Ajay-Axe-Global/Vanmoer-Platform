
"""
SABIC Inbound — Extraction, validation, and row-building.

Gemini returns packing list as nested containers→items structure.
Python flattens it to rows, cross-checks with MBL, validates, and builds output.
"""

import json
import os
import re

from helpers.gemini_client import call_gemini

# ═══════════════════════════════════════════════════════════════════════════
# COUNTRY CODE LOOKUP
# ═══════════════════════════════════════════════════════════════════════════

PORT_COUNTRY_MAP = {
    "KING ABDULLAH": "SA", "JEDDAH": "SA", "JUBAIL": "SA", "YANBU": "SA",
    "DAMMAM": "SA", "RABIGH": "SA", "SAUDI ARABIA": "SA", "RIYADH": "SA",
    "PUSAN": "KR", "BUSAN": "KR", "INCHEON": "KR", "KOREA": "KR",
    "HOUSTON": "US", "LOS ANGELES": "US", "NEW YORK": "US", "SAVANNAH": "US",
    "CHARLESTON": "US", "LONG BEACH": "US", "UNITED STATES": "US",
    "ANTWERP": "BE", "BELGIUM": "BE",
    "ROTTERDAM": "NL", "NETHERLANDS": "NL",
    "HAMBURG": "DE", "BREMERHAVEN": "DE", "GERMANY": "DE",
    "SHANGHAI": "CN", "QINGDAO": "CN", "NINGBO": "CN", "CHINA": "CN",
    "SINGAPORE": "SG",
    "MUMBAI": "IN", "NHAVA SHEVA": "IN", "INDIA": "IN",
    "TOKYO": "JP", "YOKOHAMA": "JP", "KOBE": "JP", "JAPAN": "JP",
    "FELIXSTOWE": "GB", "SOUTHAMPTON": "GB", "UNITED KINGDOM": "GB",
    "LE HAVRE": "FR", "MARSEILLE": "FR", "FRANCE": "FR",
    "BARCELONA": "ES", "VALENCIA": "ES", "SPAIN": "ES",
    "GENOA": "IT", "GIOIA TAURO": "IT", "ITALY": "IT",
    "PIRAEUS": "GR", "GREECE": "GR",
    "ISTANBUL": "TR", "MERSIN": "TR", "TURKEY": "TR",
    "DURBAN": "ZA", "CAPE TOWN": "ZA", "SOUTH AFRICA": "ZA",
    "JEBEL ALI": "AE", "DUBAI": "AE", "ABU DHABI": "AE",
    "MUNDRA": "IN", "CHENNAI": "IN",
    "LAEM CHABANG": "TH", "THAILAND": "TH",
    "PORT KLANG": "MY", "MALAYSIA": "MY",
    "JAKARTA": "ID", "INDONESIA": "ID",
    "HO CHI MINH": "VN", "VIETNAM": "VN",
    "KARACHI": "PK", "PAKISTAN": "PK",
    "COLOMBO": "LK", "SRI LANKA": "LK",
}


def get_country_code(port_of_loading: str) -> str:
    upper = port_of_loading.upper().strip()
    for key, code in PORT_COUNTRY_MAP.items():
        if key in upper:
            return code
    return "??"


# ═══════════════════════════════════════════════════════════════════════════
# CONTAINER ID NORMALIZATION
# ═══════════════════════════════════════════════════════════════════════════

_CONTAINER_RE = re.compile(r'^([A-Z]{4})(\d{7})')


def _fix_container_id(raw: str, existing_seal: str = "") -> tuple[str, str]:
    existing_seal = "" if existing_seal is None else str(existing_seal)
    cleaned = ("" if raw is None else str(raw)).replace(" ", "").strip().upper()
    m = _CONTAINER_RE.match(cleaned)
    if not m:
        return cleaned, existing_seal
    container_id = m.group(1) + m.group(2)
    leftover = cleaned[len(container_id):]
    if leftover and leftover.isdigit() and not existing_seal:
        return container_id, leftover
    return container_id, existing_seal


# Every SABIC Sales Order/STO/PO base number is exactly 10 digits starting
# "450..." (see MBL_PROMPT/PKG_LIST_PROMPT). Deterministic safety net for
# the "PO: 4506636062 000010" → sabic_po field: if the model fails to drop
# the trailing sub-item suffix (either leaving the space in, or — the
# observed failure — gluing the two parts together into one long digit
# string with no space), pull out just the real 10-digit number instead of
# trusting the prompt alone to have stripped it correctly.
_SALES_ORDER_RE = re.compile(r'(450\d{7})')


def _fix_sales_order_no(raw) -> str:
    s = str(raw or "").strip()
    if not s:
        return s
    m = _SALES_ORDER_RE.search(s)
    return m.group(1) if m else s


# A truncated container id: 4 letters + FEWER than 7 digits. A correctly
# read container id is always exactly 4 letters + 7 digits (ISO 6346), so
# this shape only ever shows up when a page break cut the number in half.
_SHORT_ID_RE = re.compile(r'^[A-Z]{4}\d{1,6}$')
# A bare digit fragment with no letters at all. No real container id is
# ever digits-only, so this shape is never a legitimate independent row —
# it's always the missing tail of the previous row's truncated id.
_DIGIT_FRAGMENT_RE = re.compile(r'^\d{1,6}$')


def _repair_split_container_ids(rows: list) -> list:
    """
    Safety net for a page break that splits a container ID itself, not just
    the row it's on — the first few characters end one page's table, the
    remaining digits open the next page's table as if they were their own
    row (seen on the SABIC-direct/US export layout in PKG_LIST_PROMPT).
    Telling Gemini to join these in the prompt alone isn't reliable — the
    prompt also tells it to transcribe every row exactly as printed, and
    that instruction tends to win. This deterministically joins a truncated
    id with the very next row's digit-only fragment whenever the join
    produces a valid 11-character id, and drops the now-redundant fragment
    row (it never carries any weight/bag data of its own — the real row's
    data already landed on the truncated-id row).
    """
    repaired = []
    skip_next = False
    for i, row in enumerate(rows):
        if skip_next:
            skip_next = False
            continue

        cid = (row.get("container_id") or "").strip().upper().replace(" ", "")
        if _SHORT_ID_RE.match(cid) and i + 1 < len(rows):
            next_cid = (rows[i + 1].get("container_id") or "").strip().upper().replace(" ", "")
            if _DIGIT_FRAGMENT_RE.match(next_cid):
                joined = cid + next_cid
                if len(joined) == 11 and _CONTAINER_RE.match(joined):
                    row = dict(row)
                    row["container_id"] = joined
                    skip_next = True

        repaired.append(row)
    return repaired


# ═══════════════════════════════════════════════════════════════════════════
# CONTAINER TYPE NORMALIZATION
# ═══════════════════════════════════════════════════════════════════════════

# Checked in order — HC markers first, since a container can be labeled with
# both a cargo-type word AND a high-cube marker (e.g. "40' HC DRY VAN"),
# and high-cube must win in that case.
_HC_KEYWORDS = ("HIGH CUBE", "HIGHCUBE", "HQ", "HC", "9 6", "9X6", "9 X 6", "96")
_FT_KEYWORDS = ("DRY VAN", "DV", "ST", "GP", "GENERAL", "DRY", "FT")


def normalize_container_type(raw: str) -> str:
    """
    Collapse the free-text MBL container type into exactly one of
    "40HC" / "40FT" / "20FT" — the only three values the OP accepts.

    Rules (confirmed with the client):
      - 20' containers are ALWAYS "20FT" regardless of sub-type
        (DRY/FT/DV/ST/DRY VAN/GEN all mean the same thing here).
      - 40' containers are "40HC" if any high-cube marker is present
        (HC/HQ/HIGH CUBE/9'6" height notation), else "40FT"
        (FT/DV/ST/DRY VAN/GP/GENERAL/bare DRY).
      - An unrecognized 40' string defaults to "40HC"; an unrecognized
        20' string defaults to "20FT" (every 20' sub-type already maps
        there, so this is really just "no length token matched inside
        a 20' family string").
    """
    cleaned = re.sub(r'[^A-Z0-9 ]', ' ', (raw or "").upper())
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()

    is_40 = "40" in cleaned
    is_20 = "20" in cleaned

    if is_20 and not is_40:
        return "20FT"

    if is_40:
        for kw in _HC_KEYWORDS:
            if kw in cleaned:
                return "40HC"
        for kw in _FT_KEYWORDS:
            if kw in cleaned:
                return "40FT"
        # Unmatched 40' — default per business rule.
        return "40HC"

    # No length token detected at all — nothing to normalize against.
    return cleaned or "??"


# ═══════════════════════════════════════════════════════════════════════════
# DEBUG JSON DUMP                                                            
# ═══════════════════════════════════════════════════════════════════════════

def _dump_json(pdf_path: str, suffix: str, data):
    try:
        out = os.path.join(os.path.dirname(pdf_path), suffix)
        with open(out, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════════
# GEMINI PROMPTS
# ═══════════════════════════════════════════════════════════════════════════

MBL_PROMPT = """You are a shipping-document data extractor. Extract the following fields from this Master Bill of Lading (MBL / Sea Waybill) PDF and return ONLY a JSON object — no markdown, no explanation.

RULES:
- "ref_nos": Find ALL Sales Order / STO numbers. They appear with ONLY these labels:
    "SALES ORDER NO.:XXXXXXX" or "STO NO : XXXXXXX" or "STO NO:XXXXXXX"
  ⚠️ ONLY extract values that follow these exact labels. Do NOT extract:
    - "OBD#" values (that is a delivery reference, NOT a sales order)
    - "DELIVERY NO." values
    - Any other unlabeled numbers
  Sales order numbers always start with "450..." (10 digits). If a number does not
  start with "450", it is NOT a sales order — do not include it.
  Look across ALL rider pages. Return as array.
- "delivery_no": The Delivery Number ("DELIVERY NO.:XXXXXXX").
- "port_of_loading": Port of Loading.
- "port_of_discharge": Port of Discharge.
- "vessel": Vessel and Voyage number.
- "mbl_no": The Sea Waybill / MBL number (top right).
- "containers": Array of EVERY container from ALL rider pages. For each:
  - "id": Container number — exactly 4 letters + 7 digits = 11 characters. Remove spaces. NEVER include seal.
  - "type": Container type (e.g. "40' HIGH CUBE")
  - "seal": Seal number (separate field)
  ⚠️ PAGE-SPLIT / HAPAG LAYOUT: on Hapag-Lloyd waybills the container list often
  starts at the BOTTOM of the main page (e.g. "XXXU 0000000 40'HC SLAC*:990 BAGS")
  and CONTINUES on the rider page ("Page 3 / 3"), where a "SEAL: xxxxxxx" line
  comes BEFORE the next container line. A seal line always belongs to the
  container printed on the line ABOVE it — which may be the last container of
  the previous page. So the rider's first "SEAL: ..." line may be the seal of
  the container at the bottom of the main page, NOT of the first container
  listed on the rider. The container number may contain a space
  ("XXXU 0000000") — remove it. Do NOT skip the container(s) at the bottom of
  the main page, and never return a container with a null "id".
  ⚠️ The "XXXU 0000000" above is a FORMAT PLACEHOLDER, not data. Every
  container id you return must be read from THIS document — never copy an id
  from these instructions.
  - "bags": Number of bags from the description (e.g. from "1020 BAG(S) LLDPE 318BJ 149" extract 1020)
  - "net_weight_mt": Net weight in MT from description (e.g. from "NET WEIGHT:25.500 MT" extract 25.5)
  ⚠️ After the LAST container, many waybills print a SHIPMENT SUMMARY block (e.g. "432.000 MT LLDPE ...",
  "NO. OF PACKAGES:21600 BAGS", "CARGO NET WEIGHT:432.000 MT", "SALES ORDER NO.", "DELIVERY NO."). That block
  is for the WHOLE shipment — it is NOT part of the last container. The last container's bags/net weight come
  only from its OWN "<n> BAG(S)" / "NET WEIGHT:" lines, exactly like every other container.
- "total_packages": the shipment's total bag/package count ("NO. OF PACKAGES:21600 BAGS", "Total Items : 21600",
  "10200 BAGS" in the main description). 0 if not printed.

Return:
{
  "mbl_no": "string",
  "ref_nos": ["string"],
  "delivery_no": "string",
  "port_of_loading": "string",
  "port_of_discharge": "string",
  "vessel": "string",
  "total_packages": 0,
  "containers": [
    {"id": "string", "type": "string", "seal": "string", "bags": number, "net_weight_mt": number}
  ]
}"""


PKG_LIST_PROMPT = """You are a shipping-document data extractor. Extract all data from this SABIC Packing List PDF and return ONLY a JSON object — no markdown, no explanation.

══════════════════════════════════════════
HEADER FIELDS
══════════════════════════════════════════
This document uses ONE of four header layouts. Identify which one FIRST, then
apply ONLY that layout's rules below — the layouts use overlapping words
("Delivery") for different things, so do not mix rules across layouts.

LAYOUT A — Sharq / Petrokemya style: labels are prefixed with a plant name
("Sharq Order/STO:", "Petrokemya Delivery:", etc.) AND a separate "Sabic PO:"
/ "Sabic Delivery:" label also appears.
  - "Sabic PO:" → sabic_po — base number only (e.g. "4506618575" not
    "4506618575 000010").
  - "Sabic Delivery:" → sabic_delivery — this is the PRIMARY delivery number
    for this layout. A separate plant-prefixed "Sharq Delivery:" /
    "Petrokemya Delivery:" line, if present, is NOT the delivery number —
    ignore it; only "Sabic Delivery:" counts.
  - Order/STO label ("Sharq Order/STO:" etc.) → sto.
  - Leave delivery_no empty for this layout (sabic_delivery is what's used).

LAYOUT B — KNC / Korea Nexlene style: bare, unprefixed labels — "SO/STO:",
"Delivery:", "Shipment:", "KNC SO:" — usually with a "KNC" or "Korea Nexlene"
logo on the page. This layout has NO "Sabic PO:" or "Sabic Delivery:" label
anywhere — leave sabic_po and sabic_delivery empty, do not guess a value.
  - "SO/STO:" → sto
  - "Delivery:" → delivery_no. On THIS layout, the bare "Delivery:" label
    IS the delivery number (Layout A's "ignore bare Delivery" rule does not
    apply here — that rule is only for when a separate "Sabic Delivery:"
    label also exists, which Layout B never has).
  - "Shipment:" is a DIFFERENT field, printed a few lines below "Delivery:" —
    do NOT use it for delivery_no, they are never the same number.
  - "KNC SO:" → not needed, ignore it.

  Numeric shape check (these four numbers are easy to mix up when the rows
  sit close together — use digit COUNT to confirm you picked the right one):
    SO/STO   is REF NO 
    Delivery is Actual Delivery No
    Shipment          ← do NOT put this one in delivery_no
    KNC SO   


  WORKED EXAMPLE (read the four header rows top to bottom, one label per row):
    SO/STO:      4506639516
    Delivery:    809153788
    Shipment:    9800715
    KNC SO:      1000474436
  Correct extraction: sto = "4506639516", delivery_no = "809153788".
  "9800715" and "1000474436" are not used anywhere.

LAYOUT C — SABIC-direct / US export style: the header block is titled
"EXPORT REFERENCES" and lists "Invoice No.:", "Sales Order No.:",
"Shipment No.:", "Customer PO No.:". There is NO "SO/STO:" label and NO
"Sabic PO:"/"Sabic Delivery:" label anywhere on this layout — and unlike
Layout A/B, there is no document-level delivery field in the header block
at all (the delivery number instead prints on every row of the table —
see "ALTERNATIVE TABLE LAYOUT 2" below).
  - "Sales Order No.:" → sto (e.g. "4506627106" — same "450..." numbering
    pattern as every other layout's sales-order field).
  - Leave sabic_po and sabic_delivery empty — this layout never has them.
  - "Shipment No.:" → not needed, ignore it. It is a different reference
    from Sales Order No. and is NOT a delivery number.
  - Leave delivery_no empty for this layout. Python fills it in
    automatically from the table's per-row "delivery_number" field (see
    "ALTERNATIVE TABLE LAYOUT 2" below) — you don't need to do this
    yourself, just get delivery_number right on each row.
How to detect: header block titled "EXPORT REFERENCES", with "Sales Order
No.:"/"Shipment No.:" and NO "SO/STO:" and NO "Sabic PO:"/"Sabic
Delivery:" anywhere on the page.

LAYOUT D — dual reference-block style: TWO separate label blocks sit
side by side in the header, each with its OWN "Delivery:" line — a left
block headed "Order/STO:" (with its own "Delivery:" and "Shipment:"
directly under it) and a right block headed "PO:" (with a DIFFERENT
"Delivery:" and "Shipment:" directly under it). Neither block uses the
word "Sabic" or a plant name anywhere — that's what tells this apart
from Layout A, which always has a literal "Sabic PO:"/"Sabic Delivery:"
label. This means the page has TWO "Delivery:" labels total, one per
block — do not just grab the first one you see.
  - "Order/STO:" (left block) → sto.
  - "PO:" (right block) → sabic_po — base number only, DELETE the trailing
    sub-item suffix entirely, do not just remove the space between the two
    parts. "4506636062 000010" → "4506636062" (10 digits). Do NOT output
    "4506636062000010" (16 digits, the two numbers glued together with no
    space) — that is not a real reference number and is the single most
    common mistake extracting this field; the six-digit suffix after the
    space must be thrown away completely, not kept and just re-joined.
  - "Delivery:" under the RIGHT ("PO:") block → sabic_delivery — this is
    the delivery number that matches the MBL and Invoice. Leave
    delivery_no empty for this layout (same convention as Layout A).
  - "Delivery:" under the LEFT ("Order/STO:") block is a DIFFERENT,
    unrelated delivery reference (tied to the sales order, not the
    shipment) — do NOT use it for sabic_delivery, and do not confuse it
    with the right block's Delivery even though both say "Delivery:".
  - Both "Shipment:" values → not needed, ignore them.
  WORKED EXAMPLE:
    Order/STO:  4506636063        PO:        4506636062 000010
    Delivery:   809175393         Delivery:  809174008
    Shipment:   9810275           Shipment:  0009809604
  Correct extraction: sto = "4506636063", sabic_po = "4506636062",
  sabic_delivery = "809174008". "809175393" (the left block's Delivery)
  is NOT used anywhere — using it instead of "809174008" is the single
  most common mistake on this layout.
How to detect: a left block "Order/STO:"/"Delivery:"/"Shipment:" AND a
right block "PO:"/"Delivery:"/"Shipment:" both present, side by side,
with NO "Sabic PO:"/"Sabic Delivery:" literal label and NO plant-name
prefix anywhere on the page.

LAYOUT E — Kemya / "Sabic Partner" style: TWO label blocks side by side —
a plant-prefixed PARTNER block ("Kemya - Sabic Partner Order/STO:",
"Kemya - Sabic Partner Delivery:", "Kemya - Sabic Partner Shipment:" — the
plant name may differ) AND a separate block with bare labels "SO/STO:",
"Delivery:", "Shipment:". There is NO literal "Sabic PO:"/"Sabic Delivery:".
  - bare "SO/STO:" → sto. This is the order number that matches the MBL and
    the invoice.
  - bare "Delivery:" → delivery_no.
  - "... Partner Order/STO:" → partner_sto (a DIFFERENT number, usually one
    digit off — e.g. 4506702880 vs 4506702879). NEVER put it in sto.
  - "... Partner Delivery:" / any "Shipment:" → ignore.
  - Leave sabic_po and sabic_delivery empty for this layout.
  WORKED EXAMPLE:
    Kemya - Sabic Partner Order/STO: 4506702880    SO/STO:   4506702879
    Kemya - Sabic Partner Delivery:  809287872     Delivery: 809284981
  Correct: sto = "4506702879", delivery_no = "809284981",
  partner_sto = "4506702880".

On ANY layout: if a plant-prefixed "Partner Order/STO" number is printed,
also return it as "partner_sto" (else ""). Python uses it only to detect a
swapped reference.

- Total pallets: some layouts print a summary line like "112 PALLETIZED 3920 BAGS(of 98 MT)"
  (often near "PKG DESCRIPTION"). If present, extract the leading number (112) as
  "total_pallets". This is a DOCUMENT-WIDE total, not a per-row value — it only
  appears once. If no such line exists, set "total_pallets" to 0.
- Total bags: some layouts (e.g. Layout C / SABIC-direct / US export) print a
  document-wide package count in the header, labeled "No of Packages:" (a
  plain number, e.g. "No of Packages: 7920") — this is the TOTAL BAG COUNT
  for the whole shipment, not a per-row value. If present, extract it as
  "total_bags". If no such field exists, set "total_bags" to 0.
- ⚠️ ALSO check the very bottom of the per-container TABLE ITSELF (see TABLE
  STRUCTURE below) for a "Total:" row — e.g. "Total: 323 PAL 19380
  493.2210 MT 564.6990 MT 484.5000 MT" — printed after the last container's
  last row, on the standard (Kemya/dual-block/etc.) table layout. When this
  row exists, its PAL figure and its BAGS figure are the true document-wide
  "total_pallets"/"total_bags" — extract them from here even if the header
  block above never mentioned a total. This "Total:" row is your own
  answer key: after you finish transcribing every table row, come back and
  add up the "bags" you gave every row — if your own sum doesn't match this
  row's BAGS figure, you missed a row or merged two rows into one somewhere
  above; go back and re-scan the table (pay special attention to any place
  where one container has only a single row and butts directly against the
  next container's row with NO blank line between them — that is the
  single easiest place to lose or mislabel a row, see WORKED EXAMPLE 3
  below) until your row-by-row sum matches this printed total exactly.

══════════════════════════════════════════
TABLE STRUCTURE
══════════════════════════════════════════
Columns: Container ID / Seal No. | Material | PKG CODE | Batch | Unit | Bags | Gross Weight | Verified Gross Mass | Net Weight

The first column has TWO values stacked, and their EXACT physical placement
is the single most important thing to get right in this whole document:
  Line N   → Container ID (4 uppercase letters + 7 digits = 11 chars, e.g.
             BEAU5848007) — printed on the SAME physical line as that
             container's OWN FIRST data row (same line as that row's Batch /
             Unit / Bags / weights).
  Line N+1 → Seal No. (6-7 digits, e.g. 1072481) — alone on the next line
             down, with no data of its own.

⚠️⚠️ THE ONE RULE THAT MATTERS — classify each data line by READING ITS
LEFTMOST CELL, never by inferring from spacing or rhythm:
  - Data line WITH text in the leftmost cell → that text IS this row's
    container_id, and a new container starts HERE, on this very line.
  - Data line with an EMPTY leftmost cell   → continuation row of the most
    recent container (container_id = "").
That is the whole decision. It is a READING task, one line at a time — not
a judgment call about where containers "should" begin.

⚠️⚠️ Do NOT use blank/spacer lines, vertical gaps, or the visual "rhythm" of
the table to decide where a container starts. Those cues are NOT reliable
in this document and they are the #1 cause of wrong answers:
  - A container with TWO lots occupies 3 lines (ID+data, seal, continuation)
    and is usually followed by a blank spacer line.
  - A container with ONE lot occupies only 2 lines (ID+data, seal) and has
    NO blank line after it — the very next line is already the NEXT
    container's own ID+data line.
So TWO container IDs printed only one line apart, with no gap between them,
is NORMAL and EXPECTED. It does not mean you misread anything. The second
ID is a real, separate container — it is NEVER a seal, NEVER a continuation
row, and NEVER something to fold into the container above it.

══════════════════════════════════════════
STEP 1 (MANDATORY, DO THIS FIRST) — INVENTORY THE CONTAINER ID COLUMN
══════════════════════════════════════════
Before transcribing ANY data rows, scan ONLY the leftmost column, top to
bottom, across every page, and list every Container ID printed there, in
printed order. Do it as its own separate pass, reading nothing else.

Why this pass exists: the ID column advances at a DIFFERENT pace than the
data columns (a container takes 2 or 3 lines depending on its lot count,
while every data row is exactly 1 line). Reading both at once makes it easy
to let the data rows' pace drag your eye off the ID column and bind an ID to
the wrong row — or skip one entirely. Reading the ID column alone first
removes that failure completely.

Return this list as "container_ids_seen" (see OUTPUT FORMAT). Then, and only
then, transcribe the data rows (STEP 2 below).

⚠️ COUNT CHECK — these three numbers are ALWAYS equal to each other:
  (a) how many IDs are in your "container_ids_seen" list
  (b) how many values are printed in the "Verified Gross Mass" column
  (c) how many of your output rows have has_vgm = true
Every container prints exactly ONE Verified Gross Mass value, on its own
ID line. So if (c) comes out LESS than (a), you have folded some
container's row into the container above it and left that container out of
your rows entirely — go back, find which ID from your Step 1 list never
became a row of its own, and give it its row back.

⚠️ Every single ID in "container_ids_seen" MUST also appear as the
"container_id" of exactly one output row. An ID that you listed in Step 1
but never emitted as a row is a guaranteed error, not an acceptable outcome.

══════════════════════════════════════════
STEP 2 — TRANSCRIBE THE ROWS
══════════════════════════════════════════
Return a FLAT array of rows, ONE entry per table row, in EXACT top-to-bottom
physical order as printed — across all pages, ignoring page breaks entirely.
Do NOT group rows into containers. Do NOT decide which container an orphan
row belongs to. Just transcribe each row exactly as printed, in order.

For each row:
- "container_id": the Container ID printed on THIS row. Empty string "" if
  no Container ID is printed on this row (do not copy one down from above).
- "seal": the Seal No. printed on THIS row. Empty string "" if not printed here.
- "has_vgm": true if this row has a value in the Verified Gross Mass column,
  false if that column is blank on this row.
  ⚠️ INVARIANT — "has_vgm" and "container_id" ALWAYS agree: a row has a
  Verified Gross Mass value IF AND ONLY IF it also has its own Container ID
  printed on it (VGM prints exactly once per container, on that container's
  OWN opening row, in the SAME row as its ID — never on a continuation row).
  So has_vgm=true with container_id="" is IMPOSSIBLE, and has_vgm=false with
  a non-empty container_id is also IMPOSSIBLE. If you are about to emit a
  row where these two disagree, you have misread that row — almost always
  because a container ID sitting directly against the row above it (zero
  blank-line gap, see WORKED EXAMPLE 3/5) got skipped and wrongly treated
  as if it belonged to the row above. Go back and re-read that row's
  leftmost cell before finalizing — do not output a has_vgm/container_id
  mismatch.
- "product": Material name (e.g. "LLDPE 318BJ 149"). Preserve special
  characters EXACTLY as printed — a trademark symbol (™) must stay as the
  actual ™ character, NEVER spelled out as "TM"/"(TM)". Same for ® and ©.
- "pkg_code": PKG CODE column value (e.g. "149")
- "lot": Batch column value (e.g. "0061861590")
- "pallet_qty": The NUMERIC part of the Unit column (e.g. "17 PAL" → 17, "1 PAL" → 1).
  This is the number of PALLETS. It can be smaller than bags (e.g. 17 pallets, 1020 bags)
  or equal to bags when each pallet holds one big bag (e.g. 36 pallets, 36 bags).
  If the Unit column shows only "MT" (no number + PAL), set pallet_qty to 0.
- "bags": The BAGS column — total number of bags (e.g. 1020, 360, 980).
  ⚠️ bags is ALWAYS LARGER than pallet_qty. If bags < pallet_qty, you swapped them — fix it.
- "gross_weight": Gross Weight number only (e.g. 25.993)
- "net_weight": Net Weight number only (e.g. 25.5)
- "weight_unit": The unit shown in the weight columns. "MT" if weights say "25.9930 MT",
  "KG" if weights say "25993 KG". Default to "MT" if unclear.
- "delivery_number": ONLY set this if the table itself has a "Delivery
  Number" column printed on THIS row (this is Layout C / "ALTERNATIVE
  TABLE LAYOUT 2" below — no other layout's table has this column). Empty
  string "" for every other layout — they don't have this column at all,
  don't guess a value for it.

NOTE : This is the single most common extraction mistake: attaching a no-VGM row
to the container printed BELOW it instead of the container that opened ABOVE
it . You Must place the that Row to the Last container or Above container.
══════════════════════════════════════════
ALTERNATIVE TABLE LAYOUTS
══════════════════════════════════════════
Some packing lists (e.g. from KNC / Korea Nexlene) have a DIFFERENT column layout:
  CONTAINER ID | SEAL NO. | MATERIAL | Grade | BATCH | UNIT | BAGS | GROSS WEIGHT | NET WEIGHT

Key differences from the standard layout:
- Container ID and Seal No. are in SEPARATE columns (not stacked vertically).
- There is a "Grade" column (e.g. "OS") — map this to "pkg_code", NOT to "lot".
- The "BATCH" column (e.g. "C902Q7C501") — this is the LOT number. Map to "lot".
- There is NO "Verified Gross Mass" column — set has_vgm = true for ALL rows.
- The "UNIT" column here just shows "MT" — that's a unit-of-measure label
  (how the weight is measured), NOT a per-row pallet count. Set
  "pallet_qty" to 0 for every row on this layout, same as the standard
  layout's rule above ("Unit column shows only MT → pallet_qty = 0").
  Do NOT copy the BAGS value into pallet_qty — they are different numbers
  and must never be equal to each other in your output.
  (If a document-wide pallet total is printed elsewhere as a summary line,
  it's captured separately as "total_pallets" — see HEADER FIELDS above.
  Python computes each row's real pallet_qty from that total; you don't
  need to do that math yourself, just leave pallet_qty as 0 here.)

How to detect: if the column headers include "Grade" and "BATCH" as separate columns,
OR if the seal numbers start with "FJ" or "M" followed by digits, use this mapping.

══════════════════════════════════════════
ALTERNATIVE TABLE LAYOUT 2 — SABIC-direct / US export style
══════════════════════════════════════════
Columns: Item | Container Number | Product Description | Package Type | Delivery Number | Batch Number | HAZMAT UN & LABEL, PAGE NO. | Export HS No. | COO | Quantity/UOM | Gross Weight KGS | Net Weight KGS | Dimensions...

Key differences from the standard layout:
- Container Number is a SINGLE value in its own column — there is NO seal
  number anywhere on this layout (no stacking, no separate seal column).
  Set "seal" to empty string "" for every row.
- EVERY row already carries its own complete container number printed
  directly on it — this layout never has continuation/orphan rows the way
  the standard layout does. There is also NO "Verified Gross Mass" column
  at all — set has_vgm = true for ALL rows (same reasoning as the KNC
  layout above: no VGM column to gate on, so every row stands on its own
  and must not be dropped for lack of one).
- "Batch Number" column → lot. There is no "PKG CODE"/"Grade" column on
  this layout — set pkg_code to empty string "".
- There is NO "Bags" count column and no pallet/unit count column at all.
  "Quantity/UOM" here just repeats the weight (e.g. "24750.000 KG" is the
  same number as that row's Net Weight KGS) — it is NOT a bag or pallet
  count. Set both "bags" and "pallet_qty" to 0 for every row on this
  layout — there is nothing in the document to derive either from.
- "Delivery Number" column → this row's "delivery_number" field (see
  TABLE STRUCTURE above). Python fills in the document-level "delivery_no"
  field from this automatically — you don't need to do that yourself,
  just get delivery_number right on each row.

Container ID split across a page break: occasionally the container number
itself — not just the row — is cut in half by a page break, with the
first few characters at the bottom of one page and the remaining digits
sitting at the very top of the next page's table, ABOVE the next real
Item row. A container ID is always 4 letters + 7 digits = 11 characters —
if the container number at the bottom of a page is SHORTER than that,
look at the top of the next page: if there are digits sitting there that
do NOT look like a new Item number (Item numbers on this layout are small
integers like 11, 12, 13), those digits are the missing tail of the
previous page's container number — join them into one 11-character ID.
Example: a page ends with container number "HLBU3289" (only 8 characters,
incomplete) on an Item-12 row; the next page opens with "988" sitting
above the next real row — "988" is not an Item number, it's the missing
digits. The correct container_id for that row is "HLBU3289988" (4 letters
+ 7 digits), not the truncated "HLBU3289".

How to detect this layout: the table header row lists "Item" and
"Container Number" as separate columns (not stacked with a seal), there
is NO "Verified Gross Mass" column, and there is NO "Bags" count column —
only a "Quantity/UOM" column that duplicates the weight.

══════════════════════════════════════════
WORKED EXAMPLE 1 — mid-page (the case most often gotten wrong)
══════════════════════════════════════════
    TXGU4257926   LLDPE 318BJ 149   0052220632   4 PAL   240   6.116 MT   29.755 MT   6.0 MT
      1072586
                  LLDPE 318BJ 149   0061144594   13 PAL  780   19.877 MT              19.5 MT
    MSMU8152963   LLDPE 318BJ 149   0052220632   6 PAL   360   9.174 MT   29.755 MT   9.0 MT
      1072489

Row-by-row:
  Row 1: TXGU4257926, HAS VGM (29.755 MT) → open new container TXGU4257926. current = TXGU4257926.
  Row 2: no container ID, NO VGM → continuation of current (TXGU4257926). Append here.
  Row 3: MSMU8152963, HAS VGM (29.755 MT) → open new container MSMU8152963. current = MSMU8152963.

══════════════════════════════════════════
WORKED EXAMPLE 2 — several 2-lot containers in a row (the case that gets
mis-transcribed most often — do NOT let this pattern make you merge rows
or shift a continuation row's numbers onto a different container)
══════════════════════════════════════════
    TRHU6323910   ...   0062126564   12 PAL   720   18.312 MT   29.704 MT   18.0 MT
      1128359
                  ...   0062131595    5 PAL   300    7.630 MT                7.5 MT

    MRSU9878755   ...   0062131595   17 PAL  1020   25.942 MT   29.704 MT   25.5 MT
      1096929

    CAAU9119094   ...   0062126564    8 PAL   480   12.208 MT   29.704 MT   12.0 MT
      1096749
                  ...   0062131595    9 PAL   540   13.734 MT               13.5 MT

    MRSU7592757   ...   0062131595   17 PAL  1020   25.942 MT   29.704 MT   25.5 MT
      1096719

This is SIX physical rows → output EXACTLY six array entries, never four:
  Row 1: TRHU6323910, HAS VGM → open TRHU6323910. current = TRHU6323910.
  Row 2: no container ID, NO VGM, lot 0062131595, 300 bags → continuation
         of TRHU6323910. Output its OWN entry: container_id="",
         has_vgm=false, bags=300. Do NOT drop this row, and do NOT let its
         numbers (300 bags, lot 0062131595) end up on the MRSU9878755 row
         below — MRSU9878755 is a brand-new, unrelated container that
         happens to come next; it has its own 1020-bag row further down
         in the document and nothing to do with TRHU6323910's leftover lot.
  Row 3: MRSU9878755, HAS VGM → open MRSU9878755 (separate container,
         separate 1020-bag entry — untouched by row 2 above it).
  Row 4: CAAU9119094, HAS VGM → open CAAU9119094.
  Row 5: no container ID, NO VGM, lot 0062131595, 540 bags → continuation
         of CAAU9119094, its own entry — again, must NOT be merged into or
         overwrite the next container's (MRSU7592757's) row.
  Row 6: MRSU7592757, HAS VGM → open MRSU7592757, its own separate
         1020-bag entry.

General rule: every VGM-less, container-ID-less row is its OWN array
entry belonging to the container that opened directly above it — never
skip emitting it, and never let its data replace or merge into ANY other
row, including the very next VGM row. The number of array entries you
return must equal the number of physical table rows in the document,
counted rows included.

══════════════════════════════════════════
WORKED EXAMPLE 3 — a single-lot container with NO blank line before the
NEXT container's row (the case most likely to make you drop or relabel a
row — read this one especially carefully)
══════════════════════════════════════════
Every multi-lot container's block is normally followed by a blank spacer
line before the next container starts — but a container with only ONE lot
produces no continuation row, so it has NO trailing blank line of its own.
When that single-lot container is immediately followed by another
container's row (i.e. two container blocks sit back-to-back with ZERO
vertical gap between them), that junction is the single easiest place in
the whole document to misread — do not let the lack of a blank-line cue
make you skip a row or shift an ID onto the wrong row:

    AAAA1111111  ...  0011111111   2 PAL   120    ...   29.700 MT  ...  3.0 MT
      2222222
                 ...  0022222222  15 PAL   900    ...                  22.5 MT

    BBBB3333333  ...  0011111111  17 PAL  1020    ...   29.700 MT  ...  25.5 MT
      4444444
    CCCC5555555  ...  0033333333   3 PAL   180    ...   29.700 MT  ...  4.5 MT
      6666666
                 ...  0044444444  14 PAL   840    ...                  21.0 MT

This is SEVEN physical rows → output EXACTLY seven entries:
  Row 1: AAAA1111111, HAS VGM → open AAAA1111111.
  Row 2: no id, NO VGM, 900 bags → continuation of AAAA1111111 — its own
         entry, container_id="". Do NOT let this row's data end up labeled
         BBBB3333333 just because BBBB3333333's real row happens to come
         next — BBBB3333333 has not appeared in the document yet at this
         point, so nothing here can legitimately belong to it.
  Row 3: BBBB3333333, HAS VGM → open BBBB3333333, its own separate
         1020-bag entry. BBBB3333333 has only this one row — it has NO
         continuation, so the very next row (CCCC5555555) starts with
         ZERO blank-line separation from it. Do not treat CCCC5555555's
         row as though it were still part of BBBB3333333.
  Row 4: CCCC5555555, HAS VGM → open CCCC5555555, its own separate
         180-bag entry — this is a BRAND NEW container starting right
         where BBBB3333333's single row ended, not a continuation of it.
  Row 5: no id, NO VGM, 840 bags → continuation of CCCC5555555 — its own
         entry, container_id="".

Do NOT collapse rows 2-4 together, and do NOT drop row 4 (CCCC5555555's
own 180-bag row) just because it sits directly against the row above it —
a container with its own printed ID and its own VGM value is ALWAYS a
real, separate row, no matter how little vertical space separates it from
whatever came immediately before it.

══════════════════════════════════════════
WORKED EXAMPLE 4 — the opening lot is SMALLER than its own continuation
lot (do not treat lot size as a signal for anything — it is not)
══════════════════════════════════════════
Every earlier example happened to show the FIRST lot as the bigger number.
That is a coincidence of those particular documents, not a rule. A
container's opening lot can be small (even just 1 PAL) and its
continuation lot can be much larger — this does NOT make the small row
a footnote, an error, or something to merge away, and it does NOT make
the large row below it a new container:

    MRKU5908400  ...  0061971430  17 PAL  1020   ...  29.704 MT  ...  25.5 MT
      1122301
    TCKU6572196  ...  0059506694   1 PAL    60   ...  29.704 MT  ...   1.5 MT
      1123099
                 ...  0061971430  16 PAL   960   ...                  24.0 MT

    MRKU5984946  ...  0061971430  17 PAL  1020   ...  29.704 MT  ...  25.5 MT
      1122374

This is FOUR physical rows → output EXACTLY four entries:
  Row 1: MRKU5908400, HAS VGM → open MRKU5908400, 1020-bag entry.
  Row 2: TCKU6572196, HAS VGM → open TCKU6572196. Its OWN entry is only
         60 bags — that is correct and complete as printed, not a partial
         or suspicious value. current = TCKU6572196.
  Row 3: no id, NO VGM, lot 0061971430, 960 bags → continuation of
         TCKU6572196 (the container that opened directly above it, same
         as every other continuation row in this document). Its own
         entry: container_id="", has_vgm=false, bags=960. The fact that
         960 is much bigger than TCKU6572196's own opening row (60) is
         irrelevant — do NOT reassign these 960 bags to MRKU5984946
         below just because 960 "looks like it belongs to a full
         container" or because MRKU5984946's real row (also ~1020) looks
         like a more natural match for it. TCKU6572196 legitimately has
         two lots totalling 1020 bags (60 + 960); MRKU5984946 is a
         completely separate container with its own unrelated 1020-bag
         row still to come.
  Row 4: MRKU5984946, HAS VGM → open MRKU5984946, its own separate
         1020-bag entry — untouched by row 3 above it.

Expected JSON for these four rows (note row 3's blank container_id and
false has_vgm — this is what row 3 must look like, not a fifth container):
[
  {"container_id": "MRKU5908400", "seal": "1122301", "has_vgm": true,  "lot": "0061971430", "pallet_qty": 17, "bags": 1020, ...},
  {"container_id": "TCKU6572196", "seal": "1123099", "has_vgm": true,  "lot": "0059506694", "pallet_qty": 1,  "bags": 60,   ...},
  {"container_id": "",            "seal": "",        "has_vgm": false, "lot": "0061971430", "pallet_qty": 16, "bags": 960,  ...},
  {"container_id": "MRKU5984946", "seal": "1122374", "has_vgm": true,  "lot": "0061971430", "pallet_qty": 17, "bags": 1020, ...}
]

Self-check before finalizing: sum every row's "bags" field and compare it
to the document's own printed "Total:" line. If your sum is short by
roughly one container's worth of bags, you almost certainly did what this
example warns against — merged or dropped a continuation row instead of
emitting it separately. Re-read the table and fix it before responding.

══════════════════════════════════════════
WORKED EXAMPLE 5 — TWO CONTAINER IDs ONE LINE APART (the exact shape that
has caused real, repeated extraction failures — if you learn only one
example, learn this one)
══════════════════════════════════════════
VISUAL SIGNATURE TO WATCH FOR: an ID line, then a seal line, then ANOTHER
ID line immediately — two container IDs separated by just the first one's
seal, with no blank line anywhere between them. This is what a single-lot
container followed by the next container looks like. It is common, it is
correct, and it is NOT a misprint:

    HAMU5140859  ...  0061850305  17 PAL  1020  ...  29.7550 MT  ...  25.5000 MT
      1039376
    FANU3717244  ...  0061785467   2 PAL   120  ...  29.7550 MT  ...   3.0000 MT
      1029646
                 ...  0061837188  15 PAL   900  ...                  22.5000 MT

STEP 1 for this fragment — scan the leftmost column ALONE, ignoring all
data: you see "HAMU5140859", then "1039376" (7 digits = a seal, not an ID),
then "FANU3717244", then "1029646" (seal), then nothing. So
container_ids_seen gets BOTH: ["HAMU5140859", "FANU3717244"]. Two IDs, so
there must be TWO VGM values below (29.7550 and 29.7550 — there are), so
exactly TWO of your rows must have has_vgm = true.

STEP 2 — three data lines → exactly three row entries:
  Line 1: leftmost cell = "HAMU5140859" → new container, 1020 bags, its
          only row.
  Line 2: leftmost cell = "FANU3717244" → NEW CONTAINER, 120 bags. Read
          the cell: there IS text in it, so this is an opening row, full
          stop. Do NOT let the fact that HAMU5140859 sits directly above
          with no gap make you treat this as HAMU5140859's continuation.
  Line 3: leftmost cell EMPTY → continuation of FANU3717244 (the container
          opened on Line 2 — NOT Line 1), 900 bags, container_id = "".

Expected JSON for these three physical rows:
[
  {"container_id": "HAMU5140859", "seal": "1039376", "has_vgm": true,  "lot": "0061850305", "pallet_qty": 17, "bags": 1020, ...},
  {"container_id": "FANU3717244", "seal": "1029646", "has_vgm": true,  "lot": "0061785467", "pallet_qty": 2,  "bags": 120,  ...},
  {"container_id": "",            "seal": "",        "has_vgm": false, "lot": "0061837188", "pallet_qty": 15, "bags": 900,  ...}
]

❌ THE ACTUAL OBSERVED FAILURE — do not reproduce this:
[
  {"container_id": "HAMU5140859", "seal": "1039376", "has_vgm": true,  "bags": 1020, ...},
  {"container_id": "",            "seal": "",        "has_vgm": false, "bags": 120,  ...},   ← WRONG
  {"container_id": "",            "seal": "",        "has_vgm": false, "bags": 900,  ...}    ← WRONG
]
Here FANU3717244's ID was read as blank, so its 120 + 900 = 1020 bags all
got absorbed into HAMU5140859 (giving it 2040) and FANU3717244 vanished
from the output entirely, even though its ID is plainly printed. Symptom to
self-check for: one container ending up with roughly DOUBLE the bags of
every other container in the same document, while an ID from your Step 1
list has no row of its own.

⚠️ THE SAME FAILURE ALSO HAPPENS ACROSS A PAGE BREAK. When a container's
continuation row is the FIRST data line on a new page, that line has an
empty leftmost cell and belongs to the container from the PREVIOUS page —
it does NOT belong to the next ID printed below it on the new page:

    ── page 1 ends ──
    HAMU3592000  ...  0061785467   4 PAL   240  ...  29.7550 MT  ...   6.0000 MT
      1029720
    ── page 2 begins ──
                 ...  0061850305  13 PAL   780  ...                  19.5000 MT
    TRHU4959944  ...  0061837188  17 PAL  1020  ...  29.7550 MT  ...  25.5000 MT
      1065753

  Correct: the 780-bag line is HAMU3592000's continuation (240 + 780 =
  1020), and TRHU4959944 keeps its OWN 1020-bag row.
  Observed failure: the 780-bag line was labeled TRHU4959944, which then
  pushed TRHU4959944's real 1020-bag row into a blank-ID row — corrupting
  BOTH containers at once. Carry the open container across the page break;
  a new page never resets which container is currently open.

══════════════════════════════════════════
OUTPUT FORMAT
══════════════════════════════════════════
{
  "delivery_no": "string",
  "sto": "string",
  "sabic_po": "string",
  "sabic_delivery": "string",
  "partner_sto": "string",
  "total_pallets": 0,
  "total_bags": 0,
  "container_ids_seen": ["AAAA1111111", "BBBB2222222"],
  "rows": [
    {
      "container_id": "string or empty",
      "seal": "string or empty",
      "has_vgm": true,
      "product": "string",
      "pkg_code": "string",
      "lot": "string",
      "pallet_qty": 17,
      "bags": 1020,
      "gross_weight": 25.993,
      "net_weight": 25.5,
      "weight_unit": "MT",
      "delivery_number": "string or empty"
    }
  ]
}"""

INVOICE_PROMPT = """You are a shipping-document data extractor. Extract fields from this Commercial Invoice PDF. Return ONLY JSON — no markdown.

Return EXACTLY ONE JSON object for the whole invoice, even when the invoice
has many line items across several pages. Never return one object per line
item and never return more than one code block.

- "invoice_no": Invoice Number.
- "sales_ref": Sales Ref base number before slash (e.g. "4506618575" from "4506618575/0010").
- "delivery_no": Delivery No base number before slash. If it is not in the
  header, take it from the "Delivery Number" column of the line items.
- "product": Product description from line items. This field is placed
  verbatim into the final output, so get it character-for-character exact.

  Trademark/registered/copyright symbols: on many invoices these render as
  a small raised mark stuck directly against the word with no space (e.g.
  a raised "TM" right after "FORTIFY"). That raised mark is the ™ symbol —
  it is NOT the two letters "T" and "M". Self-check before you output this
  field: if what you're about to write contains "TM" glued onto a word with
  no space before it (e.g. "FORTIFYTM"), that is this exact mistake — fix
  it by replacing "TM" with the single character ™ (e.g. "FORTIFY™"). Same
  correction for a raised "R" → ® and a raised "C" → ©.
  Example: invoice shows FORTIFY with a raised trademark mark, followed by
  "C0570D 145" → output "product": "FORTIFY™ C0570D 145", never
  "FORTIFYTM C0570D 145".
  Write the product on ONE line (join wrapped lines with a single space) and
  write each word only once.
- "shipment_no": Shipment Number.
- "line_qtys": the quantity of EVERY line item on EVERY page, in order, each
  copied exactly as a plain number (e.g. [13750.000, 9625.000]). Do NOT add
  them up and do NOT write any arithmetic such as "+"; just list them.
- "unit": Unit of measure (e.g. "MT").

{
  "invoice_no": "string",
  "sales_ref": "string",
  "delivery_no": "string",
  "product": "string",
  "shipment_no": "string",
  "line_qtys": [number],
  "unit": "string"
}"""


# ═══════════════════════════════════════════════════════════════════════════
# EXTRACTION FUNCTIONS
# ═══════════════════════════════════════════════════════════════════════════
def _to_kg(value, unit="MT"):
    """Convert weight to KG. MT × 1000, KG passthrough."""
    val = _num(value, 0)
    if not val:
        return 0
    if unit.upper().strip() == "MT":
        return round(val * 1000, 3)
    return round(val, 3)


def _determine_pkg_type(net_weight_kg, bags):
    """net_weight_kg / bags > 50 → 'Big Bags', else 'Bags'."""
    if not bags or bags == 0:
        return "Bags"
    per_bag = net_weight_kg / bags
    return "Big Bags" if per_bag > 50 else "Bags"


def extract_mbl(pdf_path: str) -> dict:
    data = call_gemini(MBL_PROMPT, pdf_path=pdf_path, max_output_tokens=16384)
    if isinstance(data, list):
        data = next((d for d in data if isinstance(d, dict)), None)
    if not isinstance(data, dict):
        raise RuntimeError("MBL extraction returned no usable data — check the MBL PDF is readable.")
    _dump_json(pdf_path, "mbl_raw.json", data)

    containers = []
    prompt_text = MBL_PROMPT.upper().replace(" ", "")
    data["prompt_echo_ids"] = []
    for c in data.get("containers") or []:
        if not isinstance(c, dict):
            continue
        cid, seal = _fix_container_id(c.get("id"), c.get("seal"))
        if not cid:
            # Gemini couldn't read this container's number (null id) — it can't
            # be matched to anything downstream, so skip it rather than crash.
            print(f"  [MBL WARNING] Container with no id skipped: {c}")
            continue
        if len(cid) == 11 and cid in prompt_text:
            # The model copied an example id out of the prompt instead of
            # reading the document (seen live: a prompt example id replaced
            # the real container at the bottom of a Hapag main page). It is
            # never real data — drop it and let validate() report it.
            print(f"  [MBL WARNING] Container {cid} is copied from the prompt, not the PDF — dropped")
            data["prompt_echo_ids"].append(cid)
            continue
        c["id"] = cid
        c["seal"] = seal
        containers.append(c)

    # One container whose bags differ from all the others, where the MBL's own printed total proves the common
    # value is right for it too → the model took the shipment summary (or similar) for that container.
    data["bags_repaired"] = []
    total_pk = int(_num(data.get("total_packages"), 0))
    bag_vals = [int(_num(c.get("bags"), 0)) for c in containers]
    if total_pk and len(containers) >= 3 and sum(bag_vals) != total_pk:
        from collections import Counter
        common, n = Counter(bag_vals).most_common(1)[0]
        odd = [c for c, b in zip(containers, bag_vals) if b != common]
        if common and n == len(containers) - 1 and common * len(containers) == total_pk:
            c = odd[0]
            others_wt = [_num(o.get("net_weight_mt"), 0) for o in containers if o is not c]
            print(f"  [MBL FIX] {c['id']}: bags {c.get('bags')} -> {common} (MBL total {total_pk} BAGS)")
            data["bags_repaired"].append((c["id"], c.get("bags"), common))
            c["bags"] = common
            if others_wt and len(set(others_wt)) == 1:
                c["net_weight_mt"] = others_wt[0]
    data["containers"] = containers
    for key in ("ref_nos",):
        data[key] = data.get(key) or []
    for key in ("port_of_loading", "port_of_discharge", "delivery_no", "mbl_no", "vessel"):
        data[key] = _s(data.get(key))
    _dump_json(pdf_path, "mbl.json", data)
    return data


def _s(value) -> str:
    """
    Safely stringify a Gemini-extracted field. A JSON null comes back as
    Python None, and plain str(None) == "None" — a non-empty, truthy string
    that silently poisons every `x or fallback` / `if x:` check downstream.
    Use this anywhere a string field comes straight from Gemini's JSON.
    """
    return "" if value is None else str(value)


def _num(value, default=0):
    """
    Coerce a Gemini-extracted numeric field to a number, safely handling
    None, missing keys, empty strings, and stray non-numeric junk.
    Use this everywhere a number comes straight from Gemini's JSON —
    dict.get(key, default) does NOT protect against an explicit `null`.
    """
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return value
    try:
        s = str(value).strip()
        if not s:
            return default
        return float(s) if "." in s else int(s)
    except (TypeError, ValueError):
        return default

def _missing_container_ids(data: dict) -> list[str]:
    """Container IDs the model listed in its own STEP 1 inventory of the ID
    column ("container_ids_seen", see PKG_LIST_PROMPT) that never turned up
    as the container_id of any row.

    That gap IS the failure mode this document family keeps hitting: an ID
    is plainly printed, the model sees it (it lists it here), but when it
    then walks the data rows it binds that container's row to the container
    printed above instead — so the bags still total correctly and the
    bag-sum gate notices nothing, while one container silently disappears.

    Returns [] when the model didn't return the inventory at all (older
    responses, and layouts where it isn't meaningful) so this can never
    manufacture a false failure out of a missing field.
    """
    seen = data.get("container_ids_seen")
    if not isinstance(seen, list):
        return []

    in_rows = set()
    for row in data.get("rows", []):
        raw = (row.get("container_id") or "").strip()
        if raw:
            in_rows.add(_fix_container_id(raw)[0])

    missing = []
    for raw in seen:
        cid = _fix_container_id(_s(raw).strip())[0]
        if cid and cid not in in_rows and cid not in missing:
            missing.append(cid)
    return missing


_SUMMARY_PRODUCTS = ("TOTAL", "SUB TOTAL", "SUBTOTAL", "GRAND TOTAL")


def _group_rows(rows: list) -> list[dict]:
    """Flat, order-preserved Gemini rows → lines carrying their container id.

    A row opens a new container when it prints its own container id AND
    either has a VGM value or the id is a complete, well-formed id. The old
    rule required has_vgm too, so a row whose id was read correctly but
    whose VGM cell was missed got silently folded into the container ABOVE
    (its id dropped, its bags/weights added to the wrong container). A
    complete printed id is the stronger signal, so it wins. Truncated ids
    still need has_vgm, as before (page-break fragments).
    """
    def _vgm(row):
        v = row.get("has_vgm")
        return v.strip().lower() == "true" if isinstance(v, str) else bool(v)

    lines = []
    current_cid, current_seal = None, None
    for idx, row in enumerate(rows):
        has_vgm = _vgm(row)

        raw_cid = (row.get("container_id") or "").strip()
        if raw_cid:
            cid, seal = _fix_container_id(raw_cid, row.get("seal", ""))
            complete = len(cid) == 11 and bool(_CONTAINER_RE.match(cid))
            # Page-break case: a continuation lot at the top of a page (no VGM) sometimes comes back labelled
            # with the NEXT container's id, whose real opening row (with VGM) follows. Such a row belongs to
            # the container already open, not to the next one.
            if not has_vgm and current_cid and any(
                    _vgm(r) and _fix_container_id((r.get("container_id") or "").strip())[0] == cid
                    for r in rows[idx + 1:]):
                complete = False
            if has_vgm or complete:
                if cid != current_cid:
                    current_cid, current_seal = cid, seal
                elif seal:
                    current_seal = seal

        if current_cid is None:
            continue

        product = (row.get("product") or "").strip()
        if product.upper().replace(":", "").strip() in _SUMMARY_PRODUCTS:
            continue

        lines.append({
            "container_id": current_cid,
            "seal":         current_seal,
            "product":      product,
            "pkg_code":     row.get("pkg_code", ""),
            "lot":          row.get("lot", ""),
            "pallet_qty":   _num(row.get("pallet_qty"), 0),
            "bags":         _num(row.get("bags"), 0),
            "gross_weight": _num(row.get("gross_weight"), 0),
            "net_weight":   _num(row.get("net_weight"), 0),
            "weight_unit":  (row.get("weight_unit") or "MT").strip().upper(),
            "delivery_number": _s(row.get("delivery_number")).strip(),
        })
    return lines


def _expected_bags(cid: str, expected: dict):
    """MBL bag count for this container. When every MBL container carries the
    SAME count (the common full-load case, e.g. all 1020), a container the
    MBL misread or missed is assumed to carry it too — only used for checks,
    never written to the output."""
    if cid in expected:
        return expected[cid]
    values = set(expected.values())
    if len(expected) >= 2 and len(values) == 1:
        return next(iter(values))
    return None


def _container_sums(lines: list) -> dict:
    sums = {}
    for ln in lines:
        sums[ln["container_id"]] = sums.get(ln["container_id"], 0) + ln["bags"]
    return sums


def _bad_containers(lines: list, expected: dict) -> list:
    """[(cid, packing-list bags, MBL bags)] for every container in `lines`
    whose own rows don't add up to the MBL's count for it."""
    if not expected:
        return []
    bad = []
    for cid, got in _container_sums(lines).items():
        exp = _expected_bags(cid, expected)
        if exp is not None and got != exp:
            bad.append((cid, got, exp))
    return bad


def _assemble_from_attempts(attempts: list, best_idx: int, expected: dict):
    """Keep the best attempt, but replace each container whose bags are wrong
    there with that container's rows from another attempt where they match
    the MBL exactly; also restore a container the best attempt lost entirely.
    Returns None when nothing could be improved."""
    base = attempts[best_idx][1]
    by_attempt = []
    for _, lines, _, _ in attempts:
        groups = {}
        order = []
        for ln in lines:
            if ln["container_id"] not in groups:
                groups[ln["container_id"]] = []
                order.append(ln["container_id"])
            groups[ln["container_id"]].append(ln)
        by_attempt.append((order, groups))

    def good_rows(cid):
        exp = _expected_bags(cid, expected)
        if exp is None:
            return None
        for i, (_, groups) in enumerate(by_attempt):
            if i != best_idx and cid in groups and sum(l["bags"] for l in groups[cid]) == exp:
                return groups[cid]
        return None

    base_order, base_groups = by_attempt[best_idx]
    order = list(base_order)
    # Containers another attempt found (with a correct count) that the best
    # attempt lost entirely — insert after the same neighbour as there.
    for i, (o, groups) in enumerate(by_attempt):
        if i == best_idx:
            continue
        for pos, cid in enumerate(o):
            if cid in order or cid not in expected or good_rows(cid) is None:
                continue
            prev = o[pos - 1] if pos else None
            order.insert(order.index(prev) + 1 if prev in order else len(order), cid)

    changed = False
    out = []
    for cid in order:
        rows = base_groups.get(cid)
        exp = _expected_bags(cid, expected)
        if rows is None or (exp is not None and sum(l["bags"] for l in rows) != exp):
            alt = good_rows(cid)
            if alt is not None:
                rows, changed = alt, True
        if rows:
            out.extend(dict(l) for l in rows)
    return out if changed else None


# ═══════════════════════════════════════════════════════════════════════════
# EXACT ROWS FROM THE PDF TEXT — the standard SABIC packing-list table
# ═══════════════════════════════════════════════════════════════════════════
# A text PDF prints every table line on one line of text:
#   SEKU6367928 LLDPE P438J 149 149 0063986861 60 1.5280 MT 29.7380 MT 1.5000 MT   <- container's first row (+ VGM)
#   1093501                                                                           <- its seal
#   LLDPE P438J 149 149 0063986879 960 24.4480 MT 24.0000 MT                          <- more lots of that container
#   Total: 0 17340 441.5920 MT 505.5460 MT 433.5000 MT
# Read this way nothing can shift between containers (the model sometimes moved a lot across a page break or a
# multi-lot container). Used only when it reconciles exactly; any other layout / a scanned PDF falls back to Gemini.

_W = r"([\d.,]+)\s*(MT|KGS?|KG)"
_PKL_ROW_RE = re.compile(
    r"^(?:(?P<cid>[A-Z]{4}\s?\d{7})\s+)?(?P<product>\S.*?)\s+(?P<pkg>\d{2,4})\s+(?P<lot>[0-9A-Z]{8,12})\s+"
    r"(?:(?P<pal>\d+)\s*PAL\s+)?(?P<bags>\d+)\s+" + _W + r"\s+(?:" + _W + r"\s+)?" + _W + r"\s*$")
_PKL_SEAL_RE = re.compile(r"^[A-Z0-9]{5,12}$")
# "Total: 0 17340 441.5920 MT ..." and "Total: 360 PAL 21600 443.3800 MT ..." (pallet count may carry "PAL")
_PKL_TOTAL_RE = re.compile(r"^Total:?\s+(?:\d+\s*(?:PAL\w*\s+)?)?(\d+)\s+[\d.,]+\s*(?:MT|KGS?)", re.I)


def _w(text: str) -> float:
    t = text.strip()
    if "," in t and "." in t:                     # 1,234.5 / 1.234,5
        t = t.replace(",", "") if t.rfind(".") > t.rfind(",") else t.replace(".", "").replace(",", ".")
    elif "," in t:
        t = t.replace(",", ".")
    return float(t)


def _parse_pkl_text(pdf_path: str) -> dict | None:
    """{"rows": [...same shape as the model's rows...], "total_bags": int} read from the PDF's text, or None when the
    PDF has no such table (scan, other layout)."""
    try:
        import pdfplumber
        with pdfplumber.open(pdf_path) as pdf:
            text = "\n".join((p.extract_text() or "") for p in pdf.pages)
    except Exception as e:                                   # noqa: BLE001 — Gemini stays the fallback
        print(f"  [PKL TEXT] could not read the PDF text ({e}) — using the model's rows")
        return None
    rows, total, last_cid_row = [], 0, None
    for raw in text.splitlines():
        line = " ".join(raw.split())
        if line.startswith("-->"):                          # Kemya marks continuation lots with "-->"
            line = line[3:].strip()
        if not line:
            continue
        m = _PKL_ROW_RE.match(line)
        if m:
            cid = (m.group("cid") or "").replace(" ", "")
            vgm = m.group(9) is not None
            row = {"container_id": cid, "seal": "", "has_vgm": bool(cid) and vgm,
                   "product": m.group("product").strip(), "pkg_code": m.group("pkg"), "lot": m.group("lot"),
                   "pallet_qty": int(m.group("pal") or 0), "bags": int(m.group("bags")),
                   "gross_weight": _w(m.group(7)), "net_weight": _w(m.group(11)),
                   "weight_unit": "MT" if m.group(8).upper() == "MT" else "KG", "delivery_number": ""}
            rows.append(row)
            last_cid_row = row if cid else None
            continue
        if last_cid_row is not None and not last_cid_row["seal"] and _PKL_SEAL_RE.match(line) and any(c.isdigit() for c in line):
            last_cid_row["seal"] = line                        # the line under a container's first row
            last_cid_row = None
            continue
        t = _PKL_TOTAL_RE.match(line)
        if t:
            total = int(t.group(1))
        last_cid_row = None
    if not rows or not rows[0]["container_id"]:
        return None
    return {"rows": rows, "total_bags": total}


def _pkl_text_rows_ok(parsed: dict, expected: dict) -> tuple[bool, str]:
    """Use the text rows only when they add up: the printed Total, and (when the MBL gives them) every container's
    own bag count."""
    lines = _group_rows(parsed["rows"])
    got = sum(l["bags"] for l in lines)
    if not parsed["total_bags"]:
        # No readable Total line — still exact when the MBL lists the same containers and every one of them
        # adds up to its own MBL bag count.
        ids = {l["container_id"] for l in lines}
        if expected and ids == set(expected) and not _bad_containers(lines, expected):
            return True, f"no Total line, but all {len(ids)} containers match the MBL ({got} bags)"
        return False, "no Total line"
    if got != parsed["total_bags"]:
        return False, f"rows add up to {got} bags, the Total line says {parsed['total_bags']}"
    # Rows read from the PDF text that add up to the document's own Total are exact. Do NOT reject them because
    # the MBL disagrees — the MBL is itself a model extraction and can be the wrong side (seen: the shipment
    # summary "432.000 MT" read as the last container's bag count). validate() reports any MBL difference.
    bad = _bad_containers(lines, expected)
    if bad:
        print(f"  [PKL TEXT] rows match the printed Total; MBL differs on {bad} — keeping the PDF rows")
    return True, f"{len(parsed['rows'])} rows, {len({l['container_id'] for l in lines})} containers, {got} bags"


MBL_CONTAINER_HINT_BLOCK = """
══════════════════════════════════════════
KNOWN CONTAINER IDS (from the Master Bill of Lading)
══════════════════════════════════════════
The following container IDs are confirmed to be in this shipment. Use
this as your reference — every one of these MUST appear in your output,
each with its own row(s). If you finish transcribing and any of these
IDs is missing from your output, you missed a container boundary
somewhere — go back and re-scan.
 
{container_id_list}
 
Total containers expected: {container_count}
 
⚠️ CRITICAL: Do NOT skip any of these. If a container ID in this list
does not appear to have its own row with a VGM value, look again — it
is there, likely at a boundary where one container's single row sits
directly against the next container's row with no blank line between
them (see WORKED EXAMPLE 3). Every ID listed here HAS its own row
with its own container_id and VGM printed on it — if you're about to
output container_id="" for a row, check this list first: the ID is
probably printed on that line but was hard to read due to the layout.
 
Also use this list to validate container IDs you extract — if what you
read differs from an ID in this list by only one or two characters, you
likely misread a character; use the listed ID instead. If what you read is
clearly a different number, keep what is PRINTED — the list itself can be
wrong, and the packing list is the source for its own rows.
"""
 
 
# ═══════════════════════════════════════════════════════════════════════════
# UPDATED extract_packing_list — now accepts mbl dict
# ═══════════════════════════════════════════════════════════════════════════
 
def extract_packing_list(pdf_path: str, mbl: dict = None) -> dict:
    """
    Gemini returns FLAT, order-preserved rows[] (one row = one table line,
    transcribed as-is, no grouping decisions). Python groups them into
    containers deterministically using has_vgm.
 
    If mbl is provided, injects the known container ID list into the
    prompt so Gemini knows exactly which containers to expect — this
    prevents missed container boundaries (e.g. FANU3717244-type failures
    at single-lot junctions with no blank-line gap).
 
    Occasionally the model drops or misattributes a physical row — most
    often at a junction where a single-lot container's row sits directly
    against the next container's row with no blank-line gap between them
    (see WORKED EXAMPLE 3 in the prompt). That failure is invisible to
    has_vgm-based grouping (it operates on whatever rows it's handed) but
    is cheaply detectable: sum every row's own "bags" and compare it to
    the document's own printed total ("total_bags", read from the table's
    "Total:" footer row). A mismatch means a row went missing/duplicated.
    temperature=0.0 is deterministic, so a bare retry on identical input
    reliably reproduces the identical mistake (confirmed: the same document
    failed the same way twice in a row) — retries instead run at a higher
    temperature to give the model a different sampling path, keeping
    whichever attempt reconciles first (or the closest miss if none do).
    """
    # ── Build prompt — base + optional MBL container hint ─────────────
    prompt = PKG_LIST_PROMPT
 
    if mbl and mbl.get("containers"):
        container_ids = [c["id"] for c in mbl["containers"] if c.get("id")]
        if container_ids:
            hint = MBL_CONTAINER_HINT_BLOCK.format(
                container_id_list="\n".join(f"  - {cid}" for cid in container_ids),
                container_count=len(container_ids),
            )
            # Insert before the OUTPUT FORMAT section
            if "══════════════════════════════════════════\nOUTPUT FORMAT" in prompt:
                prompt = prompt.replace(
                    "══════════════════════════════════════════\nOUTPUT FORMAT",
                    hint + "\n══════════════════════════════════════════\nOUTPUT FORMAT",
                )
            else:
                prompt = prompt + "\n" + hint
            print(f"  [EXTRACT] Injected {len(container_ids)} known container IDs from MBL into prompt")
 
    # Per-container bag counts printed on the MBL (e.g. "SLAC*:1020 BAGS").
    # When present they are an answer key PER CONTAINER, much stronger than
    # the document-wide total: a row dropped from container A, or a lot
    # pushed from A onto B, leaves the total check blind in some cases but
    # always breaks A's (and B's) own count.
    mbl_expected = {}
    for c in (mbl or {}).get("containers", []) or []:
        b = _num(c.get("bags"), 0)
        if c.get("id") and b:
            mbl_expected[c["id"]] = int(b)

    # The table read straight from the PDF text: exact when it reconciles, so the model's rows are not needed
    # (the model still reads the header: STO, PO, delivery ...).
    text_rows = _parse_pkl_text(pdf_path)
    if text_rows:
        ok, why = _pkl_text_rows_ok(text_rows, mbl_expected)
        print(f"  [PKL TEXT] {'using the PDF text rows' if ok else 'not used'}: {why}")
        if not ok:
            text_rows = None

    MAX_ATTEMPTS = 1 if text_rows else 3
    attempts = []   # (data, flat_lines, diff, per-container status)
    best = None

    for attempt in range(MAX_ATTEMPTS):
        temperature = 0.0 if attempt == 0 else 0.4
        data = call_gemini(prompt, pdf_path=pdf_path,
                            max_output_tokens=16384, temperature=temperature)
        suffix = "" if attempt == 0 else f"_retry{attempt}"
        _dump_json(pdf_path, f"pkg_list_raw{suffix}.json", data)

        if isinstance(data, list):
            data = next((d for d in data if isinstance(d, dict)), {})
        if not isinstance(data, dict):
            data = {}
        data["rows"] = _repair_split_container_ids(
            [r for r in (data.get("rows") or []) if isinstance(r, dict)]
        )
        if text_rows:                                # exact rows from the PDF text replace the model's
            data["rows"] = [dict(r) for r in text_rows["rows"]]
            data["total_bags"] = text_rows["total_bags"]
        lines = _group_rows(data["rows"])
        row_bag_sum = sum(ln["bags"] for ln in lines)
        doc_total_bags = _num(data.get("total_bags"), 0)
        # row_bag_sum == 0 means the layout has no per-row bags column at all
        # (e.g. SABIC-direct/US export) — nothing to reconcile here; bags are
        # derived later from the MBL's per-container counts (see build_rows).
        diff = abs(row_bag_sum - doc_total_bags) if (doc_total_bags and row_bag_sum) else 0
        bad = _bad_containers(lines, mbl_expected) if row_bag_sum else []

        print(f"  [EXTRACT] Attempt {attempt + 1} (temp={temperature}): "
              f"row-sum bags={row_bag_sum} vs document total={doc_total_bags} "
              f"(diff={diff}); containers off vs MBL: {bad or 'none'}")

        attempts.append((data, lines, diff, bad))
        score = (diff, len(bad))
        if best is None or score < best[0]:
            best = (score, len(attempts) - 1)
        if diff == 0 and not bad:
            break

    data, flat_lines, best_diff, best_bad = attempts[best[1]]

    # Nothing fully reconciled — assemble per container: for every container
    # whose rows are wrong in the best attempt, take its rows from another
    # attempt where that container's own bags match the MBL exactly.
    if (best_diff or best_bad) and len(attempts) > 1 and mbl_expected:
        assembled = _assemble_from_attempts(attempts, best[1], mbl_expected)
        if assembled is not None:
            a_sum = sum(ln["bags"] for ln in assembled)
            doc_total_bags = _num(data.get("total_bags"), 0)
            a_diff = abs(a_sum - doc_total_bags) if doc_total_bags else 0
            a_bad = _bad_containers(assembled, mbl_expected)
            if (a_diff, len(a_bad)) < (best_diff, len(best_bad)):
                print(f"  [EXTRACT] Assembled per-container from {len(attempts)} attempts: "
                      f"diff={a_diff}, containers off: {a_bad or 'none'}")
                flat_lines, best_diff, best_bad = assembled, a_diff, a_bad

    if best_diff or best_bad:
        print(f"  [EXTRACT WARNING] Packing list never fully reconciled after "
              f"{len(attempts)} attempts — off by {best_diff} bags from the "
              f"document total; containers off vs MBL: {best_bad or 'none'}. "
              f"This shipment needs manual verification.")

    _dump_json(pdf_path, "pkg_list_raw.json", data)

    document_delivery_no = _s(data.get("delivery_no", "")).strip()
    if not document_delivery_no:
        # Layout C's table carries "delivery_number" per row instead of a
        # document-level header field (see PKG_LIST_PROMPT) — asking Gemini
        # to mirror that into delivery_no itself proved unreliable (the same
        # class of cross-referencing miss as the split container-id case),
        # so Python does the mirroring deterministically instead.
        for ln in flat_lines:
            if ln["delivery_number"]:
                document_delivery_no = ln["delivery_number"]
                break
 
    result = {
        "delivery_no":    document_delivery_no,
        "sto":            _fix_sales_order_no(data.get("sto", "")),
        "sabic_po":       _fix_sales_order_no(data.get("sabic_po", "")),
        "sabic_delivery": data.get("sabic_delivery", ""),
        "partner_sto":    _fix_sales_order_no(data.get("partner_sto", "")),
        "total_pallets":  _num(data.get("total_pallets"), 0),
        "total_bags":     _num(data.get("total_bags"), 0),
        "lines":          flat_lines,
        # Non-zero when the row-level bag counts never reconciled against
        # the document's own printed total across all extraction attempts
        # (see the retry loop above) — a strong signal that a row was
        # dropped or its data got misattributed to the wrong container.
        # Surfaced in validate() so this isn't a console-only warning.
        "bag_reconciliation_diff": best_diff or 0,
        # Containers whose packing-list bag sum never matched the MBL's own
        # per-container count in any attempt: [(cid, pkl_bags, mbl_bags)].
        "container_bag_mismatches": best_bad,
    }
 
    _dump_json(pdf_path, "pkg_list.json", result)
    n_containers = len({ln["container_id"] for ln in flat_lines})
    print(f"  [PKG LIST] Grouped {len(flat_lines)} rows into {n_containers} containers")
    return result
 

def _clean_product(text) -> str:
    """Undo the vision model's known symbol mistakes on product names:
    wrapped lines ("...MLLDPE\\nETHYLENE..."), doubled marks ("SUPEER™™"),
    and a stray "T" left from a half-corrected raised TM ("SUPEERT™") when
    the same word appears correctly elsewhere in the text ("SUPEER™")."""
    s = re.sub(r"\s+", " ", _s(text)).strip()
    s = re.sub(r"([™®©])\1+", r"\1", s)
    for word in set(re.findall(r"(\w+)T™", s)):
        if re.search(rf"\b{re.escape(word)}™", s):
            s = re.sub(rf"\b{re.escape(word)}T™", f"{word}™", s)
    return s


def _normalise_invoice(data) -> dict:
    """Whatever shape Gemini returned (one object, [{...}], one object per
    line item, qty or line_qtys), produce one dict with a numeric "qty"."""
    dicts = [d for d in (data if isinstance(data, list) else [data]) if isinstance(d, dict)]
    merged: dict = {}
    for d in dicts:
        for k, v in d.items():
            if k not in ("qty", "line_qtys") and merged.get(k) in (None, "") and v not in (None, ""):
                merged[k] = v

    line_qtys = []
    for d in dicts:
        lq = d.get("line_qtys")
        if isinstance(lq, list) and lq:
            line_qtys.extend(_num(q, 0) for q in lq)
    if line_qtys:
        merged["qty"] = sum(line_qtys)
        merged["line_qtys"] = line_qtys
    else:
        merged["qty"] = sum(_num(d.get("qty"), 0) for d in dicts)

    if merged.get("product"):
        merged["product"] = _clean_product(merged["product"])
    return merged


def extract_invoice(pdf_path: str) -> dict:
    data = _normalise_invoice(call_gemini(INVOICE_PROMPT, pdf_path=pdf_path, call_label="invoice"))
    _dump_json(pdf_path, "invoice.json", data)
    return data


# ═══════════════════════════════════════════════════════════════════════════
# MBL CROSS-REFERENCE — REPAIR MISSING/TRUNCATED CONTAINER IDS
# ═══════════════════════════════════════════════════════════════════════════

def repair_container_ids_via_mbl(mbl: dict, pkl: dict) -> dict:
    """
    Safety net for a packing-list row whose container_id came back
    missing (None) or truncated (doesn't match the 4-letter+7-digit
    format) — usually a page break that confused the vision model badly
    enough that _repair_split_container_ids()'s "next row is a bare digit
    fragment" pattern doesn't apply (the fragment gets lost entirely
    instead of showing up as its own row). The MBL already has the
    complete, correct container list for this shipment, so cross-
    referencing against it can resolve most of these:

      1. PREFIX MATCH: a truncated id (e.g. "HLBU3289") is the literal
         start of exactly one not-yet-claimed MBL container id — a
         truncation can only ever be a prefix of its real id, so this is
         safe whenever there's exactly one candidate.
      2. ELIMINATION: after every row with a complete id (or one just
         resolved by #1) is set aside, if there's EXACTLY ONE MBL
         container id left unclaimed and EXACTLY ONE packing-list row
         still missing an id entirely, they must be each other.
      3. DUPLICATE CLEANUP: if, after #1 and #2, EVERY real MBL container
         is already claimed by some other row, a row still left over
         cannot be a genuine distinct container — there's no room for one
         in the known inventory. If that row's (lot, net_weight,
         gross_weight) exactly matches an already-claimed row, Gemini
         extracted the same physical line twice — once correctly, once
         garbled with the id lost (typically a leftover page-break
         fragment, e.g. a stray "988" it couldn't attach anywhere,
         smeared onto a copy of the next real row's data). Drop it so it
         doesn't silently double-count that line's weight/pallets/bags.

    Deliberately conservative throughout: never assigns or drops on a
    guess. #1/#2 never assign when more than one candidate remains
    possible (weight/lot alone are often NOT unique fingerprints — e.g.
    two DIFFERENT real containers in the same shipment can legitimately
    share both the same lot and the same net weight). #3 only drops when
    the inventory is provably full AND there's an exact duplicate — a
    row that's merely unresolved, with no matching twin, is left alone
    rather than discarded on a hunch.
    """
    lines = pkl.get("lines", [])
    mbl_ids = [c["id"] for c in mbl.get("containers", []) if c.get("id")]
    if not lines or not mbl_ids:
        return pkl

    def is_complete(cid) -> bool:
        return bool(cid) and bool(_CONTAINER_RE.match(str(cid)))

    # Pass 0 — a well-formed id that isn't on the MBL at all is a misread
    # (typically a page-break split like "HAMU132" / "8513" stitched into
    # "HAMU1132851" instead of "HAMU1328513"). Snap it to the single MBL id
    # within 2 edits; if none or several qualify, leave it alone.
    def _edit_distance(a: str, b: str) -> int:
        prev = list(range(len(b) + 1))
        for x, ca in enumerate(a, 1):
            cur = [x]
            for y, cb in enumerate(b, 1):
                cur.append(min(prev[y] + 1, cur[y - 1] + 1, prev[y - 1] + (ca != cb)))
            prev = cur
        return prev[-1]

    snapped = 0
    for ln in lines:
        cid = str(ln.get("container_id") or "").strip().upper()
        if is_complete(cid) and cid not in mbl_ids:
            near = [m for m in mbl_ids if _edit_distance(cid, m) <= 2]
            if len(near) == 1:
                print(f"  [ID REPAIR] {cid} not on MBL — snapped to {near[0]}")
                ln["container_id"] = near[0]
                snapped += 1

    claimed = {ln["container_id"] for ln in lines if is_complete(ln.get("container_id"))}
    broken = [
        (i, str(ln.get("container_id") or "").strip().upper())
        for i, ln in enumerate(lines)
        if not is_complete(ln.get("container_id"))
    ]

    fixed = 0

    # Pass 1 — prefix match for truncated (non-empty) ids.
    for i, raw in list(broken):
        if not raw:
            continue
        candidates = [cid for cid in mbl_ids if cid not in claimed and cid.startswith(raw)]
        if len(candidates) == 1:
            lines[i]["container_id"] = candidates[0]
            claimed.add(candidates[0])
            broken.remove((i, raw))
            fixed += 1

    # Pass 2 — elimination for whatever's left (empty, or a truncated id
    # that didn't prefix-match anything).
    remaining_mbl = [cid for cid in mbl_ids if cid not in claimed]
    if len(remaining_mbl) == 1 and len(broken) == 1:
        i, _ = broken[0]
        lines[i]["container_id"] = remaining_mbl[0]
        broken.pop()
        remaining_mbl = []
        fixed += 1

    if fixed:
        print(f"  [ID REPAIR] Resolved {fixed} missing/truncated container id(s) via MBL cross-reference")

    # Pass 3 — every real container is already accounted for, so anything
    # still broken can only be noise. Drop it if (and only if) it's an
    # exact duplicate of an already-claimed row's data.
    dropped = set()
    if not remaining_mbl and broken:
        def fingerprint(ln):
            return (ln.get("lot"), _num(ln.get("net_weight"), 0), _num(ln.get("gross_weight"), 0))

        claimed_fingerprints = {
            fingerprint(ln) for ln in lines if is_complete(ln.get("container_id"))
        }
        for i, _ in broken:
            if fingerprint(lines[i]) in claimed_fingerprints:
                dropped.add(i)

    if dropped:
        print(f"  [ID REPAIR] Dropped {len(dropped)} row(s) with no resolvable container id that exactly "
              f"duplicate another row's lot/weight — every real container is already accounted for, so this "
              f"can only be a hallucinated re-extraction, not a genuine extra line")
        lines = [ln for i, ln in enumerate(lines) if i not in dropped]

    still_broken = len(broken) - len(dropped)
    if still_broken:
        print(f"  [ID REPAIR] {still_broken} row(s) still have no resolvable container id — left as-is, needs manual review")

    pkl["lines"] = lines
    return pkl


# ═══════════════════════════════════════════════════════════════════════════
# MBL CROSS-CHECK — SAFETY NET FOR PAGE-BREAK ORPHANS
# ═══════════════════════════════════════════════════════════════════════════

def cross_check_containers(mbl: dict, pkl: dict) -> dict:
    """
    Use MBL per-container bag counts to detect and fix page-break orphan lots.
    Even with nested format, Gemini can still group a lot under the wrong container.
    This catches it mathematically.
    """
    from collections import OrderedDict

    # Seal fallback for when a container's last packing-list row gets
    # stolen away before it's used as the seal source (see below).
    mbl_seal_map = {c["id"]: c.get("seal", "") for c in mbl.get("containers", []) if c.get("id")}

    # Build expected bags per container from MBL
    mbl_expected = {}
    for c in mbl.get("containers", []):
        bags = c.get("bags") or 0
        if bags:
            mbl_expected[c["id"]] = int(bags)

    # Fallback: calculate from totals if MBL doesn't have per-container bags
    if not mbl_expected:
        mbl_containers = [c["id"] for c in mbl.get("containers", [])]
        if mbl_containers:
            total_bags = sum(ln.get("bags", 0) for ln in pkl.get("lines", []))
            num = len(mbl_containers)
            if total_bags and num and total_bags % num == 0:
                per = total_bags // num
                print(f"  [CROSS-CHECK] No per-container bags in MBL. "
                      f"Fallback: {total_bags} ÷ {num} = {per} each")
                for cid in mbl_containers:
                    mbl_expected[cid] = per

    if not mbl_expected:
        print("  [CROSS-CHECK] Cannot determine expected bags — skipping")
        return pkl

    lines = pkl.get("lines", [])
    if not lines:
        return pkl

    # Build container order and line indices
    container_order = []
    container_lines = OrderedDict()
    for i, ln in enumerate(lines):
        cid = ln["container_id"]
        if cid not in container_lines:
            container_order.append(cid)
            container_lines[cid] = []
        container_lines[cid].append(i)

    # Check consecutive pairs — iterative to handle cascades across 3+ containers.
    # A cascade happens when lot A stolen from container 1 → container 2,
    # and lot B stolen from container 2 → container 3, etc.
    MAX_ROUNDS = 5
    total_fixes = 0

    for round_num in range(MAX_ROUNDS):
        # Rebuild indices each round (after mutations from prior round)
        container_order = []
        container_lines_map = OrderedDict()
        for i, ln in enumerate(lines):
            cid = ln["container_id"]
            if cid not in container_lines_map:
                container_order.append(cid)
                container_lines_map[cid] = []
            container_lines_map[cid].append(i)

        fixes_this_round = 0
        for idx in range(len(container_order) - 1):
            under_cid = container_order[idx]
            over_cid = container_order[idx + 1]
            u_exp = mbl_expected.get(under_cid, 0)
            if not u_exp:
                continue

            u_act = sum(lines[i]["bags"] for i in container_lines_map[under_cid])
            o_act = sum(lines[i]["bags"] for i in container_lines_map[over_cid])

            # Under-container is short AND over-container has excess.
            # Require over_cid to have MORE THAN ONE row before stealing —
            # a steal must never fully drain a real container down to zero
            # rows (that container would then vanish entirely from the
            # output instead of just losing one misattached lot).
            if (u_act < u_exp and o_act > u_act
                    and len(container_lines_map[over_cid]) > 1):
                fi = container_lines_map[over_cid][0]
                stolen = lines[fi]
                # Only require the under-container to become correct
                if u_act + stolen["bags"] == u_exp:
                    print(f"  [CROSS-CHECK FIX] Lot {stolen['lot']} ({stolen['bags']} bags): "
                          f"{over_cid} → {under_cid}")
                    stolen["container_id"] = under_cid
                    if container_lines_map[under_cid]:
                        stolen["seal"] = lines[container_lines_map[under_cid][0]]["seal"]
                    else:
                        # under_cid was fully drained by an earlier steal
                        # this same round (a 3+ container cascade) — no
                        # packing-list row left to read its seal from.
                        stolen["seal"] = mbl_seal_map.get(under_cid, stolen["seal"])
                    container_lines_map[under_cid].append(fi)
                    container_lines_map[over_cid].remove(fi)
                    fixes_this_round += 1

        total_fixes += fixes_this_round
        if fixes_this_round == 0:
            break

    if total_fixes:
        print(f"  [CROSS-CHECK] Fixed {total_fixes} page-break orphan(s)")
    else:
        print(f"  [CROSS-CHECK] All containers match — no fixes needed")

    pkl["lines"] = lines
    return pkl


# ═══════════════════════════════════════════════════════════════════════════
# CROSS-DOCUMENT VALIDATION
# ═══════════════════════════════════════════════════════════════════════════

def _build_ref(ref_nos: list) -> str:
    cleaned = []
    # never raises on what an extraction returns: None, one string instead of a list, nested lists
    if ref_nos is None:
        ref_nos = []
    elif not isinstance(ref_nos, (list, tuple, set)):
        ref_nos = [ref_nos]
    ref_nos = [x for r in ref_nos for x in (r if isinstance(r, (list, tuple, set)) else [r])]
    for r in ref_nos:
        if not r:
            continue
        base = str(r).split("/")[0].strip()
        if base and base not in cleaned:
            cleaned.append(base)
    return " ".join(cleaned)


def reconcile_refs(mbl: dict, pkl: dict, inv: dict) -> dict:
    """Packing lists with a plant "Partner Order/STO" block print two order
    numbers that are often one digit apart. If the model put the partner
    number in sto while the partner_sto slot holds the number the MBL /
    invoice carry, swap them back (and say so in validate())."""
    sto = _s(pkl.get("sto")).strip()
    partner = _s(pkl.get("partner_sto")).strip()
    if not partner or pkl.get("sabic_po"):
        return pkl
    targets = {_build_ref(mbl.get("ref_nos", [])), _build_ref([inv.get("sales_ref", "")])} - {""}
    if targets and sto not in targets and partner in targets:
        print(f"  [REF FIX] Packing list sto {sto} is the partner order — using {partner}")
        pkl["sto"], pkl["partner_sto"] = partner, sto
        pkl["ref_swapped"] = (sto, partner)
    return pkl


def validate(mbl: dict, pkl: dict, inv: dict) -> list[str]:
    results = []

    for cid in mbl.get("prompt_echo_ids", []) or []:
        results.append(
            f"[!]  MBL — extraction returned {cid}, which is an example id from the "
            f"instructions, not from the PDF; it was discarded. Check the MBL's "
            f"container list against the PDF."
        )

    for cid, wrong, right in mbl.get("bags_repaired", []) or []:
        results.append(f"[OK] MBL FIX — {cid}: bags read as {wrong}, corrected to {right} from the MBL's own total")

    if pkl.get("ref_swapped"):
        wrong, right = pkl["ref_swapped"]
        results.append(
            f"[OK] REF FIX — Packing List partner order {wrong} was read as SO/STO; "
            f"corrected to {right}"
        )

    # Recomputed on the FINAL lines (after ID repair / cross-check), not the
    # list stored at extraction time, which those later passes may have fixed.
    expected = {c["id"]: int(_num(c.get("bags"), 0)) for c in mbl.get("containers", [])
                if c.get("id") and _num(c.get("bags"), 0)}
    final_lines = pkl.get("lines", [])
    if not any(_num(ln.get("bags"), 0) for ln in final_lines):
        expected = {}   # layout without a per-row bags column — nothing to compare
    for cid, got, exp in _bad_containers(final_lines, expected):
        results.append(
            f"[X]  BAGS PER CONTAINER — {cid}: packing list rows give {got} bags, "
            f"MBL says {exp}. A lot is missing or sits on the wrong container — "
            f"check {cid} and its neighbours against the PDF."
        )

    # Weight-per-bag sanity: within one shipment every bag weighs the same
    # (e.g. 25 kg), so a row whose net weight / bags differs from the rest
    # has had its weight (or bags) shifted from another row.
    per_bag = []
    for ln in pkl.get("lines", []):
        bags = _num(ln.get("bags"), 0)
        kg = _to_kg(ln.get("net_weight", 0), ln.get("weight_unit", "MT"))
        if bags and kg:
            per_bag.append((ln, kg / bags))
    if len(per_bag) >= 3:
        ratios = sorted(r for _, r in per_bag)
        median = ratios[len(ratios) // 2]
        for ln, r in per_bag:
            if abs(r - median) > 0.02 * median:
                results.append(
                    f"[X]  WEIGHT — {ln['container_id']} lot {ln.get('lot', '')}: "
                    f"{ln.get('net_weight')} {ln.get('weight_unit', 'MT')} for "
                    f"{ln.get('bags')} bags ({r:.1f} kg/bag vs {median:.1f} on other rows) "
                    f"— weight or bags likely taken from another row."
                )

    bag_diff = pkl.get("bag_reconciliation_diff", 0)
    if bag_diff:
        results.append(
            f"[X]  EXTRACTION WARNING — packing list row bag counts never matched "
            f"the document's own printed total (off by {bag_diff} bags) even after "
            f"retrying extraction. A row is likely missing or its data landed on "
            f"the wrong container — verify every container/lot against the "
            f"original PDF before using this output."
        )

    mbl_ref = _build_ref(mbl.get("ref_nos", []))
    inv_ref = _build_ref([inv.get("sales_ref", "")])
    pkl_ref = _build_ref([pkl.get("sabic_po", "")]) or _build_ref([pkl.get("sto", "")])

    if mbl_ref and inv_ref:
        if mbl_ref == inv_ref:
            results.append(f"[OK] REF — MBL({mbl_ref}) = Invoice({inv_ref})")
        else:
            results.append(f"[X]  REF MISMATCH — MBL({mbl_ref}) vs Invoice({inv_ref})")

    if mbl_ref and pkl_ref:
        if mbl_ref == pkl_ref:
            results.append(f"[OK] REF — MBL({mbl_ref}) = Packing List({pkl_ref})")
        else:
            results.append(f"[X]  REF MISMATCH — MBL({mbl_ref}) vs Packing List({pkl_ref})")

    if not mbl_ref and inv_ref and pkl_ref:
        # Some carriers (e.g. Hapag) never print a Sales Order/STO number
        # on the MBL at all — compare Invoice vs Packing List directly so
        # this cross-check doesn't just go silent when that happens.
        if inv_ref == pkl_ref:
            results.append(f"[OK] REF — Invoice({inv_ref}) = Packing List({pkl_ref}) (no ref on MBL — expected for this carrier)")
        else:
            results.append(f"[!]  REF — Invoice({inv_ref}) vs Packing List({pkl_ref}) (no ref on MBL)")

    mbl_del = _s(mbl.get("delivery_no", "")).split("/")[0]
    inv_del = _s(inv.get("delivery_no", "")).split("/")[0]
    pkl_sabic_del = _s(pkl.get("sabic_delivery", "")).split("/")[0]

    if mbl_del and inv_del:
        if mbl_del == inv_del:
            results.append(f"[OK] DELIVERY — MBL({mbl_del}) = Invoice({inv_del})")
        else:
            results.append(f"[X]  DELIVERY MISMATCH — MBL({mbl_del}) vs Invoice({inv_del})")

    if mbl_del and pkl_sabic_del:
        if mbl_del == pkl_sabic_del:
            results.append(f"[OK] DELIVERY — MBL({mbl_del}) = Packing List Sabic({pkl_sabic_del})")
        else:
            results.append(f"[!]  DELIVERY — MBL({mbl_del}) vs Packing List Sabic({pkl_sabic_del})")
    
        # Fallback: check delivery_no from PKG list when sabic_delivery is empty
    pkl_del = _s(pkl.get("delivery_no", "")).split("/")[0]
    if mbl_del and pkl_del and not pkl_sabic_del:
        if mbl_del == pkl_del:
            results.append(f"[OK] DELIVERY — MBL({mbl_del}) = Packing List({pkl_del})")
        else:
            results.append(f"[!]  DELIVERY — MBL({mbl_del}) vs Packing List({pkl_del})")

    inv_product = _s(inv.get("product", "")).upper()
    pkl_products = set()
    for line in pkl.get("lines", []):
        pkl_products.add(_s(line.get("product", "")).upper())
    for p in pkl_products:
        if inv_product and (inv_product in p or p in inv_product):
            results.append(f"[OK] PRODUCT — Invoice({inv_product}) ~ Packing List({p})")
        elif inv_product:
            results.append(f"[!]  PRODUCT — Invoice({inv_product}) vs Packing List({p})")

    mbl_cids = {c["id"] for c in mbl.get("containers", [])}
    pkl_cids = {ln["container_id"] for ln in pkl.get("lines", [])}
    common = mbl_cids & pkl_cids
    only_mbl = mbl_cids - pkl_cids
    only_pkl = pkl_cids - mbl_cids

    if common:
        results.append(f"[OK] CONTAINERS — {len(common)} matched across MBL & Packing List")
    for c in sorted(only_mbl):
        results.append(f"[!]  CONTAINER — {c} only in MBL (not in Packing List)")
    for c in sorted(only_pkl):
        results.append(f"[!]  CONTAINER — {c} only in Packing List (not in MBL)")

    # Bags cross-check: on layouts with no per-row bags column (e.g. the
    # SABIC-direct/US export layout, common with Hapag), bags come from the
    # MBL's per-container counts instead (see build_rows()) — this confirms
    # those add up to the packing list's own document-wide total, the same
    # arithmetic check printed on the document itself (e.g. 8 containers ×
    # 990 bags = 7920 = "No of Packages").
    mbl_bags_sum = sum(_num(c.get("bags"), 0) for c in mbl.get("containers", []))
    pkl_total_bags = _num(pkl.get("total_bags"), 0)
    if mbl_bags_sum and pkl_total_bags:
        if mbl_bags_sum == pkl_total_bags:
            results.append(f"[OK] BAGS — MBL containers sum({mbl_bags_sum}) = Packing List total({pkl_total_bags})")
        else:
            results.append(f"[!]  BAGS — MBL containers sum({mbl_bags_sum}) vs Packing List total({pkl_total_bags})")

    return results


# ═══════════════════════════════════════════════════════════════════════════
# ROW BUILDER
# ═══════════════════════════════════════════════════════════════════════════

def build_rows(mbl: dict, pkl: dict, inv: dict, eta_date: str = "") -> list[dict]:
    ref_no = _build_ref(mbl.get("ref_nos", []))
    if not ref_no:
        # Some carriers' MBLs (e.g. Hapag) never print a Sales Order/STO
        # number at all — fall back to the packing list's own Sales
        # Order/STO field, same precedence validate()'s pkl_ref already
        # uses (sabic_po first, then sto). The invoice's sales_ref should
        # independently match this too — that comparison already happens
        # in validate() via inv_ref, unaffected by this fallback.
        ref_no = _s(pkl.get("sabic_po", "")).strip() or _s(pkl.get("sto", "")).strip()

    # MBL's delivery_no is a single, unambiguous field (one label, one
    # value) — far more reliable than the packing list's header, which has
    # to be correctly classified into one of several overlapping layouts
    # first. validate() already treats the MBL's delivery as authoritative
    # when cross-checking against the packing list, so prefer it here too;
    # only fall back to the packing list's own fields when the MBL doesn't
    # have one at all (e.g. some carriers never print a delivery number).
    delivery_no = (
        _s(mbl.get("delivery_no")).split("/")[0].strip()
        or pkl.get("sabic_delivery")
        or pkl.get("delivery_no")
        or pkl.get("sto")
        or ""
    )
    delivery_no = str(delivery_no).strip()
    if delivery_no == "None":
        delivery_no = ""
    if not delivery_no:
        delivery_no = str(pkl.get("sto", "")).strip()

    country_code = get_country_code(mbl.get("port_of_loading", ""))

    # Product is shipment-level, sourced from the invoice verbatim (no
    # normalization — client wants it placed exactly as printed, incl. ™),
    # and applied to every row, same as ref_no/eta_date.
    product = _s(inv.get("product", "")).strip()

    mbl_map = {}
    for c in mbl.get("containers", []):
        mbl_map[c["id"]] = {
            "type": c.get("type", ""),
            "seal": c.get("seal", ""),
            "bags": _num(c.get("bags"), 0),
        }

    lines = pkl.get("lines", [])

    # One MBL container can appear as MULTIPLE packing-list rows (the same
    # physical container split across two different lots/batches — a real,
    # common shape, not an error). The MBL's bag count is for the WHOLE
    # container, so when falling back to it, a shared container's bags must
    # be split across its rows proportional to each row's weight share —
    # not copied in full onto every row, which would double (or n-)count
    # it. Pre-sum each container's total packing-list weight up front so
    # _effective_bags() can compute that share.
    container_weight_totals: dict = {}
    for ln in lines:
        wt_kg = _to_kg(ln.get("net_weight", 0), ln.get("weight_unit", "MT"))
        cid = ln["container_id"]
        container_weight_totals[cid] = container_weight_totals.get(cid, 0) + wt_kg

    def _effective_bags(ln: dict) -> int | float:
        # Some carriers (e.g. Hapag) print per-container bag counts on the
        # MBL, but the packing list itself has no bags column at all (the
        # SABIC-direct/US export layout — PKG_LIST_PROMPT's Layout C /
        # "ALTERNATIVE TABLE LAYOUT 2" — sets bags=0 for every row there).
        # Fall back to the matching MBL container's bag count whenever the
        # packing list didn't give one. Computed once and reused for both
        # the pallet-ratio math below and each row's final pkg_qty output,
        # so both use the exact same number.
        bags = _num(ln.get("bags"), 0)
        if bags:
            return bags
        mbl_entry = mbl_map.get(ln["container_id"])
        if not mbl_entry or not mbl_entry["bags"]:
            return 0
        total_wt = container_weight_totals.get(ln["container_id"], 0)
        if not total_wt:
            return 0
        row_wt = _to_kg(ln.get("net_weight", 0), ln.get("weight_unit", "MT"))
        return round(mbl_entry["bags"] * (row_wt / total_wt))

    # ── Pallet count: three possible source formats ───────────────────────
    # (1) Given per row already (Unit column had "<N> PAL") — trust it as-is.
    # (2) Only a document-wide total is printed (e.g. "112 PALLETIZED 3920
    #     BAGS") and rows have a bag count — back-compute each row's share
    #     from its bags using the shipment's bags-per-pallet ratio.
    # (3) Same document-wide total, but rows have NO bag count at all —
    #     fall back to distributing by each row's share of the total NET
    #     WEIGHT instead. Bags is tried first since it's the more direct/
    #     reliable signal when present.
    # Only fall into (2)/(3) when NOT a single row already has a per-row
    # count — a partially-filled document keeps whatever's there rather
    # than guessing.
    all_rows_have_pallets = bool(lines) and all(_num(ln.get("pallet_qty"), 0) > 0 for ln in lines)
    total_bags_sum = sum(_effective_bags(ln) for ln in lines)
    total_weight_sum = sum(_to_kg(ln.get("net_weight", 0), ln.get("weight_unit", "MT")) for ln in lines)
    total_pallets = _num(pkl.get("total_pallets"), 0)

    bags_per_pallet = None
    weight_per_pallet = None
    if not all_rows_have_pallets and total_pallets:
        if total_bags_sum:
            bags_per_pallet = total_bags_sum / total_pallets
        elif total_weight_sum:
            weight_per_pallet = total_weight_sum / total_pallets

    rows = []
    for ln in lines:
        cid = ln["container_id"]
        seal = ln.get("seal", "")
        ctype = ""

        if cid in mbl_map:
            ctype = mbl_map[cid].get("type", "")
            if not seal:
                seal = mbl_map[cid].get("seal", "")
        ctype = normalize_container_type(ctype)

        # Convert to KG
        weight_unit = ln.get("weight_unit", "MT")
        net_wt_kg = _to_kg(ln.get("net_weight", 0), weight_unit)
        gross_wt_kg = _to_kg(ln.get("gross_weight", 0), weight_unit)
        bags = _effective_bags(ln)

        # Bags vs Big Bags
        pkg_type = _determine_pkg_type(net_wt_kg, bags)

        # Pallet qty — per row if given, else back-computed from the total
        # (by bags if available, else by weight — see the comment above).
        raw_pallet_qty = _num(ln.get("pallet_qty"), 0)
        if all_rows_have_pallets:
            pallet_qty = raw_pallet_qty
        elif bags_per_pallet:
            pallet_qty = round(bags / bags_per_pallet)
        elif weight_per_pallet:
            pallet_qty = round(net_wt_kg / weight_per_pallet)
        else:
            pallet_qty = raw_pallet_qty

        rows.append({
            "ref_no":          ref_no,
            "delivery_no":     delivery_no,
            "container_no":    cid,
            "product":         product,
            "lot_no":          ln.get("lot", ""),
            "country_code":    country_code,
            "pkg_type":        pkg_type,
            "pkg_qty":         bags,
            "net_weight":      net_wt_kg,
            "gross_weight":    gross_wt_kg,
            "seal_no":         seal,
            "container_ref":   f"{cid} {ref_no}",
            "container_type":  ctype,
            "pallet_qty":      pallet_qty,
            "eta_date":        eta_date,
        })

    return rows
