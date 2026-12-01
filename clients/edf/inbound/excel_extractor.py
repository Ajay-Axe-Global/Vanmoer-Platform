"""
EDF Inbound (ED&F Man) — Excel Packing List extraction.

The only source document is the "INBOUND CONTAINER TRANSPORT & WAREHOUSE
ORDER" Excel sheet — already machine-readable, so (like Sunrise/Emvia's Excel
paths) it is read directly with pandas, no LLM involved.

Only the columns this task consumes are looked up, by an alias map over the
sheet's header text (the real header row sits several rows down, under the
company/address block, and its cells contain line breaks, e.g. "Number\\nof
bags" — headers are normalized before matching). Columns are addressed by
POSITION, not name, because this sheet repeats/blanks header cells.

  B/L                 -> bl_no
  CNT number          -> container
  CNT type            -> container_type
  Article number      -> product (primary)
  Product             -> product (fallback when no Article number column/value)
  Number of bags      -> bags
  Lot Nr. 2           -> lot   (ONLY this lot column — "Lot Nr. 1" is ignored)
  Quantity (MT) per FCL / Sugar product (25kg-50kg-BB)   [optional, only
      used for a bags x bag-size = quantity sanity check]

"Lot Nr. 2" can hold several lots for one container, each with its own bag
count, e.g. "L094-2026 - 22 bags, L425-2026 - 77 bags, L231-2026 - 289
bags". Each lot becomes its own row (same container, own lot + own bags).
A value that isn't in that "lot - N bags" shape (a single plain lot, or a
date like 30/12/2025) is kept verbatim as ONE row carrying the container's
full bag count.
"""

import re

import pandas as pd

from helpers.doc_common import fix_container_id, num, s


def _normalize_header(header) -> str:
    text = str(header or "").strip().lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# canonical field -> accepted normalized header spellings. Add a new variant
# here (not in the row code) when the sheet's wording changes.
HEADER_ALIASES: dict[str, list[str]] = {
    "bl_no":          ["b l", "bl", "b l no", "bl no", "b l number", "bl number"],
    "container":      ["cnt number", "cnt no", "container no", "container number", "container"],
    "container_type": ["cnt type", "container type"],
    "article":        ["article number", "article no", "article nr", "article"],
    "product":        ["product"],
    "bags":           ["number of bags", "no of bags", "nr of bags", "bags", "bags qty",
                       # form v2 renamed "Nr. of Bags" to this:
                       "quantity lot nr 2", "quantity lot no 2", "quantity lot 2"],
    "lot":            ["lot nr 2", "lot no 2", "lot number 2", "lot 2"],
    # "form" layout only — this column holds the CONTAINER number there.
    "lot1":           ["lot nr 1", "lot no 1", "lot number 1", "lot 1"],
    # form v2 — pallets of full bags for that row (used for the pallet check)
    "full_pallets":   ["full pallets"],
    "quantity_mt":    ["quantity mt per fcl", "quantity mt", "quantity"],
    "bag_size":       ["sugar product 25kg 50 kg bb", "sugar product"],
    # Optional OP columns — never required; the UI supplies a fallback.
    "purchase_contract": ["purchase contract"],
    "origin":         ["origin"],
    "supplier":       ["supplier"],
}

# Product is taken from "Article number" first; the "Product" column is only
# the fallback (see extract_packing_list_excel), so neither is individually
# required — at least ONE of the two must exist (checked below).
REQUIRED_FIELDS = ("bl_no", "container", "container_type", "bags", "lot")

HEADER_SCAN_ROWS = 40


# Two sheet layouts:
#   "old" — single sheet "Blad1", header ~row 14, lots as "lot - N bags" text,
#           B/L / Origin / Supplier / Purchase contract on every row.
#   "new" — sheet "Input_Data" (header row 1; B/L only on the first row; "Lot
#           Nr. 2" is just a lot number, real bags per lot come from the lot
#           image) + sheet "Notice of Arrival" holding Origin / Supplier.
NEW_DATA_SHEET = "Input_Data"
NEW_NOTICE_SHEET = "Notice of Arrival"
SHIPMENT_FIELDS = ("bl_no", "product", "purchase_contract", "origin", "supplier")


