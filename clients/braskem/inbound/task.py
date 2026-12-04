"""
Braskem Inbound — task module.

Source document: ONE combined PDF containing Commercial Invoice, Packing List,
Bill of Lading, and optionally Certificate of Origin / Arrival Notice.
Produces a 26-column Excel workbook with one row per (Container, LOT/Batch).
"""

import traceback

from flask import (
    Blueprint,
    g,
    jsonify,
    render_template,
    request,
    send_file,
)
from werkzeug.utils import secure_filename

from database.db import SessionLocal
from helpers.base_task import BaseTask, safe_validate
from helpers.decorators import task_access_required
from helpers.excel_writer import write_excel
from helpers.jobs import build_reference, job_output_path, log_job, new_job_dir

from .extractor import build_rows, extract_document, parse_number, validate

CLIENT_SLUG = "braskem"
TASK_SLUG = "inbound"

COLUMN_CONFIG = [
    {"header": "Container",               "field_key": "container",             "width": 16},
    {"header": "Container Type",          "field_key": "container_type",        "width": 14},
    {"header": "Product Code",            "field_key": "product_code",          "width": 18},
    {"header": "LOT",                     "field_key": "lot",                   "width": 16},
    {"header": "Qty Bags",                "field_key": "qty_bags",              "width": 11, "num_format": "#,##0"},
    {"header": "Unit",                    "field_key": "unit",                  "width": 12},
    {"header": "Gross kg",                "field_key": "gross_kg",              "width": 14, "num_format": "#,##0.00"},
    {"header": "Article No.",             "field_key": "article_no",            "width": 14},
    {"header": "Item No.",                "field_key": "item_no",               "width": 14},
    {"header": "AN/Custom Packages",      "field_key": "an_custom_packages",    "width": 18, "num_format": "#,##0"},
    {"header": "Origin Country Code",     "field_key": "origin_country_code",   "width": 18},
    {"header": "Drop-Off Warehouse",      "field_key": "drop_off_warehouse",    "width": 24},
    {"header": "PO Number",               "field_key": "po_number",             "width": 16},
    {"header": "Invoice Number",          "field_key": "invoice_number",        "width": 16},
    {"header": "Invoice From",            "field_key": "invoice_from",          "width": 13, "num_format": "#,##0"},
    {"header": "Invoice Total",           "field_key": "invoice_total",         "width": 13, "num_format": "#,##0"},
    {"header": "Invoice Date",            "field_key": "invoice_date",          "width": 14},
    # Price columns are text like "1946,2348" (comma decimal, no thousands
    # separator) — see extractor.format_price.
    {"header": "UnitPrice",               "field_key": "unit_price",            "width": 14},
    {"header": "UnitPrice UOM",           "field_key": "unit_price_uom",        "width": 14},
    {"header": "Invoice Currency",        "field_key": "invoice_currency",      "width": 16},
    {"header": "Invoice Amount FOB",      "field_key": "invoice_amount_fob",    "width": 18},
    {"header": "Freight Costs",           "field_key": "freight_costs",         "width": 15},
    {"header": "Insurance Costs",         "field_key": "insurance_costs",       "width": 15},
    {"header": "Total FOB + CIF Antwerp", "field_key": "total_fob_cif_antwerp", "width": 22},
    {"header": "Incoterms",               "field_key": "incoterms",             "width": 15},
    {"header": "Other Remarks",           "field_key": "other_remarks",         "width": 18},
]

OUTPUT_FILENAME = "Braskem_Inbound_Outcome.xlsx"


class BraskemInboundTask(BaseTask):
    client_slug = CLIENT_SLUG
    task_slug = TASK_SLUG
    label = "Braskem Inbound"

    required_documents = [
        {
            "key": "document",
            "label": "Combined Shipment PDF (Invoice, Packing List, B/L)",
            "accept": ".pdf",
            "multiple": False,
        },
    ]

    column_config = COLUMN_CONFIG
    writes_own_output = False

    def process(self, files: dict, output_path: str | None = None) -> dict:
        data = extract_document(files["document"])
        rows = build_rows(data)
        validation = safe_validate(validate, data, rows)

        inv = data.get("invoice") or {}
        summary = {
            "invoice_number":   rows[0]["invoice_number"] if rows else (inv.get("invoice_number") or ""),
            "po_number":        rows[0]["po_number"] if rows else (inv.get("po_number") or ""),
            "invoice_currency": rows[0]["invoice_currency"] if rows else "",
            # numeric for the stat tile (the row value is now text "250000,00")
            "invoice_total":    round(parse_number(inv.get("invoice_total"), 0.0), 2),
            "total_rows":       len(rows),
            "total_containers": len({r["container"] for r in rows if r["container"]}),
            "total_bags":       sum(r["qty_bags"] for r in rows),
            "total_gross":      round(sum(r["gross_kg"] for r in rows), 3),
            "validation":       validation,
        }
        return {"rows": rows, "summary": summary}


_task = BraskemInboundTask()

bp = Blueprint(
    "braskem_inbound",
    __name__,
    template_folder="templates",
    url_prefix="/app/braskem/inbound",
)


@bp.route("/")
def index():
    return render_template("braskem_inbound/index.html")


@bp.route("/process", methods=["POST"])
@task_access_required(CLIENT_SLUG, TASK_SLUG)
def process():
    doc_file = request.files.get("document")
    if not doc_file or not doc_file.filename:
        return jsonify({"error": "Missing document: Combined Shipment PDF"}), 400
    if not doc_file.filename.lower().endswith(".pdf"):
        return jsonify({"error": "Uploaded document must be a PDF file."}), 400

    job_id, job_dir = new_job_dir()
    session = SessionLocal()
    try:
        doc_path = str(job_dir / secure_filename(doc_file.filename))
        doc_file.save(doc_path)

        output_path = str(job_output_path(job_id))
        result = _task.process({"document": doc_path}, output_path)
        rows = result["rows"]
        summary = result["summary"]

        write_excel(rows, COLUMN_CONFIG, output_path)

        ref_source = summary.get("invoice_number") or summary.get("po_number") or doc_file.filename
        reference_val, reference_count = build_reference([ref_source])
        log_job(
            session,
            g.user["user_id"],
            CLIENT_SLUG,
            TASK_SLUG,
            f"{job_id}/output.xlsx",
            "success",
            reference=reference_val,
            source_filename=doc_file.filename,
            row_count=len(rows),
            reference_count=reference_count,
        )

        return jsonify({
            "success": True,
            "job_id": job_id,
            "summary": summary,
            "output_file": OUTPUT_FILENAME,
        })

    except Exception as e:
        log_job(session, g.user["user_id"], CLIENT_SLUG, TASK_SLUG, None, "failed")
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500
    finally:
        session.close()


@bp.route("/download/<job_id>")
@task_access_required(CLIENT_SLUG, TASK_SLUG)
def download(job_id):
    from database.models import JobHistory
    session = SessionLocal()
    try:
        job = session.query(JobHistory).filter_by(
            output_filename=f"{job_id}/output.xlsx"
        ).first()
        if not job or (g.user["role"] != "admin" and job.user_id != g.user["user_id"]):
            return jsonify({"error": "Not found"}), 404
    finally:
        session.close()

    path = job_output_path(job_id)
    if not path.exists():
        return jsonify({"error": "Output file not found."}), 404
    return send_file(path, as_attachment=True, download_name=OUTPUT_FILENAME)
