"""Validate source provenance and resolve field candidates without merging roofs."""

from __future__ import annotations

from collections import defaultdict
from datetime import timezone
from email.utils import getaddresses
import re
from zoneinfo import ZoneInfo

from dateutil.parser import isoparse, parse as parse_datetime

from .specification_semantics import (
    COMPLETE_SOURCE_STATUSES, EVIDENCE_VERSION, FIELD_DEFINITIONS, MISSING_CLIENT_EMAIL_REVIEW_STATUS,
    REFERENCE_FIELDS, REFERENCE_TEXT_PATTERN,
    U_VALUE_FIELDS, SpecificationEvidence, SpecificationRequestNote, drawing_reference_key, missing,
    normalize_reference_dashes, normalize_unit_spacing, scale_ratio, tp_reference_revision,
)
from .specification_request_context import (
    ADOPTED_MESSAGE_PRIORITY, ADOPTED_THREAD_PRIORITY, CLIENT_FIELDS, attachment_message, client_evidence_applies,
    outer_signature_message, parent_email, parse_outlook_gmt_date, select_client_request, source_email_messages,
    technical_evidence_context,
)
from .specification_image_text import literal_source_texts
from .specification_references import separator_variant_reference

FIELD_NAMES = tuple(FIELD_DEFINITIONS)


VALUE_CONFLICT = "Conflicting roof/drawing/request values require a confirmed target"
UNDATED_SCOPE_CONFLICT = "Undated project-wide value conflicts with the selected roof"
PAGE_SIZE_CONFLICT = "Title-block paper size differs from the PDF page dimensions; confirm the intended drawing size"
PAGE_SIZE_UNCERTAIN = "Ambiguous title-block paper size requires confirmation"
# Extraction cannot read Monday CRM. The publisher confirms such a literal D.S/bare
# reference against a CRM drawing or replaces this with a review-required issue.
UNCONFIRMED_REFERENCE = "Drawing Reference requires Monday CRM confirmation as a TaperedPlus drawing"
# A first analysis's final automatic attempt withholds unverified claims rather
# than failing the item. They are never published; a reviewer confirms the field.
WITHHELD_EVIDENCE = "Unverified evidence was withheld after automatic retries; confirm this field"


def _parse_message_date(value):
    # dayfirst=True changes YYYY-MM-DD dates with a day <= 12. ISO timestamps
    # in source metadata must keep their explicit year-month-day order.
    if stamp := parse_outlook_gmt_date(value):
        return stamp
    if re.match(r"^\d{4}-\d{2}-\d{2}(?:T|\s|$)", value):
        return isoparse(value)
    return parse_datetime(value, dayfirst=True)


def _normal(value):
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


# Where an inline image sat in an email: Outlook plain text '[cid:image001.png@...]'
# and the HTML reader's '[Image: cid:...]'. A placeholder is not quotable text.
_INLINE_IMAGE_PLACEHOLDER = re.compile(r"\[(?:image:\s*)?cid:[^\]\r\n]{1,256}\]", re.IGNORECASE)


def _excerpt_normal(value):
    # PDF text readers may add Markdown emphasis/code around labels or cells.
    # Ignore only paired presentation markers, preserving numbers, punctuation,
    # table separators and word order. Never join excerpts across an ellipsis.
    # An inline image placeholder becomes a space, so it never joins two words.
    text = _INLINE_IMAGE_PLACEHOLDER.sub(" ", str(value or ""))
    text = re.sub(r"\\([*`])", r"\1", text)
    text = re.sub(r"(?<!\*)\*\*([^*\n]+)\*\*(?!\*)|`([^`\n]+)`", lambda m: m[1] or m[2], text)
    text = re.sub(r"(?<=\d)\s*:\s*(?=\d)", ":", text)
    return _normal(text)


def _contains_excerpt(excerpt, text, *, joined_identifier=False):
    excerpt, text = _excerpt_normal(excerpt), _excerpt_normal(text)
    if not excerpt:
        return False
    # A short value such as A1 or 1:10 cannot match the prefix of A10 or 1:100.
    # '_' separates words in subjects/filenames (B265674_Project), but joins a
    # drawing number to its revision (TP16670_26.12), so references keep it.
    token = r"\w" if joined_identifier else r"[^\W_]"
    start = rf"(?<!{token})" if re.match(token, excerpt[0]) else ""
    end = rf"(?!{token})" if re.match(token, excerpt[-1]) else ""
    return re.search(start + re.escape(excerpt) + end, text) is not None