def _find_header_row(raw: pd.DataFrame) -> tuple[int, dict[str, int]]:
    """Returns (header_row_index, {field: column_position}). Raises
    ValueError naming the missing fields if no scanned row matches every
    REQUIRED_FIELDS alias."""
    best_idx, best = -1, {}
    for i in range(min(HEADER_SCAN_ROWS, len(raw))):
        match: dict[str, int] = {}
        for pos, cell in enumerate(raw.iloc[i].tolist()):
            norm = _normalize_header(cell)
            if not norm:
                continue
            for field, aliases in HEADER_ALIASES.items():
                if field not in match and norm in aliases:
                    match[field] = pos
        if len(match) > len(best):
            best_idx, best = i, match
        if all(f in match for f in REQUIRED_FIELDS) and ("article" in match or "product" in match):
            return i, match

    missing = [f for f in REQUIRED_FIELDS if f not in best]
    if "article" not in best and "product" not in best:
        missing.append("article/product")
    raise ValueError(
        f"Packing List Excel — couldn't find a header row with column(s): {', '.join(missing)}. "
        f"Best-matching row (row {best_idx + 1}): {list(raw.iloc[best_idx]) if best_idx >= 0 else 'none'}. "
        f"Add the new header spelling to HEADER_ALIASES in edf/inbound/excel_extractor.py."
    )


# ═══════════════════════════════════════════════════════════════════════════
# LOT PARSING
# ═══════════════════════════════════════════════════════════════════════════

# "<lot> - <n> bags" — lot ids contain hyphens themselves ("L425-2026"), so
# the separator before the count is the LAST "-" that is followed by a number
# and the word "bag(s)". Lots are separated by commas/semicolons/newlines.
_LOT_BAGS_RE = re.compile(
    r"(?P<lot>[A-Za-z0-9][^,;\s]*?)\s*[-–:]\s*(?P<bags>\d+(?:,\d{3})*)\s*bags?\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[ T]00:00:00(?:\.0+)?)?$")


def _clean_lot_text(raw) -> str:
    text = s(raw).strip()
    m = _ISO_DATE_RE.match(text)
    if m:  # Excel date cell read back as text -> dd/mm/yyyy (as shown in the sheet)
        return f"{m.group(3)}/{m.group(2)}/{m.group(1)}"
    return text


def parse_lots(raw, total_bags: int) -> tuple[list[tuple[str, int]], str]:
    """Returns ([(lot, bags), ...], warning). A value with no "lot - N bags"
    pattern becomes ONE (verbatim text, total_bags) entry."""
    text = _clean_lot_text(raw)
    if not text:
        return [("", total_bags)], "Lot Nr. 2 is blank"

    matches = list(_LOT_BAGS_RE.finditer(text))
    if not matches:
        return [(text, total_bags)], ""

    lots = [(m.group("lot").strip(), int(m.group("bags").replace(",", ""))) for m in matches]
    leftover = _LOT_BAGS_RE.sub("", text)
    leftover = re.sub(r"[\s,;/]+", "", leftover)
    warning = f"unparsed text left in Lot Nr. 2 ({text!r})" if leftover else ""
    return lots, warning


# ═══════════════════════════════════════════════════════════════════════════
# EXTRACTION
# ═══════════════════════════════════════════════════════════════════════════

def _parse_number(raw) -> float:
    text = s(raw).strip().replace(",", "")
    return num(text, 0) if text else 0


def _bag_size_kg(raw) -> float:
    m = re.search(r"(\d+(?:\.\d+)?)\s*kg", s(raw), re.IGNORECASE)
    return float(m.group(1)) if m else 0


def _shipment_values(raw: pd.DataFrame) -> dict[str, str]:
    """First non-blank value under each SHIPMENT_FIELDS header of a
    single-shipment sheet (used for the new format's "Notice of Arrival")."""
    for i in range(min(HEADER_SCAN_ROWS, len(raw))):
        match: dict[str, int] = {}
        for pos, cell in enumerate(raw.iloc[i].tolist()):
            norm = _normalize_header(cell)
            for field in SHIPMENT_FIELDS:
                if field not in match and norm in HEADER_ALIASES[field]:
                    match[field] = pos
        if match:
            out = {}
            for field, pos in match.items():
                for j in range(i + 1, len(raw)):
                    val = s(raw.iloc[j, pos]).strip()
                    if val:
                        out[field] = val
                        break
            return out
    return {}


def extract_embedded_image(path: str, out_path: str) -> bool:
    """Saves the first image embedded in the workbook (the new format ships its
    lot table pasted into the sheet) to out_path. False if there is none."""
    import openpyxl
    try:
        wb = openpyxl.load_workbook(path)
    except Exception:
        return False
    for ws in wb.worksheets:
        for img in getattr(ws, "_images", []):
            with open(out_path, "wb") as f:
                f.write(img._data())
            return True
    return False


