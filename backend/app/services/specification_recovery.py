"""Bounded, audited repair of extraction evidence against the immutable inventory.

The model may correct a citation, never make an unsupported claim publishable.
Changes to facts, roof or request chronology remain separate claims. A mistaken
requested external drawing identity may become context only with verified source
authorship. Unquoted issuers may be removed from structurally valid drawing
identities or non-reference fields; replacement branding must be literal source
text.
"""

import re

from .performance_specification_evidence import (
    _comparable_value, _contains_excerpt, _contains_reference, _excerpt_normal, _normal,
    _parse_message_date, _value_supported,
    request_note_diagnostics, resolve_email_evidence, resolve_request_notes, _source_contains_excerpt,
)
from .specification_semantics import (
    EVIDENCE_VERSION, REFERENCE_FIELDS, U_VALUE_FIELDS, canonical_label, missing, normalize_reference_dashes,
    normalize_unit_spacing, scale_ratio, tp_reference_revision,
)
from .specification_image_text import literal_image_regions, literal_source_texts
from .specification_request_context import (
    attachment_message, attachment_messages, parent_email, request_context_summary, select_client_request, source_email_messages,
)
from .spreadsheet_extraction import is_spreadsheet


def extraction_payload(result, manifest):
    return {
        "specificationEvidenceVersion": EVIDENCE_VERSION,
        "specificationAssessedFields": result.specification_assessed_fields,
        "specificationEvidence": [e.model_dump() for e in result.specification_evidence],
        "specificationRequestNotes": [n.model_dump() for n in result.specification_request_notes],
        "specificationWithheldEvidence": list(result._withheld_evidence),
        "specificationWithheldRequestNotes": list(result._withheld_request_notes),
        "performanceParameters": {**{canonical_label(k): v for k, v in result.as_canonical_parameters().items()},
                                  "Bauder Roof Num": result.bauder_roof_num},
        "sourceManifest": manifest,
        "requestContext": request_context_summary(select_client_request(manifest)),
    }


def evidence_diagnostics(result, manifest, *, include_baseline_references=False):
    payload = extraction_payload(result, manifest)
    _, provenance, issues = resolve_email_evidence(
        payload, _include_baseline_references=include_baseline_references)
    return provenance, issues


def bound_verified_request_notes(data, manifest):
    """Split an oversized literal citation without truncating a constraint."""
    sources = {s["sourceId"]: s for s in manifest or []}
    if not isinstance(data, dict) or not isinstance(data.get("specification_request_notes", []), list):
        return data, []  # The original model schema reports the type error.
    notes, repairs = [], []
    for note in data.get("specification_request_notes", []):
        text = note.get("snippet") if isinstance(note, dict) else None
        source = sources.get(note.get("source_id")) if isinstance(note, dict) else None
        if (not isinstance(text, str) or len(text) <= 2000 or not source or source["status"] != "read"
                or not _source_contains_excerpt(source, text)):
            notes.append(note)
            continue
        pieces = []
        remaining = text
        while len(remaining) > 2000:
            # Keep words, signed numbers and URLs intact. An unbroken long token
            # stays invalid; truncation would turn it into a different claim.
            stops = list(re.finditer(r"\s+", remaining[:2001]))
            if not stops:
                pieces = []
                break
            stop = stops[-1].start()
            if stop == 0:
                pieces = []
                break
            pieces.append({**note, "snippet": remaining[:stop]})
            remaining = remaining[stops[-1].end():]
        if not pieces:
            notes.append(note)
            continue
        if remaining:
            pieces.append({**note, "snippet": remaining})
        notes.extend(pieces)
        repairs.append({"reason": "Split a verified contiguous note into bounded citations",
                        "before": note, "after": pieces, "contentSha256": source["contentSha256"]})
    return {**data, "specification_request_notes": notes}, repairs


def drop_blank_evidence(data):
    """Drop citations whose value or excerpt is blank; they assert no checkable fact.

    A populated scalar left without a citation still enters targeted recovery and
    the verifier's normal evidence gates instead of failing schema validation.
    """
    if not isinstance(data, dict) or not isinstance(data.get("specification_evidence", []), list):
        return data, []  # The original model schema reports the type error.
    kept, repairs = [], []
    for evidence in data.get("specification_evidence", []):
        if isinstance(evidence, dict) and any(
                isinstance(evidence.get(key), str) and not evidence[key].strip() for key in ("value", "snippet")):
            repairs.append({"reason": "Dropped blank evidence citation", "field": evidence.get("field"),
                            "before": evidence, "after": None})
            continue
        kept.append(evidence)
    return ({**data, "specification_evidence": kept}, repairs) if repairs else (data, [])