def _source_contains_excerpt(source, excerpt, *, joined_identifier=False):
    return any(_contains_excerpt(excerpt, text, joined_identifier=joined_identifier)
               for text in literal_source_texts(source))


def _reference_normal(value):
    return _normal(normalize_reference_dashes(value))


def _comparable_value(field, value):
    """Presentation-only differences per field; numbers, words and order are unchanged."""
    if field == "Drawing Reference":
        return normalize_reference_dashes(separator_variant_reference(value) or value)
    if field in REFERENCE_FIELDS:
        return normalize_reference_dashes(value)
    if field in U_VALUE_FIELDS:
        return normalize_unit_spacing(value)
    return value


def _resolved_u_value_number(field, value):
    """Compare a verified, unqualified target with its optional standard unit."""
    if field not in U_VALUE_FIELDS:
        return None
    match = re.fullmatch(
        r"([0-9]+(?:[.,][0-9]+)?)\s*w\s*/\s*m\s*(?:\u00b2|\^?2)\s*(?:[.\u00b7]\s*)?k",
        _normal(value),
    )
    return match[1] if match else None


def _contains_reference(value, snippet):
    # The snippet itself is verified literally against its source first; only
    # the drawing-reference value may read a typographic dash as '-'.
    return _contains_excerpt(normalize_reference_dashes(value), normalize_reference_dashes(snippet),
                             joined_identifier=True)


def _candidate_key(evidence):
    # A repaired excerpt may replace a rejected one only for the same claim.
    # Different values, sources, scopes, roles or dates still require review.
    # A verified literal 1/50 also settles a reformatted 1:50 for that claim.
    def part(key):
        if key == "source_id":
            return evidence.get(key)
        if key == "value" and evidence.get("field") == "Scale" and scale_ratio(evidence.get(key)):
            return scale_ratio(evidence.get(key))
        if key == "value":
            return _normal(_comparable_value(evidence.get("field"), evidence.get(key)))
        return _normal(evidence.get(key))
    return tuple(part(key) for key in (
        "field", "value", "source_id", "scope", "issuer", "role", "request_role", "message_date",
    ))


# Rejections after the source excerpt itself verified: only the value or date is unproven.
UNVERIFIED_TIMESTAMP = "Candidate request timestamp could not be verified"
REDUNDANT_REJECTION_REASONS = frozenset({
    "Raw value is absent from the supporting excerpt",
    UNVERIFIED_TIMESTAMP,
})


def _fact_key(evidence):
    """The claimed fact without its citation: field, value, scope, issuer and role."""
    field, value, _, scope, issuer, role, _, _ = _candidate_key(evidence)
    return field, value, scope, issuer, role


def _words_in_order(value, snippet):
    words = iter(re.findall(r"\w+", _excerpt_normal(snippet)))
    return all(word in words for word in re.findall(r"\w+", _excerpt_normal(value)))


def _restates_u_value(rejected, verified):
    """A verified bare U-value restated with a unit from that same citation.

    In 'U-Value*: 0.22 W/m²K (0.18 Target)' the unit is printed beside 0.22, so
    '0.18 W/m²K' is not literal, but it claims nothing beyond the verified '0.18'.
    Source, excerpt, scope, roles and date must match; the number must be identical
    and the unit must occur in the excerpt. Issuer is not verified for U-values.
    """
    if (rejected["field"] not in U_VALUE_FIELDS
            or rejected["reason"] != "Raw value is absent from the supporting excerpt"
            or not re.fullmatch(r"\d+(?:\.\d+)?", verified["value"].strip())):
        return False
    restated = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(W\s*/.+)", rejected["value"].strip(), re.IGNORECASE)
    return bool(
        restated and restated[1] == verified["value"].strip()
        and _contains_excerpt(restated[2], rejected["snippet"])
        and rejected["source_id"] == verified["source_id"]
        and _excerpt_normal(rejected["snippet"]) == _excerpt_normal(verified["snippet"])
        and all(_normal(rejected.get(key)) == _normal(verified.get(key))
                for key in ("scope", "role", "request_role", "message_date"))
    )


# Punctuation that only separates words. Symbols such as %, /, &, £ and ° carry
# meaning, and an apostrophe splits a word (Cant != Can't), so neither is ignored.
_WORD_SEPARATORS = re.compile("[,.;:!?\"()\\-\u2013\u2014\u201c\u201d]+")