# ═══════════════════════════════════════════════════════════════════════════
# "FORM" LAYOUT — Inbound form workbook (sheets "Input" / "Overview" /
# "Final Advise"), e.g. "MEDUE5359744 - 104 BB ... new form.xlsx"
# ═══════════════════════════════════════════════════════════════════════════
# Header row 1 on the data sheet: B/L | Vessel | Shipping company | ETA |
# CNT type | Article number | Product | Purchase contract | Crop year |
# Origin | Supplier | Warehouse | (blank) | Lot Nr. 1 | Lot Nr. 2 |
# Nr. of Bags | Put on CP1/EPAL
#   - ONE ROW PER (container, lot); "Lot Nr. 1" holds the CONTAINER number,
#     "Lot Nr. 2" the lot, "Nr. of Bags" that lot's bags. No lot image.
#   - Shipment fields (B/L, type, article, product, contract, origin,
#     supplier) are printed on the first row only -> carried down.
#   - "Final Advise" sheet states "Final Pallet count for the BL: <n>" —
#     used as a check against the summed bags.
FORM_REQUIRED = ("bl_no", "lot1", "lot", "bags")
_CONTAINER_RE = re.compile(r"^[A-Z]{4}\d{7}$")
_FINAL_COUNT_RE = re.compile(r"final\s+pallet\s+count[^0-9]*(\d[\d,.]*)", re.IGNORECASE)
# form v2: "Multi container; one batch Pallets count: 1" — mixed pallets on
# top of the per-row full pallets.
_MIXED_COUNT_RE = re.compile(r"multi\s+container.*?pallets?\s+count[^0-9]*(\d[\d,.]*)", re.IGNORECASE)


def _form_header(raw: pd.DataFrame) -> tuple[int, dict[str, int]] | None:
    """Header row of the "form" layout: has Lot Nr. 1 + Lot Nr. 2 + bags and
    NO container column (that's what tells it apart from the old layout)."""
    for i in range(min(HEADER_SCAN_ROWS, len(raw))):
        match: dict[str, int] = {}
        for pos, cell in enumerate(raw.iloc[i].tolist()):
            norm = _normalize_header(cell)
            if not norm:
                continue
            for field, aliases in HEADER_ALIASES.items():
                if field not in match and norm in aliases:
                    match[field] = pos
        if all(f in match for f in FORM_REQUIRED) and "container" not in match:
            return i, match
    return None


def _advise_count(book: pd.ExcelFile, pattern: re.Pattern) -> int:
    for name in book.sheet_names:
        sheet = pd.read_excel(book, sheet_name=name, header=None, dtype=str)
        for val in sheet.to_numpy().ravel():
            m = pattern.search(s(val))
            if m:
                return int(_parse_number(m.group(1)))
    return 0


def _extract_form(book: pd.ExcelFile, sheet_name: str, raw: pd.DataFrame,
                  header_idx: int, cols: dict[str, int]) -> dict:
    def cell(row, field):
        pos = cols.get(field)
        return s(row.iloc[pos]).strip() if pos is not None else ""

    carried = {k: "" for k in ("bl_no", "container_type", "article", "product",
                               "purchase_contract", "origin", "supplier")}
    by_container: dict[str, dict] = {}
    warnings = []
    full_pallets = 0
    for i in range(header_idx + 1, len(raw)):
        row = raw.iloc[i]
        for k in carried:
            carried[k] = cell(row, k) or carried[k]

        container_raw = re.sub(r"\s+", "", cell(row, "lot1")).upper()
        lot = _clean_lot_text(cell(row, "lot"))
        bags = int(_parse_number(cell(row, "bags")))
        if not container_raw and not lot and not bags:
            continue  # blank / pre-formatted spacer row (only "CP1" filled)
        if not container_raw:
            warnings.append(f"[!]  LOT — sheet row {i + 1}: lot {lot or '?'} ({bags} bags) has no container "
                            f"in Lot Nr. 1 — row skipped")
            continue

        cid, _ = fix_container_id(container_raw)
        if not _CONTAINER_RE.match(cid):
            warnings.append(f"[!]  CONTAINER — sheet row {i + 1}: Lot Nr. 1 value {container_raw!r} doesn't look "
                            f"like a container number — check the sheet")

        c = by_container.get(cid)
        if c is None:
            c = by_container[cid] = {
                "bl_no":          carried["bl_no"],
                "container_id":   cid,
                "container_type": carried["container_type"],
                "product":        carried["article"] or carried["product"],
                "purchase_contract": carried["purchase_contract"],
                "origin":         carried["origin"],
                "supplier":       carried["supplier"],
                "bags":           0,
                "lots":           [],
                "quantity_mt":    0,
                "bag_size_kg":    0,
            }
        if not lot:
            warnings.append(f"[!]  LOT — {cid}: sheet row {i + 1} has {bags} bags but a blank Lot Nr. 2")
        # v2 splits one lot over several rows (full pallets + leftover bags)
        # — same container + same lot is ONE output row with the bags summed.
        for k, (existing_lot, existing_bags) in enumerate(c["lots"]):
            if existing_lot == lot:
                c["lots"][k] = (lot, existing_bags + bags)
                break
        else:
            c["lots"].append((lot, bags))
        c["bags"] += bags
        full_pallets += int(_parse_number(cell(row, "full_pallets")))

    final_count = _advise_count(book, _FINAL_COUNT_RE)
    return {
        "format": "form",
        "sheet": sheet_name,
        "containers": list(by_container.values()),
        "warnings": warnings,
        "final_pallet_count": final_count,
        # v2 only (0 when the sheet has no "Full pallets" column)
        "has_full_pallets": "full_pallets" in cols,
        "full_pallets": full_pallets,
        "mixed_pallets": _advise_count(book, _MIXED_COUNT_RE),
    }