def repair_image_company_citations(result, manifest):
    """Restore one complete literal image region; never change the claimed name."""
    sources = {source["sourceId"]: source for source in manifest}
    for index, old in enumerate(result.specification_evidence):
        source = sources.get(old.source_id)
        if (old.field == "Company" and source and source["status"] == "read"
                and source["sourceType"] == "email_body" and not _value_supported(old.model_dump())
                and _source_contains_excerpt(source, old.snippet)):
            # A URL cannot establish a company name. The exact claimed branding
            # may instead be in one CID-linked logo in that same signature.
            messages = [m for m in source_email_messages(source)
                        if _contains_excerpt(old.snippet, m["text"])
                        and old.request_role in {m["requestRole"], "document"}
                        and (not old.message_date or _normal(old.message_date) == _normal(m["sentDate"]))]
            matches = []
            if len(messages) == 1 and messages[0]["sender"] and messages[0]["sentAt"]:
                for image in manifest:
                    if (image["status"] != "read" or not image.get("imageTextRegions")
                            or parent_email(image, sources) is not source):
                        continue
                    associated = attachment_messages(image, sources)
                    if (not any(all(m[k] == messages[0][k] for k in ("sender", "sentAt", "messageIndex")) for m in associated)
                            or any(m["sender"] != messages[0]["sender"] for m in associated)):
                        continue
                    for region in literal_image_regions(image["text"]):
                        if _contains_excerpt(old.value, region["text"]):
                            matches.append((image, region))
            if len(matches) == 1:
                image, region = matches[0]
                new = old.model_copy(update={"source_id": image["sourceId"], "snippet": region["text"],
                                             "location": "TEXT REGION " + region["id"]})
                result.specification_evidence[index] = new
                result._evidence_repairs.append({"reason": "Verified same-message inline company citation repair",
                    "before": old.model_dump(), "after": new.model_dump(),
                    "contentSha256": image["contentSha256"], "parentEmailContentSha256": source["contentSha256"]})
                continue
        if (old.field != "Company" or not source or source["status"] != "read"
                or not source.get("imageTextRegions")):
            continue
        if _source_contains_excerpt(source, old.snippet) and _value_supported(old.model_dump()):
            continue
        # Reparse immutable text; metadata alone cannot supply a fabricated region.
        matches = [region for region in literal_image_regions(source["text"])
                   if _contains_excerpt(old.value, region["text"])]
        if len(matches) != 1:
            continue
        new = old.model_copy(update={"snippet": matches[0]["text"]})
        result.specification_evidence[index] = new
        result._evidence_repairs.append({
            "reason": "Verified literal image-region citation repair", "regionId": matches[0]["id"],
            "before": old.model_dump(), "after": new.model_dump(),
            "contentSha256": source["contentSha256"],
        })


def repair_template_markers(result, manifest):
    """Restore literal ***…*** template markers that a response dropped from its value.

    Specification templates mark unresolved text with ***. Removing them would hide
    that, so the verifier rejects such a value. The repair uses only the verified
    excerpt itself: the value's words, in order, must form one unique contiguous
    passage of it whose markers are balanced. No other word or character changes.
    """
    sources = {source["sourceId"]: source for source in manifest}
    marker = r"(?:\*{3})?"
    for index, old in enumerate(result.specification_evidence):
        source = sources.get(old.source_id)
        if (not source or source["status"] != "read" or "*" in old.value
                or _value_supported(old.model_dump()) or not _source_contains_excerpt(source, old.snippet)):
            continue
        pattern = (r"(?<![\w*])" + r"\s+".join(marker + re.escape(token) + marker for token in old.value.split())
                   + r"(?![\w*])")
        matches = list(re.finditer(pattern, re.sub(r"\\([*`])", r"\1", old.snippet), re.IGNORECASE))
        if len(matches) != 1:
            continue
        markers = len(re.findall(r"\*{3}", matches[0][0]))
        new = old.model_copy(update={"value": matches[0][0]})
        if not markers or markers % 2 or not _value_supported(new.model_dump()):
            continue
        result.specification_evidence[index] = new
        result._evidence_repairs.append({
            "reason": "Verified literal template-marker repair",
            "before": old.model_dump(), "after": new.model_dump(),
            "contentSha256": source["contentSha256"],
        })


_TITLE_BLOCK_SCALE = re.compile(
    r"\s*(?:drawing[ \t]+)?scale(?:[ \t]*@[ \t]*(?P<label_size>A[0-6]))?"
    r"(?:[ \t]*:[ \t]*|[ \t]+)(?P<ratio>[0-9]+[ \t]*(?:[:/]|[ \t]to[ \t])[ \t]*[0-9]+)"
    r"(?:[ \t]*@[ \t]*(?P<ratio_size>A[0-6]))?\.?\s*",
    re.IGNORECASE,
)


def repair_literal_scale_citations(result, manifest):
    """Restore the notation of a single labelled drawing scale in its verified citation."""
    sources = {source["sourceId"]: source for source in manifest}
    for index, old in enumerate(result.specification_evidence):
        if old.field != "Scale" or old.role != "requested":
            continue
        before = old.model_dump()
        ratio = scale_ratio(old.value)
        source = sources.get(old.source_id)
        if (ratio is None or not source or source["status"] != "read"
                or _value_supported(before) or not _source_contains_excerpt(source, old.snippet)):
            continue
        # Only a complete scale label can establish this fact. Excerpts with other
        # ratios, fall annotations or explanatory text are left to evidence recovery.
        snippet = re.sub(r"(?<!\*)\*\*([^*\n]+)\*\*(?!\*)|`([^`\n]+)`", lambda m: m[1] or m[2], old.snippet)
        match = _TITLE_BLOCK_SCALE.fullmatch(snippet)
        if (not match or (match["label_size"] and match["ratio_size"])
                or scale_ratio(match["ratio"]) != ratio):
            continue
        new = old.model_copy(update={"value": match["ratio"]})
        after = new.model_dump()
        if not _value_supported(after):
            continue
        result.specification_evidence[index] = new
        result._evidence_repairs.append({
            "reason": "Verified literal scale notation repair",
            "before": before, "after": after,
            "contentSha256": source["contentSha256"],
        })


