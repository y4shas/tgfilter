import json
import logging
import re
import threading
import time
from datetime import timedelta, timezone

from google import genai
from google.genai import types

from config import GEMINI_API_KEY, GEMINI_MODELS, GEMINI_RPM
from file_extractor import classify_file, extract_text_from_docx, extract_text_from_plain, extract_text_from_xlsx

logger = logging.getLogger(__name__)
SOURCE_TIMEZONE = timezone(timedelta(hours=5, minutes=30))

# New unified Google GenAI SDK client (replaces the deprecated google.generativeai package).
client = genai.Client(api_key=GEMINI_API_KEY)

_request_rate_lock = threading.Lock()
_next_gemini_request_at = 0.0


def _pace_gemini_request():
    """Space Gemini API request starts to stay within the configured RPM."""
    global _next_gemini_request_at
    interval = 60.0 / GEMINI_RPM
    with _request_rate_lock:
        delay = _next_gemini_request_at - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        _next_gemini_request_at = time.monotonic() + interval

_SCHEMA_BLOCK = """{
  "id": string,                  // must exactly match the message id given to you
  "is_opportunity": boolean,
  "is_follow_up": boolean,       // true only for an update to an existing recruitment process
  "title": string,
  "organization": string,
  "summary": string,
  "requirements": [string],
  "survey_link": string,
  "other_links": [string],
  "due_date": string,             // normalized deadline text, preserving any stated time
  "due_datetime": string,         // ISO 8601 with UTC offset, or "" if no deadline can be resolved
  "stipend_or_pay": string,
  "location": string,
  "attachment_text": string,     // verbatim/near-verbatim text visible in any attached image or PDF for this message ("" if no such attachment or no readable text)
  "confidence": number
}"""

_RULES = """Rules:
- Mark "is_opportunity" true only for a new job/internship/hackathon/competition announcement \
that clearly invites people to apply (for example, through a form/survey link, an email address, \
or explicit application instructions).
- For updates about a recruitment process already in progress (shortlist/selection results, \
interview/test updates, reminders, next steps, or deadline changes), set "is_opportunity" false and \
"is_follow_up" true. Populate "organization" only when the company is stated or clear, and summarize \
the update. Do not treat these updates as new opportunities.
- If the message is unrelated small talk, a question, a meme, or anything with no recruitment \
process attached (new or ongoing), set "is_opportunity" to false and leave other fields as empty \
defaults ("" or []).
- For messages that are neither new announcements nor follow-ups, set both booleans false and leave \
all other fields at their empty defaults ("" or []).
- Preserve deadline clock times in "due_date"; do not reduce a date-and-time deadline to a date only.
- Resolve relative date words such as today, tomorrow, and weekdays against the source timestamp \
provided for that specific message, using Asia/Kolkata. Never use the current system date.
- Set "due_datetime" to a normalized ISO 8601 date/time with its UTC offset whenever the deadline \
can be resolved. If a clock time is given without a timezone, assume Asia/Kolkata (+05:30). If only \
a calendar date is given, use 23:59:59 Asia/Kolkata as the end-of-day deadline. Leave "due_datetime" \
empty only when the deadline cannot be resolved to a date.
- Do not invent information that is not present in that message's text or attached file content.
- For "attachment_text": if the message has an image or PDF attachment, transcribe the visible/readable \
text from it as faithfully as you can (this is used for downstream name/contact matching, not display, \
so prioritize completeness over polish). Leave "" if there is no image/PDF attachment or nothing legible.
- Treat each message completely independently -- do not let one message's content influence another's \
classification.
"""

SINGLE_SYSTEM_PROMPT = f"""You are an assistant that monitors a Telegram group chat where students and \
job seekers post internship / job / opportunity announcements, often containing an application \
form link (e.g. forms.gle, forms.google.com, docs.google.com/forms, typeform, airtable, tally.so, \
or a custom application URL) and requirements such as eligibility, skills, deadline, stipend, etc. \
Classify new announcements that invite people to apply and identify follow-up messages about \
recruitment processes already in progress, such as shortlist/selection results, reminders, or next-step \
instructions. Follow-ups are not new opportunities.

Respond with ONLY valid JSON (no markdown fences, no commentary) matching this schema exactly \
(omit the "id" field):
{_SCHEMA_BLOCK}

{_RULES}"""