def extract_packing_list_excel(path: str) -> dict:
    """Returns {"format": "old"|"new", "containers": [one entry per sheet row],
    "warnings": [...]}. Each container entry: bl_no, container_id,
    container_type, product, purchase_contract, origin, supplier, bags (total),
    lots [(lot, bags), ...], quantity_mt, bag_size_kg."""
    book = pd.ExcelFile(path)
    if NEW_DATA_SHEET not in book.sheet_names:
        for name in book.sheet_names:
            sheet = pd.read_excel(book, sheet_name=name, header=None, dtype=str)
            sheet = sheet.where(sheet.notna(), "")
            found = _form_header(sheet)
            if found:
                return _extract_form(book, name, sheet, *found)
    fmt = "new" if NEW_DATA_SHEET in book.sheet_names else "old"
    raw = pd.read_excel(book, sheet_name=NEW_DATA_SHEET if fmt == "new" else 0, header=None, dtype=str)
    raw = raw.where(raw.notna(), "")
    header_idx, cols = _find_header_row(raw)

    shipment: dict[str, str] = {}
    if fmt == "new" and NEW_NOTICE_SHEET in book.sheet_names:
        notice = pd.read_excel(book, sheet_name=NEW_NOTICE_SHEET, header=None, dtype=str)
        shipment = _shipment_values(notice.where(notice.notna(), ""))

    def cell(row, field):
        pos = cols.get(field)
        return s(row.iloc[pos]).strip() if pos is not None else ""

    containers, warnings = [], []
    last_bl = last_type = ""
    for i in range(header_idx + 1, len(raw)):
        row = raw.iloc[i]
        container_raw = cell(row, "container")
        if not container_raw:
            continue  # blank / spacer / footer row

        cid, _ = fix_container_id(container_raw)
        total_bags = int(_parse_number(cell(row, "bags")))
        lots, lot_warning = parse_lots(cell(row, "lot"), total_bags)
        if lot_warning:
            warnings.append(f"[!]  LOT — {cid}: {lot_warning}")

        # New format prints the B/L on the first row only -> carry it down.
        last_bl = cell(row, "bl_no") or last_bl
        # Same for CNT type in the new format (printed on the first row only).
        row_type = cell(row, "container_type")
        if fmt == "new":
            row_type = row_type or last_type
            last_type = row_type

        containers.append({
            "bl_no":          last_bl or shipment.get("bl_no", ""),
            "container_id":   cid,
            "container_type": row_type,
            # Article number is the primary value; Product column only when
            # there is no Article number column (or this row's cell is blank).
            "product":        cell(row, "article") or cell(row, "product") or shipment.get("product", ""),
            "purchase_contract": cell(row, "purchase_contract") or shipment.get("purchase_contract", ""),
            "origin":         cell(row, "origin") or shipment.get("origin", ""),
            "supplier":       cell(row, "supplier") or shipment.get("supplier", ""),
            "bags":           total_bags,
            "lots":           lots,
            "quantity_mt":    _parse_number(cell(row, "quantity_mt")),
            "bag_size_kg":    _bag_size_kg(cell(row, "bag_size")),
        })

    return {"format": fmt, "containers": containers, "warnings": warnings}