_PARENTHETICAL_U_VALUE_TARGET = re.compile(
    r"u[- ]value\*?\s*:\s*[0-9]+(?:[.,][0-9]+)?\s+"
    r"(?P<unit>w\s*/\s*m\s*(?:\u00b2|\^?2)\s*(?:[.\u00b7]\s*)?k)\s*"
    r"\(\s*(?P<target>[0-9]+(?:[.,][0-9]+)?)\s+target\s*\)(?:\s*\(effective\))?"
)


def repair_literal_u_value_citations(result, manifest):
    """Restore a bare labelled target when the model copied the achieved value's unit,
    or omitted the requested role on an already-verified parenthetical target line."""
    sources = {source["sourceId"]: source for source in manifest}
    for index, old in enumerate(result.specification_evidence):
        if old.field != "Target U Value" or old.role != "requested":
            continue
        before = old.model_dump()
        source = sources.get(old.source_id)
        if (not source or source["status"] != "read" or _value_supported(before)
                or not _source_contains_excerpt(source, old.snippet)):
            continue
        match = _PARENTHETICAL_U_VALUE_TARGET.fullmatch(
            _excerpt_normal(normalize_unit_spacing(old.snippet)),
        )
        if not match or _excerpt_normal(normalize_unit_spacing(old.value)) != f"{match['target']} {match['unit']}":
            continue
        new = old.model_copy(update={"value": match["target"]})
        after = new.model_dump()
        if not _value_supported(after):
            continue
        result.specification_evidence[index] = new
        result._evidence_repairs.append({
            "reason": "Verified literal parenthetical U-value target repair",
            "before": before, "after": after,
            "contentSha256": source["contentSha256"],
        })
    if (missing(result.target_u_value)
            or any(e.field == "Target U Value" and e.role in {"requested", "withdrawn"}
                   for e in result.specification_evidence)):
        return
    scalar = _excerpt_normal(normalize_unit_spacing(result.target_u_value))
    targets = set()
    proposed = {}
    for old in result.specification_evidence:
        if old.field != "Target U Value" or old.role not in {"achieved", "baseline"}:
            continue
        source = sources.get(old.source_id)
        if not source or source["status"] != "read" or not _source_contains_excerpt(source, old.snippet):
            continue
        match = _PARENTHETICAL_U_VALUE_TARGET.fullmatch(
            _excerpt_normal(normalize_unit_spacing(old.snippet)),
        )
        if not match:
            continue
        targets.add(match["target"])
        if scalar not in {match["target"], f"{match['target']} {match['unit']}"}:
            continue
        candidate = old.model_copy(update={"role": "requested", "value": match["target"], "supersedes": []})
        if not _value_supported(candidate.model_dump()):
            continue
        key = (old.source_id, _excerpt_normal(old.snippet), _normal(old.scope),
               old.request_role, _normal(old.message_date))
        proposed.setdefault(key, (old, candidate, source))
    if not proposed or len(targets) != 1:
        return
    check_payload = {
        **extraction_payload(result, manifest),
        "specificationEvidence": [candidate.model_dump() for _, candidate, _ in proposed.values()],
    }
    _, provenance, _ = resolve_email_evidence(check_payload)
    verified_keys = {
        (e["source_id"], _excerpt_normal(e["snippet"]), _normal(e["scope"]),
         e["request_role"], _normal(e["message_date"]))
        for e in provenance["Target U Value"].get("candidates", [])
    }
    for key, (old, candidate, source) in proposed.items():
        if key not in verified_keys:
            continue
        result.specification_evidence.append(candidate)
        result._evidence_repairs.append({
            "reason": "Verified literal parenthetical U-value target role repair",
            "before": old.model_dump(), "after": candidate.model_dump(),
            "contentSha256": source["contentSha256"],
        })


_SPREADSHEET_HEADER_PREFIXES = (
    "Workbook: ", "Worksheet: ", "First populated row (excerpt): ",
    "Extraction scope: ", "Extraction notice: ",
)
_SPREADSHEET_CELL_PREFIX = re.compile(r"^(?P<coord>[A-Z]{1,3}[1-9]\d*(?: \(continued\))?)=(?P<value>.*)$")
_SPREADSHEET_CELL_SPLIT = re.compile(r" \| (?=[A-Z]{1,3}[1-9]\d*(?: \(continued\))?=)")