def _word_sequence(value):
    """Words in order, ignoring case and word-separating punctuation.

    Punctuation inside a number (1,500 / 1.5 / 1:80 / 26-01) stays significant.
    """
    text = _excerpt_normal(value)

    def separator(match):
        start, end = match.span()
        inside_number = 0 < start and end < len(text) and text[start - 1].isdigit() and text[end].isdigit()
        return match[0] if inside_number else " "

    return " ".join(_WORD_SEPARATORS.sub(separator, text).split())


def _restates_verified_value(rejected, verified):
    """Recognize alternate spelling or presentation of an already verified claim.

    'Premier Inn, Littlehampton' cited from 'Subject: RE: Premier inn littlehampton'
    (item 3383299718, job 6c7626a8) claims nothing beyond the verified literal
    'Premier inn littlehampton'. Source, excerpt, scope, issuer, roles and date must
    match, with the same words in the same order or the known Foamglas spelling
    pair. Identifiers and U-values keep their own literal rules.
    """
    words = _word_sequence(rejected["value"])
    same_words = bool(words) and words == _word_sequence(verified["value"])
    foamglas_spelling = (rejected["field"] == "Tapered Insulation"
                        and {_normal(rejected["value"]), _normal(verified["value"])} == {"foamglas", "foamglass"})
    return bool(
        rejected["field"] not in REFERENCE_FIELDS | U_VALUE_FIELDS
        and rejected["reason"] == "Raw value is absent from the supporting excerpt"
        and (same_words or foamglas_spelling)
        and rejected["source_id"] == verified["source_id"]
        and _excerpt_normal(rejected["snippet"]) == _excerpt_normal(verified["snippet"])
        and all(_normal(rejected.get(key)) == _normal(verified.get(key))
                for key in ("scope", "issuer", "role", "request_role", "message_date"))
    )


def _title_block_reference_parts(snippet):
    """Return one literal drawing number and one labelled revision from a block.

    Never combine numbers from different drawings or select among revision rows.
    The caller still verifies the entire contiguous block against its source.
    """
    text = normalize_reference_dashes(_excerpt_normal(snippet))
    numbers = re.findall(REFERENCE_TEXT_PATTERN, text, re.IGNORECASE)
    revisions = re.findall(r"\brev(?:ision)?[\s:|=.-]*([A-Z]+)(?!\w)", text, re.IGNORECASE)
    if len(numbers) != 1 or len(revisions) != 1:
        return None
    suffix = tp_reference_revision(numbers[0], confirmed_crm=True)
    if not suffix or not re.fullmatch(r"\d+\.\d+", suffix):
        return None  # An already combined reference cannot acquire another letter.
    return numbers[0], revisions[0]