BATCH_SYSTEM_PROMPT = f"""You are an assistant that monitors a Telegram group chat where students and \
job seekers post internship / job / opportunity announcements, often containing an application \
form link (e.g. forms.gle, forms.google.com, docs.google.com/forms, typeform, airtable, tally.so, \
or a custom application URL) and requirements such as eligibility, skills, deadline, stipend, etc. \
Classify new announcements that invite people to apply and identify follow-up messages about \
recruitment processes already in progress, such as shortlist/selection results, reminders, or next-step \
instructions. Follow-ups are not new opportunities.

You will receive MULTIPLE Telegram messages in a single request. Each message is delimited by a \
marker line exactly like:
=== MESSAGE id=<ID> ===
followed by a source timestamp in Asia/Kolkata, then that message's text and any attached file \
content belonging to that specific message (still before the next "=== MESSAGE id=..." marker). \
Treat the timestamp as metadata, not as part of the Telegram message text.

Analyze each message independently and respond with ONLY a valid JSON array (no markdown fences, \
no commentary), containing exactly one object per message, in any order, each matching this schema:
{_SCHEMA_BLOCK}

The "id" field in each object MUST exactly match the id from that message's marker line.

{_RULES}"""

DEFAULT_RESULT = {
    "is_opportunity": False,
    "is_follow_up": False,
    "title": "",
    "organization": "",
    "summary": "",
    "requirements": [],
    "survey_link": "",
    "other_links": [],
    "due_date": "",
    "due_datetime": "",
    "stipend_or_pay": "",
    "location": "",
    "attachment_text": "",
    "confidence": 0.0,
}


def build_attachment_parts(attachments):
    """attachments: list of {"path": str, "filename": str}.

    Returns (parts, local_text):
      - parts: Gemini content parts (PDFs/images uploaded via the Files API immediately --
        handles persist ~48h, so it's safe to build these ahead of time and reuse them in a
        later batched call; docx/plain text is inlined as labeled text parts).
      - local_text: the raw extracted body text for docx/plain-text/xlsx attachments (no
        labels/filenames), for local fuzzy-matching use -- image/PDF text isn't available
        locally, it comes back from Gemini as "attachment_text" in the analysis result instead.
    """
    parts = []
    local_text_chunks = []

    for att in attachments:
        path, filename = att["path"], att["filename"]
        kind = classify_file(path)

        if kind == "gemini_native":
            try:
                _pace_gemini_request()
                parts.append(client.files.upload(file=path))
            except Exception as e:
                logger.error(f"Failed to upload {path} to Gemini: {e}")
                parts.append(f"\n[Attached file '{filename}' could not be uploaded for analysis]\n")
        elif kind == "docx":
            text = extract_text_from_docx(path)
            if text:
                parts.append(f"\n[Attached file '{filename}' content]:\n{text}\n")
                local_text_chunks.append(text)
        elif kind == "plain_text":
            text = extract_text_from_plain(path)
            if text:
                parts.append(f"\n[Attached file '{filename}' content]:\n{text}\n")
                local_text_chunks.append(text)
        elif kind == "xlsx":
            text = extract_text_from_xlsx(path)
            if text:
                local_text_chunks.append(text)
        else:
            parts.append(f"\n[Attached file '{filename}': unsupported file type, content not read]\n")

    return parts, "\n".join(local_text_chunks)


def _status_code(error):
    for value in (
        getattr(error, "code", None),
        getattr(error, "status_code", None),
        getattr(error, "status", None),
        getattr(getattr(error, "response", None), "status_code", None),
    ):
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                if str(value).upper().endswith("503"):
                    return 503
    return 503 if re.search(r"\b503\b", str(error)) else None


def _generate(system_prompt, content_parts):
    """Try configured models in order and retry the chain after all return 503."""
    delay = 5
    while True:
        for index, model in enumerate(GEMINI_MODELS):
            try:
                _pace_gemini_request()
                response = client.models.generate_content(
                    model=model,
                    contents=content_parts,
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        response_mime_type="application/json",
                    ),
                )
                if index:
                    logger.info("Gemini classification succeeded using fallback model %s", model)
                return response
            except Exception as error:
                if _status_code(error) != 503:
                    raise
                if index + 1 < len(GEMINI_MODELS):
                    logger.warning(
                        "Gemini model %s returned 503; falling back to %s",
                        model,
                        GEMINI_MODELS[index + 1],
                    )
        logger.warning(
            "All configured Gemini models returned 503; retrying model chain in %s seconds",
            delay,
        )
        time.sleep(delay)
        delay = min(delay * 2, 60)