def repair_spreadsheet_cell_citations(result, manifest):
    """Restore synthetic spreadsheet cell prefixes omitted from a contiguous row excerpt."""
    sources = {source["sourceId"]: source for source in manifest}
    parsed_rows = {}
    for index, old in enumerate(result.specification_evidence):
        source = sources.get(old.source_id)
        joined = old.field in REFERENCE_FIELDS
        if (not source or source["status"] != "read" or source.get("sourceType") == "email_body"
                or not is_spreadsheet(source.get("filename") or "")
                or not source["text"].startswith("Workbook: ")
                or "\n" in old.snippet or "|" not in old.snippet
                or _source_contains_excerpt(source, old.snippet, joined_identifier=joined)):
            continue
        snippet_cells = [_excerpt_normal(part) for part in old.snippet.split("|")]
        if len(snippet_cells) < 2 or any(not part for part in snippet_cells):
            continue
        if old.source_id not in parsed_rows:
            rows = []
            for line in source["text"].splitlines():
                if not line or line.startswith(_SPREADSHEET_HEADER_PREFIXES):
                    continue
                raw_cells = _SPREADSHEET_CELL_SPLIT.split(line)
                parsed = []
                for raw in raw_cells:
                    match = _SPREADSHEET_CELL_PREFIX.match(raw)
                    if not match:
                        parsed = []
                        break
                    parsed.append((raw, _excerpt_normal(raw), _excerpt_normal(match["value"])))
                if len(parsed) >= 2:
                    rows.append(parsed)
            parsed_rows[old.source_id] = rows
        matches = []
        width = len(snippet_cells)
        for row in parsed_rows[old.source_id]:
            if len(row) < width:
                continue
            for start in range(len(row) - width + 1):
                window = row[start:start + width]
                if all(part in (raw_norm, value_norm)
                       for part, (_, raw_norm, value_norm) in zip(snippet_cells, window)):
                    matches.append(" | ".join(raw for raw, _, _ in window))
        if len(matches) != 1 or len(matches[0]) > 4000:
            continue
        new = old.model_copy(update={"snippet": matches[0]})
        after = new.model_dump()
        if (not _source_contains_excerpt(source, new.snippet, joined_identifier=joined)
                or not _value_supported(after)):
            continue
        result.specification_evidence[index] = new
        result._evidence_repairs.append({
            "reason": "Verified literal spreadsheet-cell citation repair",
            "before": old.model_dump(), "after": after,
            "contentSha256": source["contentSha256"],
        })


def _list_text_positions(text):
    """Normalize only list presentation, retaining offsets into the literal source."""
    omitted = set()
    for match in re.finditer(r"(?m)^[ \t]*[*•][ \t]+|(?<=[a-zA-Z)])\.(?=\s|$)", text):
        omitted.update(range(match.start(), match.end()))
    chars, positions = [], []
    for index, char in enumerate(text):
        if index in omitted:
            continue
        if char.isspace():
            if not chars or chars[-1] == " ":
                continue
            char = " "
        for normalized in char.casefold():
            chars.append(normalized)
            positions.append(index)
    if chars and chars[-1] == " ":
        chars.pop()
        positions.pop()
    return "".join(chars), positions


def repair_note_list_formatting(result, manifest):
    """Recover a unique contiguous list passage without discarding any note words.

    Outlook bullet prefixes and model-added sentence stops can prevent a literal
    match. Restore the full source span, not a shortened model paraphrase. URLs,
    signed numbers, negations, scope and category remain unchanged.
    """
    issues = request_note_diagnostics(extraction_payload(result, manifest))
    sources = {s["sourceId"]: s for s in manifest}
    normalized_sources = {}
    for index, old in enumerate(result.specification_request_notes):
        source = sources.get(old.source_id)
        if (issues.get(index) != "Request note has an unverified source/excerpt"
                or old.category == "source_link" or re.search(r"https?://", old.snippet, re.IGNORECASE)
                or not source or source["status"] != "read"):
            continue
        if old.source_id not in normalized_sources:
            normalized_sources[old.source_id] = _list_text_positions(source["text"])
        normalized, positions = normalized_sources[old.source_id]
        key, _ = _list_text_positions(old.snippet)
        if not key:
            continue
        matches = list(re.finditer(r"(?<!\w)" + re.escape(key) + r"(?!\w)", normalized))
        if len(matches) != 1:
            continue
        match = matches[0]
        snippet = source["text"][positions[match.start()]:positions[match.end() - 1] + 1]
        if len(snippet) > 2000 or not re.search(r"(?m)^[ \t]*[*•][ \t]+", snippet):
            continue
        new = old.model_copy(update={"snippet": snippet})
        payload = {**extraction_payload(result, manifest), "specificationRequestNotes": [new.model_dump()]}
        if request_note_diagnostics(payload):
            continue
        result.specification_request_notes[index] = new
        result._evidence_repairs.append({"reason": "Verified contiguous list-formatting repair",
            "before": old.model_dump(), "after": new.model_dump(),
            "contentSha256": source["contentSha256"]})


def _prose_dash_positions(text):
    return {
        match.start(2) for match in re.finditer(
            r"(?<!\w)([A-Za-z]{2,})\s+([-\u2013\u2014])\s+(?=([A-Za-z]{2,})(?!\w))", text)
        if not (match[1].isupper() and match[3].isupper())
    }