def _value_supported(evidence):
    value, snippet = evidence["value"], evidence["snippet"]
    if evidence["field"] == "Contact":
        headers = re.findall(r"(?mi)^From:[ \t]*([^\r\n]+)", snippet)
        if len(headers) == 1:
            addresses = getaddresses(headers)
            if len(addresses) == 1 and "@" in addresses[0][1]:
                parts = addresses[0][0].split(",")
                if len(parts) == 2 and all(part.strip() for part in parts):
                    # Outlook's literal 'Surname, Given name' display name.
                    # Reorder whole parts only; no initials or inferred names.
                    if _normal(value) == _normal(parts[1] + " " + parts[0]):
                        return True
    if evidence.get("reference_parts"):
        parts = evidence["reference_parts"]
        verified = _title_block_reference_parts(snippet)
        if evidence["field"] not in REFERENCE_FIELDS or len(parts) != 2:
            return False
        # Some responses redundantly split an already literal reference at '_'.
        # The full identifier must still occur contiguously in this same excerpt.
        literal = parts[0] + "_" + parts[1]
        suffix = tp_reference_revision(literal, confirmed_crm=True)
        if suffix and _contains_reference(literal, snippet):
            expected = literal if evidence["field"] == "Drawing Reference" else suffix
            if _reference_normal(value) == _reference_normal(expected):
                return True
        combined = parts[0] + " - " + parts[1]
        separate_cells = verified is not None and tuple(map(_reference_normal, parts)) == verified
        # Some responses redundantly split an already contiguous reference.
        # Accept only that exact reference, with an unrevised number and letter;
        # never assemble pieces from unrelated passages.
        literal_reference = (
            re.fullmatch(r"\d+\.\d+", tp_reference_revision(parts[0], confirmed_crm=True) or "")
            and re.fullmatch(r"[A-Za-z]+", parts[1]) and _contains_reference(combined, snippet)
        )
        if not (separate_cells or literal_reference):
            return False
        expected = (combined if evidence["field"] == "Drawing Reference"
                    else tp_reference_revision(combined, confirmed_crm=True))
        return _reference_normal(value) == _reference_normal(expected)
    if evidence["field"] == "Revision":
        # A suffix follows '_' inside an identifier, where a word-boundary
        # substring check would otherwise reject a perfectly literal revision.
        for match in re.finditer(REFERENCE_TEXT_PATTERN, normalize_reference_dashes(snippet), re.IGNORECASE):
            if _reference_normal(tp_reference_revision(match[0], confirmed_crm=True)) == _reference_normal(value):
                return True
        parts = _title_block_reference_parts(snippet)
        if parts:
            suffix = tp_reference_revision(parts[0] + " - " + parts[1], confirmed_crm=True)
            if _reference_normal(value) == _reference_normal(suffix):
                return True
    if evidence["field"] in REFERENCE_FIELDS:
        return _contains_reference(value, snippet)
    if evidence["field"] in U_VALUE_FIELDS:
        return _contains_excerpt(normalize_unit_spacing(value), normalize_unit_spacing(snippet))
    return evidence["field"] == "Date Received" or _contains_excerpt(value, snippet)


def _equivalent_description(shorter, longer):
    """Only duplicate descriptions of the SAME source passage, scope and request.

    This is not a product alias map. Both values must already be literal and the
    shorter description must occur as complete words inside the longer one.
    """
    return (shorter["field"] in {"Membrane", "VCL", "Tapered Insulation"}
            and all(shorter.get(k) == longer.get(k) for k in
                    ("source_id", "scope", "role", "request_role", "message_date", "issuer"))
            and _excerpt_normal(shorter["snippet"]) == _excerpt_normal(longer["snippet"])
            and _contains_excerpt(shorter["value"], longer["value"]))


def _request_note_issue(note, sources):
    source = sources.get(note["source_id"])
    if not source or source["status"] != "read" or not _source_contains_excerpt(source, note["snippet"]):
        return "Request note has an unverified source/excerpt"
    if note["scope"] and not _source_contains_excerpt(source, note["scope"]):
        return "Request note has an unverified roof scope"
    return None


def request_note_diagnostics(extraction):
    """Safe, indexed reasons for the same bounded recovery used by CAD fields."""
    sources = {entry["sourceId"]: entry for entry in extraction.get("sourceManifest", [])}
    issues = {}
    for index, value in enumerate(extraction.get("specificationRequestNotes") or []):
        note = SpecificationRequestNote.model_validate(value).model_dump()
        if reason := _request_note_issue(note, sources):
            issues[index] = reason
    return issues


def resolve_request_notes(extraction):
    sources = {entry["sourceId"]: entry for entry in extraction.get("sourceManifest", [])}
    context = select_client_request(list(sources.values()))
    notes = []
    for index, value in enumerate(extraction.get("specificationRequestNotes") or []):
        note = SpecificationRequestNote.model_validate(value).model_dump()
        if reason := _request_note_issue(note, sources):
            raise ValueError(f"{reason} (note index {index})")
        source = sources.get(note["source_id"])
        if technical_evidence_context(note, source, sources, context, _contains_excerpt) is None:
            continue
        note.update(filename=source["filename"], contentSha256=source["contentSha256"], observedAt=source.get("observedAt"))
        if note not in notes:
            notes.append(note)
    return notes


