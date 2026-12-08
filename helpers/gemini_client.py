"""
Generic Gemini call wrapper — the ONLY place in the codebase that talks to the
Gemini API. It knows nothing about any client's documents or prompts; those
live in each client task's own prompts.py. This replaces Carpenter's original
raw `requests` + manual base64 REST calls with the official google-generativeai
SDK, same retry/temperature/JSON-parsing behavior.
"""

import json
import os
import re
import time

import google.generativeai as genai
from flask import g, has_app_context

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
DEFAULT_MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-lite")
MAX_RETRIES = 2


def _record_usage(model: str, usage_metadata, call_label: str | None) -> None:
    """Appends this call's token counts to g.gemini_usage — a plain list
    living on Flask's per-request `g`, so every Gemini call made anywhere
    during one /process request accumulates here with zero changes needed
    at any of the ~40+ existing call_gemini() call sites across every
    client. helpers/jobs.log_job() reads this list once, at the end of the
    request, to write GeminiUsageLog rows (see helpers/billing.py).

    Guarded by has_app_context() so call_gemini() still works if ever
    invoked outside a Flask request (a script, a test) — usage just isn't
    tracked in that case, which is the correct behavior (there's no job to
    attach it to anyway).
    """
    if not has_app_context() or usage_metadata is None:
        return
    if not hasattr(g, "gemini_usage"):
        g.gemini_usage = []
    g.gemini_usage.append({
        "model": model,
        "call_label": call_label,
        "prompt_tokens": getattr(usage_metadata, "prompt_token_count", 0) or 0,
        "completion_tokens": getattr(usage_metadata, "candidates_token_count", 0) or 0,
        "total_tokens": getattr(usage_metadata, "total_token_count", 0) or 0,
    })

_configured = False


def _configure():
    global _configured
    if not _configured:
        if not GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is not set")
        genai.configure(api_key=GEMINI_API_KEY)
        _configured = True


def _strip_code_fence(text: str) -> str:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text


_FENCE_JUNK = re.compile(r"(?:\s|```(?:json)?)*")


def _parse_json_lenient(text: str):
    """json.loads, but tolerant of the model emitting several JSON values
    back to back, typically one fenced ```json block per invoice line item
    instead of the single object asked for. Returns the value as-is when
    there is exactly one, otherwise a list of all of them. Anything other
    than whitespace / code fences between values still raises, so genuinely
    malformed output is not silently accepted."""
    try:
        return json.loads(text)
    except json.JSONDecodeError as first_err:
        decoder = json.JSONDecoder()
        values, pos = [], 0
        while True:
            pos = _FENCE_JUNK.match(text, pos).end()
            if pos >= len(text):
                break
            try:
                value, pos = decoder.raw_decode(text, pos)
            except json.JSONDecodeError:
                raise first_err
            values.append(value)
        if not values:
            raise first_err
        return values[0] if len(values) == 1 else values


def _diagnose_empty_response(response) -> str:
    """response.text comes back "" (rather than raising) whenever the model
    produced no visible output part — e.g. a thinking model (gemini-2.5-*)
    burned its whole max_output_tokens budget on internal reasoning before
    emitting any answer, or the prompt/output tripped a safety filter. Both
    look identical to a bare json.loads("") failure, so pull finish_reason /
    block_reason out of the response to tell them apart instead of leaving
    the next person to guess."""
    block_reason = getattr(getattr(response, "prompt_feedback", None), "block_reason", None)
    if block_reason:
        return f"prompt blocked (block_reason={block_reason})"
    candidates = getattr(response, "candidates", None) or []
    if not candidates:
        return "no candidates returned"
    finish_reason = getattr(candidates[0], "finish_reason", None)
    if finish_reason is not None and str(finish_reason) not in ("1", "STOP"):
        if str(finish_reason) in ("2", "MAX_TOKENS"):
            return (
                "finish_reason=MAX_TOKENS — the model likely spent its "
                "entire max_output_tokens budget on internal reasoning "
                "before emitting output text; try raising max_output_tokens"
            )
        return f"finish_reason={finish_reason}"
    return "empty response text, cause unknown"


def call_gemini(
    prompt: str,
    pdf_path: str | None = None,
    pdf_bytes: bytes | None = None,
    mime_type: str = "application/pdf",
    model: str = DEFAULT_MODEL,
    temperature: float = 0.0,
    max_output_tokens: int = 8192,
    call_label: str | None = None,
):
    """
    Sends `prompt` (+ an optional file, as a path or raw bytes) to Gemini and
    returns the response parsed as JSON (dict or list). Raises RuntimeError if
    all retries are exhausted or the response isn't valid JSON.

    `pdf_path`/`pdf_bytes` accept any file Gemini supports (PDF, PNG, JPEG,
    ...) despite the name — pass `mime_type` to match (e.g. "image/png").
    Defaults to "application/pdf" so existing PDF-only callers are unaffected.

    `call_label` is optional and purely diagnostic (e.g. "carrier_id", "mbl",
    "packing_list") — recorded alongside this call's token usage (see
    _record_usage()) so a later billing breakdown can show cost per
    extraction step, not just per job. Every existing caller that doesn't
    pass it still works exactly as before; usage is still tracked, just
    without a step label.
    """
    _configure()
    gm = genai.GenerativeModel(model)

    parts: list = [prompt]
    if pdf_bytes is not None:
        parts.append({"mime_type": mime_type, "data": pdf_bytes})
    elif pdf_path is not None:
        with open(pdf_path, "rb") as f:
            parts.append({"mime_type": mime_type, "data": f.read()})

    last_err = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            response = gm.generate_content(
                parts,
                generation_config={
                    "temperature": temperature,
                    "max_output_tokens": max_output_tokens,
                },
            )
            _record_usage(model, getattr(response, "usage_metadata", None), call_label)
            text = _strip_code_fence(response.text)
            if not text:
                raise RuntimeError(f"Gemini returned empty text ({_diagnose_empty_response(response)})")
            try:
                return _parse_json_lenient(text)
            except json.JSONDecodeError as e:
                snippet = text[:300].replace("\n", "\\n")
                raise RuntimeError(
                    f"Gemini response wasn't valid JSON; "
                    f"json error: {e}; response started with: {snippet!r}"
                ) from e
        except Exception as e:
            last_err = e
            # Out of quota/credits is never transient — retrying just burns
            # time until the same 429 comes back, so stop immediately.
            if _is_billing_error(e):
                break
            if attempt < MAX_RETRIES:
                time.sleep(2 ** attempt)

    if _is_billing_error(last_err):
        # Stable, machine-readable prefix every client page's JS looks for
        # to swap the raw API error for a "contact IT" panel instead of
        # dumping this text at the user (see auth/client.js renderError()).
        raise RuntimeError(f"[GEMINI_BILLING_ISSUE] Gemini API credits/quota are exhausted: {last_err}")
    raise RuntimeError(f"Gemini call failed after {MAX_RETRIES + 1} attempts: {last_err}")


def _is_billing_error(err: Exception) -> bool:
    """True for Gemini's 429 'out of quota/prepayment credits' response —
    distinct from a transient rate limit or network error, which ARE worth
    retrying."""
    text = str(err).lower()
    if "429" not in text:
        return False
    return any(marker in text for marker in ("quota", "prepayment", "billing", "resource_exhausted"))