def repair_note_prose_dashes(result, manifest):
    """Restore one literal same-source passage after a prose dash substitution.

    Only spaced hyphen/en/em separators between prose words are interchangeable.
    Numeric signs/ranges, identifiers, URLs and all other punctuation stay literal.
    This repairs the quotation, never broadens the evidence validator's matching.
    """
    issues = request_note_diagnostics(extraction_payload(result, manifest))
    sources = {source["sourceId"]: source for source in manifest}
    repaired = False
    for index, old in enumerate(result.specification_request_notes):
        source = sources.get(old.source_id)
        if (issues.get(index) != "Request note has an unverified source/excerpt"
                or not source or source["status"] != "read" or old.category == "source_link"
                or re.search(r"\b(?:[a-z][a-z0-9+.-]*://|www\.|mailto:)", old.snippet, re.I)):
            continue
        quote = old.snippet.strip()
        dash_positions = _prose_dash_positions(quote)
        if not dash_positions:
            continue
        key = _normal("".join("-" if index in dash_positions else char for index, char in enumerate(quote)))
        parts = []
        for token in re.finditer(r"\s+|\S", quote):
            parts.append(r"\s+" if token[0].isspace() else
                         "([-\u2013\u2014])" if token.start() in dash_positions else re.escape(token[0]))
        boundary = r"[^\W_]"  # Match the verifier's whole-word boundaries.
        pattern = (rf"(?<!{boundary})" if re.match(boundary, quote[0]) else "") + "".join(parts)
        if re.match(boundary, quote[-1]):
            pattern += rf"(?!{boundary})"
        candidates = {}
        occurrences = 0
        ambiguous = False
        for text in literal_source_texts(source):
            matches = list(re.finditer(pattern, text, re.I))
            occurrences += len(matches)
            if len(matches) > 1 or ("imageTextRegions" in source and occurrences > 1):
                ambiguous = True
                break
            if matches:
                match = matches[0]
                snippet = match[0]
                source_dash_positions = _prose_dash_positions(snippet)
                matched_positions = {match.start(group) - match.start()
                                     for group in range(1, len(match.groups()) + 1)}
                if not matched_positions <= source_dash_positions:
                    continue  # Case-insensitive matching cannot turn source IDs into prose.
                source_key = _normal("".join("-" if index in matched_positions else char
                                             for index, char in enumerate(snippet)))
                if key != source_key:
                    continue  # Regex IGNORECASE must not introduce other Unicode letter substitutions.
                # Plain/HTML alternatives may repeat one email passage with
                # different whitespace. Different literal dash spellings remain
                # ambiguous, as do repeated passages within either alternative.
                candidates.setdefault(_normal(snippet), snippet)
        if ambiguous or len(candidates) != 1:
            continue
        snippet = next(iter(candidates.values()))
        if len(snippet) > 2000:
            continue
        new = old.model_copy(update={"snippet": snippet})
        if request_note_diagnostics({"sourceManifest": manifest,
                                     "specificationRequestNotes": [new.model_dump()]}):
            continue
        result.specification_request_notes[index] = new
        repaired = True
        result._evidence_repairs.append({
            "reason": "Verified same-source prose-dash repair",
            "before": old.model_dump(), "after": new.model_dump(),
            "contentSha256": source["contentSha256"],
        })
    if repaired:
        # A previously corrected quotation may already accompany the rejected
        # one. Remove only exact duplicates after restoring the literal text.
        result.specification_request_notes = list({
            note.model_dump_json(): note for note in result.specification_request_notes
        }.values())


def _same_value(old, new):
    if _excerpt_normal(old.value) == _excerpt_normal(new["value"]):
        return True
    if old.field in REFERENCE_FIELDS:
        # A typographic dash in a drawing reference is the standard '-'.
        return (_excerpt_normal(normalize_reference_dashes(old.value))
                == _excerpt_normal(normalize_reference_dashes(new["value"])))
    if old.field in U_VALUE_FIELDS:
        # Number-unit spacing only; the number and unit text must be identical.
        return (_excerpt_normal(normalize_unit_spacing(old.value))
                == _excerpt_normal(normalize_unit_spacing(new["value"])))
    if old.field == "Drawing Title":
        # Restore a possessive apostrophe that the model dropped from a name.
        # Keep every letter, number and other punctuation mark; this is not a
        # title alias, identifier rewrite or contraction/negation correction.
        possessive = lambda value: re.sub(r"\b([a-z]{3,})['\u2019]s\b", r"\1s", _excerpt_normal(value))
        return possessive(old.value) == possessive(new["value"])
    if old.field == "Scale":
        # Ratio notation only (1/50 = 1:50); the ordered terms must be identical.
        return scale_ratio(old.value) is not None and scale_ratio(old.value) == scale_ratio(new["value"])
    if old.field not in {"Membrane", "VCL", "Tapered Insulation"}:
        return False
    # Only material-list separators may differ. Keep identifiers, ratios, units
    # and signed numeric facts intact; punctuation is significant elsewhere.
    tokens = lambda value: re.findall(r"\w+(?:[./:]\w+)*", value.casefold())
    numbers = lambda value: re.findall(r"(?<!\w)[+-]?\s*\d+(?:[.,]\d+)?", value)
    return tokens(old.value) == tokens(new["value"]) and numbers(old.value) == numbers(new["value"])


def _repair_source_allowed(old_id, new_id, snippet, manifest):
    if old_id == new_id:
        return True
    # A unique passage within the same email can repair a wrong attachment
    # ordinal. Never cross emails or choose by filename.
    parent = old_id.split(":attachment:", 1)[0]
    if ":attachment:" not in old_id or not new_id.startswith(parent + ":attachment:"):
        return False
    matches = [s for s in manifest if s["sourceId"].startswith(parent + ":attachment:")
               and s["status"] == "read" and _contains_excerpt(snippet, s["text"])]
    return len(matches) == 1 and matches[0]["sourceId"] == new_id


def _note_text_key(note):
    if note.category == "source_link":
        # URL paths and queries can be case-sensitive.
        return re.sub(r"\s+", " ", note.snippet).strip()
    text = _excerpt_normal(note.snippet)
    # Permit a model-added label colon only. Keep all words (including
    # negations), numbers, signs, ratios and sentence boundaries.
    return re.sub(r"(?<=[a-z]):(?=\s)", "", text)