def _has_parent_request_date(evidence, source, sources):
    """Verify a request date through its own parent and literal message headers."""
    source_id = source["sourceId"]
    if source.get("contentId"):
        parent = parent_email(source, sources)
        if not parent or source.get("observedAt") != parent.get("observedAt"):
            return False
        if evidence["field"] in {"Company", "Contact"}:
            context = select_client_request(list(sources.values()))
            if (context and _normal(context["sentDate"]) == _normal(evidence["message_date"])
                    and client_evidence_applies(evidence, source, sources, context, _contains_excerpt)):
                return True  # A repeated client signature still identifies that client.
        message = attachment_message(source, sources)
        return (message is not None and _normal(message["sentDate"]) == _normal(evidence["message_date"])
                and evidence["request_role"] in {message["requestRole"], "document"})
    if (source.get("sourceType") != "attachment" or ":attachment:" not in source_id
            or evidence["request_role"] == "forwarded_request" or not source.get("observedAt")):
        return False
    parent = parent_email(source, sources)
    if (not parent or parent.get("sourceType") != "email_body" or parent["status"] != "read"
            or parent.get("observedAt") != source["observedAt"]):
        return False
    # The reader puts the outer headers before the first blank line. Dates in
    # forwarded bodies or unrelated emails cannot date an attachment candidate.
    header = re.split(r"\r?\n[ \t]*\r?\n", parent["text"], maxsplit=1)[0]
    dates = re.findall(r"^Date:[ \t]*([^\r\n]+)", header, flags=re.MULTILINE)
    return len(dates) == 1 and _normal(dates[0]) == _normal(evidence["message_date"])


def _scope_key(value):
    value = _normal(value)
    value = re.sub(r"^(?:bauder\s+)?roof\s*(?:num(?:ber)?\s*)?[:#-]?\s*", "", value)
    value = re.sub(r"\s+", "", value)
    return drawing_reference_key(value)


def _single_value_roof(label, failure, verified):
    """Whether a date-only copy's own roof has one verified value and nothing to reorder.

    Dates order candidates only within one scope, and a selected roof against
    project-wide (unscoped) candidates. Without unscoped candidates, a roof whose
    verified candidates all state the copy's value keeps it whatever its real date;
    other roofs' values stay a reviewable conflict.
    """
    if failure["scope"] is None or any(evidence["scope"] is None for evidence in verified):
        return False
    scope = _scope_key(failure["scope"])
    return {_excerpt_normal(_comparable_value(label, evidence["value"]))
            for evidence in verified if _scope_key(evidence["scope"]) == scope
            } == {_excerpt_normal(_comparable_value(label, failure["value"]))}