def _source_timestamp_text(value):
    if value is None:
        return "Source timestamp unavailable"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    local_time = value.astimezone(SOURCE_TIMEZONE)
    return f"Source timestamp in Asia/Kolkata: {local_time.isoformat()}"


# Matches a backslash NOT followed by a character that's valid after "\" in JSON
# (", \, /, b, f, n, r, t, u). Gemini occasionally emits a literal stray backslash inside a
# string value -- most often in "attachment_text" (OCR'd dates like "31\08\2026", file paths,
# stray symbols) -- which json.loads rejects outright with "Invalid \escape".
_INVALID_ESCAPE_RE = re.compile(r'\\(?!["\\/bfnrtu])')


def _parse_json(raw: str):
    """json.loads with one fallback: if it fails specifically on an invalid escape sequence,
    double up any stray backslashes and retry once before giving up."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        if "escape" not in str(e).lower():
            raise
        logger.warning(f"Gemini JSON had an invalid escape sequence, attempting to repair: {e}")
        fixed = _INVALID_ESCAPE_RE.sub(r"\\\\", raw)
        return json.loads(fixed)  # let this raise if still broken -- caller logs + falls back


def analyze_message(message_text: str, attachments=None, source_posted_at=None) -> dict:
    """Single-message analysis (kept around for testing / very low-traffic setups)."""
    attachments = attachments or []
    content_parts = [
        f"{_source_timestamp_text(source_posted_at)}\n"
        f"Telegram message text:\n{message_text or '(empty message, see attachments)'}"
    ]
    parts, _local_text = build_attachment_parts(attachments)
    content_parts.extend(parts)

    raw = ""
    try:
        response = _generate(SINGLE_SYSTEM_PROMPT, content_parts)
        raw = (response.text or "").strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        data = _parse_json(raw)
        result = dict(DEFAULT_RESULT)
        result.update(data)
        return result
    except json.JSONDecodeError as e:
        logger.error(f"Gemini returned non-JSON response: {e}\nRaw (truncated): {raw[:500]}")
        return dict(DEFAULT_RESULT)
    except Exception as e:
        logger.error(f"Gemini analysis failed: {e}")
        return dict(DEFAULT_RESULT)


def analyze_batch(items) -> dict:
    """
    items: list of {"id": str, "text": str, "parts": list} -- "parts" is the pre-built output
    of build_attachment_parts() for that message.

    Returns a dict mapping id -> result dict (schema of DEFAULT_RESULT). Any id missing from
    Gemini's response, or the whole call failing, falls back to DEFAULT_RESULT for that id so a
    bad/partial batch response never silently drops a message -- it's just treated as "not an
    opportunity" and logged.
    """
    if not items:
        return {}

    content_parts = []
    for item in items:
        content_parts.append(
            f"=== MESSAGE id={item['id']} ===\n"
            f"{_source_timestamp_text(item.get('posted_at'))}\n"
            f"{item['text'] or '(empty message, see attachments)'}"
        )
        content_parts.extend(item.get("parts", []))

    results = {item["id"]: dict(DEFAULT_RESULT) for item in items}
    raw = ""
    try:
        response = _generate(BATCH_SYSTEM_PROMPT, content_parts)
        raw = (response.text or "").strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        data = _parse_json(raw)
        if not isinstance(data, list):
            raise ValueError("Expected a JSON array from batch analysis")
        for entry in data:
            entry_id = str(entry.get("id", ""))
            if entry_id in results:
                merged = dict(DEFAULT_RESULT)
                merged.update(entry)
                results[entry_id] = merged
            else:
                logger.warning(f"Gemini batch response contained unknown id {entry_id!r}, ignoring")
        missing = [i for i in results if i not in {str(e.get('id', '')) for e in data}]
        if missing:
            logger.warning(f"Gemini batch response missing ids {missing}, defaulting to not-an-opportunity")
        return results
    except json.JSONDecodeError as e:
        logger.error(f"Gemini batch returned non-JSON response: {e}\nRaw (truncated): {raw[:800]}")
        return results
    except Exception as e:
        logger.error(f"Gemini batch analysis failed: {e}")
        return results