def _note_scope_matches(old, new, sources):
    if _normal(old.scope) == _normal(new.scope):
        return True
    source = sources.get(old.source_id)
    # Recovery may remove an invented optional scope, never replace a verified
    # roof or move its constraint to another source. The full excerpt survives.
    return (new.scope is None and old.scope and old.source_id == new.source_id
            and source and source["status"] == "read"
            and _contains_excerpt(old.snippet, source["text"])
            and not _contains_excerpt(old.scope, source["text"]))


def _same_parsed_timestamp(first, second):
    try:
        if any(not re.search(r"\b(?:19|20)\d{2}\b", value) for value in (first, second)):
            return False
        return _parse_message_date(first).replace(tzinfo=None) == _parse_message_date(second).replace(tzinfo=None)
    except (ValueError, OverflowError):
        return False


def _date_repair_allowed(old, new, sources):
    if _normal(old.message_date) == _normal(new["message_date"]):
        return True
    source = sources.get(old.source_id)
    if (not old.message_date or not new["message_date"] or old.source_id != new["source_id"]
            or not source
            or _source_contains_excerpt(source, old.message_date)):
        return False
    if not _same_parsed_timestamp(old.message_date, new["message_date"]):
        return False
    if source["sourceType"] == "attachment":
        message = attachment_message(source, sources)
        if not source.get("contentId") and old.request_role != "forwarded_request":
            parent = parent_email(source, sources)
            if parent and source.get("observedAt") == parent.get("observedAt"):
                message = next((m for m in source_email_messages(parent) if m["messageIndex"] == 0), None)
        return (message is not None and _normal(message["sentDate"]) == _normal(new["message_date"])
                and _source_contains_excerpt(source, new["snippet"])
                and old.request_role in {message["requestRole"], "document"})
    if source["sourceType"] != "email_body":
        return False
    matches = {(m["sender"], m["sentAt"], m["messageIndex"]) for m in source_email_messages(source)
               if _normal(m["sentDate"]) == _normal(new["message_date"])
               and _contains_excerpt(new["snippet"], m["text"])
               and old.request_role == m["requestRole"]}
    return len(matches) == 1


def repair_message_dates(result, manifest):
    """Restore a uniquely verified literal header, never guess a fact's date."""
    sources = {s["sourceId"]: s for s in manifest}
    for index, old in enumerate(result.specification_evidence):
        source = sources.get(old.source_id)
        if not old.message_date or not source or source["status"] != "read":
            continue
        parent = source if source["sourceType"] == "email_body" else parent_email(source, sources)
        if not parent:
            continue
        if source["sourceType"] == "email_body":
            # A model can attach a quoted passage to the outer reply's literal
            # date or mislabel which message it came from. Only a unique
            # message containing the quote can correct that attribution.
            messages = source_email_messages(source, include_plain=True)
            old_messages = [m for m in messages if _normal(m["sentDate"]) == _normal(old.message_date)]
            matching = {(m["sender"], m["sentAt"], m["messageIndex"], m["requestRole"]): m
                        for m in messages if _contains_excerpt(old.snippet, m["text"])}
            if old.field not in {"Company", "Contact", "Date Received"} and old_messages and len(matching) == 1:
                message = next(iter(matching.values()))
                wrong_date = not any(_contains_excerpt(old.snippet, m["text"]) for m in old_messages)
                wrong_role = (old.request_role in {"direct_request", "forwarded_request"}
                              and old.request_role != message["requestRole"]
                              and _normal(old.message_date) == _normal(message["sentDate"]))
                if message["sender"] and message["sentAt"] and (wrong_date or wrong_role):
                    new = old.model_copy(update={"message_date": message["sentDate"],
                                                 "request_role": message["requestRole"]})
                    result.specification_evidence[index] = new
                    result._evidence_repairs.append({"reason": "Verified unique containing-message citation repair",
                        "before": old.model_dump(), "after": new.model_dump(),
                        "contentSha256": source["contentSha256"],
                        **({"emailHtmlSha256": source["emailHtmlSha256"]} if source.get("emailHtmlSha256") else {})})
                    continue
        elif source["sourceType"] == "attachment" and source.get("contentId"):
            # Mirror the email-body unique containing-message repair for an inline
            # image uniquely owned by one message via its Content-ID. Never repair
            # client identity, reused CIDs, or an invented time absent from parent.
            message = attachment_message(source, sources)
            messages = source_email_messages(parent, include_plain=True)
            old_messages = [m for m in messages if _normal(m["sentDate"]) == _normal(old.message_date)]
            if (old.field not in {"Company", "Contact", "Date Received"}
                    and message and message["sender"] and message["sentAt"]
                    and _source_contains_excerpt(source, old.snippet)
                    and not _source_contains_excerpt(source, old.message_date)):
                same_time = _same_parsed_timestamp(old.message_date, message["sentDate"])
                wrong_date = (bool(old_messages) or same_time) and _normal(old.message_date) != _normal(message["sentDate"])
                wrong_role = (old.request_role in {"direct_request", "forwarded_request"}
                              and old.request_role != message["requestRole"]
                              and (_normal(old.message_date) == _normal(message["sentDate"]) or same_time))
                if wrong_date or wrong_role:
                    new = old.model_copy(update={
                        "message_date": message["sentDate"],
                        "request_role": (old.request_role if old.request_role == "document" and not wrong_role
                                         else message["requestRole"]),
                    })
                    result.specification_evidence[index] = new
                    result._evidence_repairs.append({
                        "reason": "Verified unique containing-message image citation repair",
                        "before": old.model_dump(), "after": new.model_dump(),
                        "contentSha256": source["contentSha256"],
                        "parentEmailContentSha256": parent["contentSha256"],
                    })
                    continue
        replacements = {}
        for message in source_email_messages(parent):
            if _normal(message["sentDate"]) == _normal(old.message_date):
                continue
            proposed = old.model_copy(update={"message_date": message["sentDate"]})
            if _date_repair_allowed(old, proposed.model_dump(), sources):
                replacements[message["sentDate"]] = proposed
        if len(replacements) == 1:
            new = next(iter(replacements.values()))
            result.specification_evidence[index] = new
            result._evidence_repairs.append({"reason": "Verified literal message-date formatting repair",
                "before": old.model_dump(), "after": new.model_dump(),
                "contentSha256": source["contentSha256"], "parentEmailContentSha256": parent["contentSha256"]})