def resolve_email_evidence(extraction, scopes=(), *, _include_baseline_references=False):
    if extraction.get("specificationEvidenceVersion") != EVIDENCE_VERSION:
        raise ValueError("Waiting for evidence-aware extraction")
    manifest = extraction.get("sourceManifest")
    if not isinstance(manifest, list) or any(
        not isinstance(source, dict) or source.get("status") not in COMPLETE_SOURCE_STATUSES
        or not isinstance(source.get("text"), str) or not source.get("sourceId") for source in manifest
    ):
        raise ValueError("Incomplete source manifest; retry extraction before publication")
    sources = {source["sourceId"]: source for source in manifest}
    if len(sources) != len(manifest) or not sources or not any(source["status"] == "read" for source in manifest):
        raise ValueError("Source manifest is empty or contains duplicate identities")
    assessed = set(extraction.get("specificationAssessedFields") or [])
    client_request = select_client_request(manifest)
    missing_client_email = any(source.get("status") == MISSING_CLIENT_EMAIL_REVIEW_STATUS for source in manifest)
    candidates = defaultdict(list)
    rejected = defaultdict(list)
    excluded = defaultdict(list)
    issues = {}
    for value in extraction.get("specificationEvidence") or []:
        evidence = SpecificationEvidence.model_validate(value).model_dump()
        label = evidence["field"]
        if label not in FIELD_NAMES or label == "Incoming Information":
            continue
        def reject(reason):
            rejected[label].append({**evidence, "reason": reason})

        baseline_reference = (
            _include_baseline_references and label == "Drawing Reference" and evidence["role"] == "baseline"
            and tp_reference_revision(evidence["value"], confirmed_crm=evidence["issuer"] == "TaperedPlus")
        )
        described_deck = label == "Decking" and evidence["role"] == "baseline"
        if evidence["role"] != "requested" and not baseline_reference and not described_deck:
            continue  # Non-request facts are retained in extraction, not published.
        source = sources.get(evidence["source_id"])
        if missing_client_email and label in CLIENT_FIELDS:
            excluded[label].append({**evidence,
                "reason": "No client email was provided; client identity and request date require reviewer confirmation"})
            continue
        if (source is not None and label in CLIENT_FIELDS
                and not client_evidence_applies(evidence, source, sources, client_request, _contains_excerpt)):
            excluded[label].append({**evidence, "reason": "Evidence does not belong to the selected client request"})
            continue
        if (source is None or source["status"] != "read"
                or not _source_contains_excerpt(source, evidence["snippet"],
                                                joined_identifier=label in REFERENCE_FIELDS)):
            reject("Supporting source/excerpt could not be verified")
            continue
        technical_context = (0, None)
        if label not in CLIENT_FIELDS:
            technical_context = technical_evidence_context(evidence, source, sources, client_request, _contains_excerpt)
            if technical_context is None:
                excluded[label].append({**evidence,
                    "reason": "Attached email evidence is not part of its adopted current request"})
                continue
        if label in {"Bauder Roof Num", "Date Received"} and source["sourceType"] != "email_body":
            reject("Evidence does not meet this field's required email/request scope")
            continue
        unconfirmed_reference = False
        if label == "Drawing Reference" and not tp_reference_revision(evidence["value"]):
            # Unprefixed references require an explicit verified TP issuer claim
            # or, for a literal D.S/bare reference, Monday CRM confirmation. A
            # two-letter reference typed with '-' before its version always needs
            # Monday CRM; a TP prefix supports its own TaperedPlus issuer claim.
            variant = separator_variant_reference(evidence["value"]) is not None
            tp_issued = evidence["issuer"] == "TaperedPlus" and (
                re.search(r"Tapered\s*Plus", evidence["snippet"], re.IGNORECASE)
                or (variant and re.match(r"TP\s*\d", evidence["value"], re.IGNORECASE)))
            if ((not variant and not tp_reference_revision(evidence["value"], confirmed_crm=True))
                    or (evidence["issuer"] == "TaperedPlus" and not tp_issued)):
                reject("Drawing Reference is not verified as TaperedPlus-issued")
                continue
            # Another issuer cannot confirm the reference, so its quotation is moot.
            unconfirmed_reference = variant or not tp_issued
        if (label == "Drawing Reference" and evidence["issuer"] and not unconfirmed_reference
                and not _contains_excerpt(evidence["issuer"], evidence["snippet"])
                and not (evidence["issuer"] == "TaperedPlus" and (
                    re.match(r"TP\s*\d", evidence["value"], re.IGNORECASE)
                    or re.search(r"Tapered\s*Plus", evidence["snippet"], re.IGNORECASE)))):
            reject("Drawing issuer is absent from the supporting excerpt")
            continue
        if not _value_supported(evidence):
            reject("Raw value is absent from the supporting excerpt")
            continue
        # Carrying/upload dates are provenance, not an undated document's fact date.
        observed_at = (source.get("observedAt") if source["sourceType"] == "email_body"
                       and evidence["request_role"] == "direct_request" else None)
        if label in CLIENT_FIELDS and client_request:
            observed_at = client_request["sentAt"]
        signature = outer_signature_message(source, sources) if label == "Company" else None
        containing = signature or attachment_message(source, sources)
        if containing:
            observed_at = containing["sentAt"]
        adopted_context = technical_context[0] in {ADOPTED_MESSAGE_PRIORITY, ADOPTED_THREAD_PRIORITY}
        if adopted_context and source["sourceType"] == "email_body":
            observed_at = technical_context[1]["sentAt"]
        if evidence["message_date"]:
            try:
                messages = source_email_messages(source, include_plain=True) if source["sourceType"] == "email_body" else []
                identity_context_date = (
                    label in {"Company", "Contact"} and client_request is not None
                    and _normal(evidence["message_date"]) == _normal(client_request["sentDate"])
                    and evidence["request_role"] in {client_request["requestRole"], "document"}
                    and client_evidence_applies(evidence, source, sources, client_request, _contains_excerpt)
                )
                message_verified = (identity_context_date or not messages or any(
                    _normal(message["sentDate"]) == _normal(evidence["message_date"])
                    and _contains_excerpt(evidence["snippet"], message["text"])
                    and evidence["request_role"] in {message["requestRole"], "document"}
                    for message in messages))
                if (not message_verified
                        or (signature and _normal(evidence["message_date"]) != _normal(signature["sentDate"]))
                        or (source.get("contentId") and not _has_parent_request_date(evidence, source, sources))
                        or (not any(_normal(evidence["message_date"]) in _normal(text) for text in literal_source_texts(source))
                     and not _has_parent_request_date(evidence, source, sources))
                        or not re.search(r"\b(?:19|20)\d{2}\b", evidence["message_date"])):
                    raise ValueError("Unverified message date")
                timestamp = _parse_message_date(evidence["message_date"])
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=ZoneInfo("Europe/London"))
                observed_at = timestamp.astimezone(timezone.utc).isoformat()
            except (ValueError, OverflowError):
                reject(UNVERIFIED_TIMESTAMP)
                continue
        candidates[label].append({**evidence, "observedAt": observed_at,
                                  "sourceObservedAt": source.get("observedAt"),
                                  "filename": source["filename"], "contentSha256": source["contentSha256"],
                                  "requestContextPriority": technical_context[0],
                                  **({"attachedMessageSourceId": technical_context[1]["sourceId"]}
                                     if adopted_context else {}),
                                  **({"crmConfirmation": "required"} if unconfirmed_reference else {})})
        if label == "Page Size" and re.fullmatch(r"(?:ISO\s*)?[ABC][A-Z]", evidence["value"].strip(), re.IGNORECASE):
            issues[label] = PAGE_SIZE_UNCERTAIN
        if label == "Page Size" and source.get("pdfPageSizes"):
            size = re.fullmatch(r"(?:ISO\s*)?(A[0-6])", evidence["value"].strip(), re.IGNORECASE)
            if size and size[1].upper() not in source["pdfPageSizes"]:
                issues[label] = PAGE_SIZE_CONFLICT

    for label, failures in rejected.items():
        verified = {_candidate_key(evidence) for evidence in candidates[label]}
        # An undated verified candidate keeps its scope out of date-based selection,
        # so a duplicate of that same fact cannot add a value or reorder the scope.
        # Its verified excerpt must still contain the value's words in order.
        undated = {_fact_key(evidence) for evidence in candidates[label] if evidence["observedAt"] is None}
        # Only the date failed for a timestamp rejection; its excerpt, scope and
        # value verified. When every verified candidate that its date could be
        # ordered against states that same value, its claimed date or
        # direct/forwarded role cannot add, supersede or reorder a value, so the
        # copy is redundant even if the fact is dated.
        verified_facts = {_fact_key(evidence) for evidence in candidates[label]}
        single_value = len({_excerpt_normal(_comparable_value(label, evidence["value"]))
                            for evidence in candidates[label]}) == 1
        for failure in failures:
            if _candidate_key(failure) in verified:
                failure["status"] = "repaired"
            elif ((failure["reason"] in REDUNDANT_REJECTION_REASONS and _fact_key(failure) in undated
                   and _words_in_order(failure["value"], failure["snippet"]))
                  or (failure["reason"] == UNVERIFIED_TIMESTAMP and _fact_key(failure) in verified_facts
                      and (single_value or _single_value_roof(label, failure, candidates[label])))
                  or any(_restates_u_value(failure, evidence) or _restates_verified_value(failure, evidence)
                         for evidence in candidates[label])):
                failure["status"] = "redundant"
            else:
                failure["status"] = "unverified"
                issues[label] = failure["reason"]

    # Withheld claims stay visible to reviewers but never become candidates.
    withheld = set()
    for value in extraction.get("specificationWithheldEvidence") or []:
        label = value.get("field") if isinstance(value, dict) else None
        if label in FIELD_NAMES and label != "Incoming Information":
            rejected[label].append({**value, "status": "withheld"})
            issues[label] = WITHHELD_EVIDENCE
            withheld.add(label)

    raw, provenance = {}, {}
    extracted = extraction.get("performanceParameters") or {}
    selected_scopes = {_scope_key(scope) for scope in scopes if scope}
    for label in FIELD_NAMES:
        if label == "Incoming Information":
            raw[label], provenance[label] = "", {"status": "blank", "source": "Business Rule"}
            continue
        options = candidates[label]
        if label not in assessed:
            issues[label] = "Field was not assessed across all sources"
        # Select the target roof/drawing, plus project-wide facts. Without a
        # matching target, distinct scoped values remain a reviewable conflict.
        matched = [e for e in options if e["scope"] is not None and _scope_key(e["scope"]) in selected_scopes]
        if matched:
            general = [e for e in options if e["scope"] is None]
            cutoff = max(e["observedAt"] for e in matched) if all(e["observedAt"] for e in matched) else None
            later_general = [e for e in general if cutoff and e["observedAt"] and e["observedAt"] > cutoff]
            options = later_general or matched
            matched_values = {_resolved_u_value_number(label, e["value"]) or _normal(e["value"]) for e in matched}
            if any(e["observedAt"] is None and (_resolved_u_value_number(label, e["value"]) or _normal(e["value"]))
                   not in matched_values for e in general):
                issues[label] = UNDATED_SCOPE_CONFLICT
        by_scope = defaultdict(list)
        for evidence in options:
            by_scope[_scope_key(evidence["scope"])].append(evidence)
        current = []
        for scoped in by_scope.values():
            priority = max((entry.get("requestContextPriority", 0) for entry in scoped), default=0)
            if priority:
                scoped = [entry for entry in scoped if entry.get("requestContextPriority", 0) == priority]
            # Explicit supersession is accepted only within the same scope and
            # with a later known request timestamp. Upload IDs never decide.
            superseded = set()
            for newer in scoped:
                for older in scoped:
                    if (older["value"] in newer["supersedes"] and newer["observedAt"] and older["observedAt"]
                            and newer["observedAt"] > older["observedAt"]):
                        superseded.add(older["value"])
            scoped = [e for e in scoped if e["value"] not in superseded]
            times = [e["observedAt"] for e in scoped if e["observedAt"]]
            attached_messages = {e["attachedMessageSourceId"] for e in scoped if e.get("attachedMessageSourceId")}
            if times and all(e["observedAt"] for e in scoped) and len(attached_messages) <= 1:
                newest = max(times)
                scoped = [e for e in scoped if e["observedAt"] == newest]
            current.extend(scoped)
        current = [e for e in current if not any(
            _normal(e["value"]) != _normal(other["value"]) and _equivalent_description(e, other)
            for other in current)]
        distinct = {
            _resolved_u_value_number(label, e["value"]) or _excerpt_normal(_comparable_value(label, e["value"]))
            for e in current
        }
        if len(distinct) > 1:
            issues[label] = VALUE_CONFLICT
        selected = current[0] if len(distinct) == 1 else None
        if selected is not None and all(e.get("crmConfirmation") == "required" for e in current):
            issues.setdefault(label, UNCONFIRMED_REFERENCE)
        scalar = extracted.get(label, extracted.get(label.replace("U Value", "U-Value")))
        if selected is None and not missing(scalar):
            issues.setdefault(label, "Populated extraction has no verified applicable evidence")
        # Resolved references use the standard '-' (and '_' for a typed separator
        # variant) for CAD export and CRM matching; the selected evidence below
        # keeps its literal value and excerpt.
        raw[label] = (None if not selected else _comparable_value(label, selected["value"])
                      if label in REFERENCE_FIELDS else selected["value"])
        provenance[label] = {
            "source": "Email/Attachment", "status": "conflict" if label in issues else "provided" if selected else "missing",
            "selected": selected, "candidates": list(candidates[label]),
            **({"rejectedCandidates": rejected[label]} if rejected[label] else {}),
            **({"excludedCandidates": excluded[label]} if excluded[label] else {}),
            "rationale": "Most recent applicable request within the confirmed scope; common values may span roofs",
        }
    for label in withheld:
        issues[label] = WITHHELD_EVIDENCE
    return raw, provenance, issues


def resolve_baseline_drawing_identity(extraction):
    """Verify an amendment's existing drawing identity, without promoting its specs.

    Historical manufacturer/architect references are not TP drawing identities.
    Every accepted baseline reference passes the normal citation, value, issuer
    and date checks. Different references remain ambiguous even across dates:
    chronology alone does not establish which existing drawing is being amended.
    """
    _, provenance, issues = resolve_email_evidence(extraction, _include_baseline_references=True)
    reference = provenance["Drawing Reference"]
    candidates = reference["candidates"]
    by_scope = defaultdict(list)
    for candidate in candidates:
        by_scope[_scope_key(candidate["scope"])].append(candidate)
    candidates = []
    for scoped in by_scope.values():
        priority = max((candidate.get("requestContextPriority", 0) for candidate in scoped), default=0)
        candidates.extend(candidate for candidate in scoped if candidate.get("requestContextPriority", 0) == priority)
    reason = issues.get("Drawing Reference")
    if len({drawing_reference_key(candidate["value"]) for candidate in candidates}) > 1:
        reason = VALUE_CONFLICT
    return candidates, reason