def _issuer_repair_allowed(old, new):
    if _normal(old.issuer) == _normal(new["issuer"]):
        return True
    if old.field != "Drawing Reference":
        # Issuer is verified only for Drawing Reference. Recovery may clear a
        # non-reference issuer, or replace an absent/unquoted issuer with one
        # quoted verbatim in the verified excerpt.
        if new["issuer"] is None:
            return True
        return ((not old.issuer or not _contains_excerpt(old.issuer, new["snippet"]))
                and _contains_excerpt(new["issuer"], new["snippet"]))
    # A structurally valid two-letter reference may retain its exact value while the
    # recovery removes an unquoted issuer or quotes the literal source branding.
    # Bare/D.S references need a verified TP issuer or Monday CRM confirmation.
    return (old.field == "Drawing Reference" and old.issuer
            and tp_reference_revision(old.value) is not None
            and not _contains_excerpt(old.issuer, old.snippet)
            and not (old.issuer == "TaperedPlus" and re.search(r"Tapered\s*Plus", old.snippet, re.IGNORECASE))
            and (new["issuer"] is None or _contains_excerpt(new["issuer"], new["snippet"])))


def _external_reference_context_proof(old, new, sources):
    """Demote only a literal external drawing, with separate authorship proof.

    A model's new role or a client/company name in a title block cannot establish
    authorship. Keep the original citation and chronology, and require an explicit
    ownership or authorship statement in the same immutable attachment.
    """
    if (old.field != "Drawing Reference" or new.field != old.field
            or old.role != "requested" or new.role != "baseline"
            or old.source_id != new.source_id
            or any(_normal(getattr(old, key)) != _normal(getattr(new, key))
                   for key in ("scope", "request_role", "message_date", "issuer"))
            or old.supersedes != new.supersedes
            or not new.issuer or re.fullmatch(r"Tapered\s*Plus", new.issuer.strip(), re.IGNORECASE)
            or not _same_value(old, new.model_dump())
            or tp_reference_revision(old.value, confirmed_crm=True) is not None):
        return None
    source = sources.get(old.source_id)
    if (not source or source["status"] != "read" or source["sourceType"] != "attachment"
            or not _contains_reference(old.value, old.snippet) or not _contains_reference(new.value, new.snippet)):
        return None
    # External identifiers must occur whole; never assemble them using the
    # reference_parts rules reserved for TP-style drawing/revision identities.
    issuer = r"\s+".join(re.escape(word) for word in new.issuer.split())
    authorship = re.compile(
        r"(?P<relationship>\b(?:drawing|design|document|plan)\b[^\n]{0,200}?\b"
        r"(?:property\s+of|(?:issued|prepared|produced|drawn|authored)\s+by))\s+"
        + issuer + r"(?!\w)", re.IGNORECASE,
    )
    for text in literal_source_texts(source):
        if not (_contains_excerpt(old.snippet, text) and _contains_excerpt(new.snippet, text)):
            continue
        for proof in authorship.finditer(text):
            line_start = text.rfind("\n", 0, proof.start()) + 1
            statement = text[max(line_start, proof.start() - 200):proof.start()] + proof["relationship"]
            if re.search(r"\b(?:not|no|never|neither|nor|without)\b|n['\u2019]t\b", statement, re.IGNORECASE):
                continue
            # Keep ownership and identifier in one bounded title-block passage,
            # rather than borrowing a different sheet's company statement.
            passage = text[max(0, proof.start() - 2000):proof.end() + 2000]
            if _contains_reference(new.value, passage):
                return proof.group()
    return None


def _merge_request_notes(initial, recovery, manifest):
    repair_note_list_formatting(initial, manifest)
    repair_note_list_formatting(recovery, manifest)
    repair_note_prose_dashes(initial, manifest)
    repair_note_prose_dashes(recovery, manifest)
    initial._evidence_repairs.extend(r for r in recovery._evidence_repairs if r not in initial._evidence_repairs)
    before = request_note_diagnostics(extraction_payload(initial, manifest))
    after = request_note_diagnostics(extraction_payload(recovery, manifest))
    sources = {s["sourceId"]: s for s in manifest}
    retained = []
    for index, old in enumerate(initial.specification_request_notes):
        replacements = {new.model_dump_json(): new
            for new_index, new in enumerate(recovery.specification_request_notes)
            if index in before and new_index not in after
            and old.category == new.category and _note_scope_matches(old, new, sources)
            and _note_text_key(old) == _note_text_key(new)
            and _repair_source_allowed(old.source_id, new.source_id, new.snippet, manifest)}
        if len(replacements) == 1:
            new = next(iter(replacements.values()))
            initial._evidence_repairs.append({
                "reason": "Verified request-note citation/formatting repair",
                "before": old.model_dump(), "after": new.model_dump(),
                "contentSha256": sources[new.source_id]["contentSha256"],
            })
        else:
            retained.append(old)
    notes = {n.model_dump_json(): n for n in (*retained, *recovery.specification_request_notes)}
    initial.specification_request_notes = list(notes.values())
    resolve_request_notes(extraction_payload(initial, manifest))


def merge_recovery(initial, recovery, manifest):
    repair_image_company_citations(initial, manifest)
    repair_image_company_citations(recovery, manifest)
    # Baseline identities need the same citation/issuer repairs as requested
    # identities; this does not promote historical technical specifications.
    before, _ = evidence_diagnostics(initial, manifest, include_baseline_references=True)
    after, _ = evidence_diagnostics(recovery, manifest, include_baseline_references=True)
    sources = {s["sourceId"]: s for s in manifest}
    retained = []
    for old in initial.specification_evidence:
        failed = any(e["status"] == "unverified" and e["snippet"] == old.snippet
                     and e["source_id"] == old.source_id and e["value"] == old.value
                     for e in before[old.field].get("rejectedCandidates", []))
        replacements = []
        external_replacements = {}
        if failed:
            for new in recovery.specification_evidence:
                proof = _external_reference_context_proof(old, new, sources)
                if proof:
                    external_replacements[new.model_dump_json()] = (new, proof)
            for new in after[old.field].get("candidates", []):
                if any(_normal(getattr(old, k)) != _normal(new[k]) for k in
                       ("scope", "role", "request_role")):
                    continue
                if not _date_repair_allowed(old, new, sources) or not _issuer_repair_allowed(old, new):
                    continue
                if not _same_value(old, new):
                    continue
                if not _repair_source_allowed(old.source_id, new["source_id"], new["snippet"], manifest):
                    continue
                replacements.append(new)
        if len(external_replacements) == 1 and not replacements:
            new, proof = next(iter(external_replacements.values()))
            initial._evidence_repairs.append({
                "reason": "Verified external drawing reference is context",
                "before": old.model_dump(), "after": new.model_dump(),
                "issuerProof": proof, "contentSha256": sources[new.source_id]["contentSha256"],
            })
        elif len(replacements) == 1 and not external_replacements:
            new = replacements[0]
            parent = parent_email(sources[new["source_id"]], sources)
            initial._evidence_repairs.append({"reason": "Verified citation/formatting repair",
                "before": old.model_dump(), "after": new,
                "contentSha256": sources[new["source_id"]]["contentSha256"],
                **({"parentEmailContentSha256": parent["contentSha256"]} if parent else {})})
        else:
            retained.append(old)
    unique = {e.model_dump_json(): e for e in (*retained, *recovery.specification_evidence)}
    initial.specification_evidence = list(unique.values())
    repair_literal_u_value_citations(initial, manifest)
    verified, _ = evidence_diagnostics(initial, manifest)
    # A populated scalar without an applicable citation can never be published.
    # Withdraw it when a literal, verified non-request candidate identifies that
    # exact fact (e.g. achieved U-value, existing drawing), even if recovery restated it.
    # Applicable candidates are requested facts and described existing Decking; an
    # existing deck excluded as unadopted attached context does not support the scalar.
    for name in type(initial).model_fields:
        if name.startswith("specification_"):
            continue
        value = getattr(initial, name)
        if missing(value):
            continue
        label = next((canonical_label(k) for k in recovery.as_canonical_parameters()
                      if k.lower().replace("-", "_").replace(" ", "_") == name), None)
        if label not in verified or any(
                _normal(_comparable_value(label, value)) == _normal(_comparable_value(label, e["value"]))
                for e in verified[label].get("candidates", [])):
            continue
        # Client identity cited only from another message than the selected client
        # request names someone else, so it is withdrawn like a non-request fact.
        # Technical facts from unadopted context still fail for a fresh response.
        excluded = (verified[label].get("excludedCandidates", []) if label in {"Company", "Contact"}
                    else [])
        for evidence in initial.specification_evidence:
            source = sources.get(evidence.source_id)
            claim = evidence.model_dump()
            exclusion = next((e["reason"] for e in excluded
                              if {k: v for k, v in e.items() if k != "reason"} == claim), None)
            if (evidence.field == label and (evidence.role in {"achieved", "baseline", "withdrawn", "lookup"}
                                             or exclusion is not None)
                    and _normal(_comparable_value(label, value)) == _normal(_comparable_value(label, evidence.value))
                    and source and source["status"] == "read"
                    and (_source_contains_excerpt(source, evidence.snippet) if exclusion is not None
                         else _contains_excerpt(evidence.snippet, source["text"]))
                    and _value_supported(claim)):
                setattr(initial, name, None)
                initial._evidence_repairs.append({"reason": "Verified fact is not a current request",
                    "field": label, "before": value, "after": None, "evidence": claim,
                    **({"exclusionReason": exclusion} if exclusion is not None else {}),
                    "contentSha256": source["contentSha256"]})
                break
    _merge_request_notes(initial, recovery, manifest)
