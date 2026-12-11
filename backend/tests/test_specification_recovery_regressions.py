"""Offline regressions for Render evidence failures; no source facts are invented."""

from types import SimpleNamespace

import pytest

from backend.app.config import settings
from backend.app.services.legacy_enquiry.llm import LegacyGeminiClient, _unresolved_fields
from backend.app.services.legacy_enquiry.parameter_extraction import extract_parameters
from backend.app.services.performance_specification_evidence import (
    UNCONFIRMED_REFERENCE, VALUE_CONFLICT, WITHHELD_EVIDENCE, request_note_diagnostics,
    resolve_baseline_drawing_identity, resolve_email_evidence, resolve_request_notes,
)
from backend.app.services.specification_recovery import (
    extraction_payload, repair_literal_scale_citations, repair_literal_u_value_citations,
    repair_message_dates, repair_note_list_formatting, repair_spreadsheet_cell_citations,
    repair_template_markers,
)
from backend.app.services.specification_references import recommend_drawing_candidates
from backend.app.services.specification_review_sources import WITHHELD_REQUEST_NOTE_CODE, _withheld_note_issues
from backend.app.services.specification_semantics import (
    SpecificationEvidence, drawing_reference_key, scale_ratio, tp_reference_revision,
)
from backend.tests.test_specification_evidence import SENT, candidate, extraction, source
from backend.tests.test_nested_email_evidence import candidate as attached_candidate, request_sources
from backend.tests.test_specification_publication_hardening import extract_twice, parameters


def note(snippet, **overrides):
    return {"source_id": "asset:1:attachment:0", "snippet": snippet,
            "scope": None, "category": "constraint", **overrides}


@pytest.mark.parametrize("explicit_parts", [False, True])
@pytest.mark.parametrize("number", ["AX 16670_26.12", "TP16670_26.12", "D.S - 16670_26.12"])
def test_revision_from_separate_title_block_cells_survives_extraction(explicit_parts, number):
    text = f"DWG No: {number}\nREV: B"
    evidence = candidate("Revision", "26.12 - B", text,
                         reference_parts=[number, "B"] if explicit_parts else [])
    initial = parameters(revision="26.12 - B", specification_evidence=[evidence])
    manifest = [source("asset:1:attachment:0", text)]
    result = extract_twice(initial, initial, manifest)
    raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw["Revision"] == "26.12 - B" and not issues


@pytest.mark.parametrize("snippet,value", [
    ("DWG No: AX 16670_26.12 REV: B", "26.12 - C"),
    ("DWG No: AX 16670_26.12 REV: B", "26.13 - B"),
    ("DWG No: AX 16670_26.12 REV: B REV: C", "26.12 - B"),
    ("DWG No: AX 16670_26.12 Other: AX 16671_26.13 REV: B", "26.12 - B"),
    ("DWG No: AX 16670_26.12 Date: B", "26.12 - B"),
    ("DWG No: AX 16670_26.12.3 REV: B", "26.12 - B"),
    ("DWG No: AX 16670_26.12.3", "26.12"),
])
def test_composite_revision_rejects_changed_or_ambiguous_parts(snippet, value):
    data = extraction([source("asset:1:attachment:0", snippet)], [candidate("Revision", value, snippet)])
    assert "Revision" in resolve_email_evidence(data)[2]


def test_composite_revision_cannot_splice_two_source_passages():
    text = "DWG No: AX 16670_26.12\nOther roof details\nREV: B"
    evidence = candidate("Revision", "26.12 - B", "DWG No: AX 16670_26.12 REV: B")
    assert "Revision" in resolve_email_evidence(extraction([source("asset:1:attachment:0", text)], [evidence]))[2]


def test_title_block_number_can_end_with_sentence_punctuation():
    text = "Drawing: AX 16670_26.12. Revision: B."
    data = extraction([source("asset:1:attachment:0", text)], [candidate("Revision", "26.12 - B", text)])
    assert resolve_email_evidence(data)[0]["Revision"] == "26.12 - B"


def test_corrected_request_note_replaces_only_invalid_version_and_is_audited():
    text = "Maximum height 150 mm. Exclude the pink roof."
    initial = parameters(specification_request_notes=[note("Maximum height: 150 mm."), note("Exclude the pink roof.")])
    recovery = parameters(specification_request_notes=[note("Maximum height 150 mm.")])
    manifest = [source("asset:1:attachment:0", text)]
    result = extract_twice(initial, recovery, manifest)
    notes = resolve_request_notes(extraction_payload(result, manifest))
    assert {n["snippet"] for n in notes} == {"Maximum height 150 mm.", "Exclude the pink roof."}
    repair, = result._evidence_repairs
    assert repair["before"]["snippet"] == "Maximum height: 150 mm."
    assert repair["after"]["snippet"] == "Maximum height 150 mm."
    assert repair["contentSha256"] == "abc"


@pytest.mark.parametrize("case", ["unique", "ambiguous", "cross_email"])
def test_request_note_wrong_attachment_repair_requires_unique_same_email_source(case):
    text = "Maximum height 150 mm."
    old_id = "asset:1:attachment:0"
    new_id = "asset:2:attachment:1" if case == "cross_email" else "asset:1:attachment:1"
    manifest = [source(old_id, "Signature"), source(new_id, text)]
    if case == "ambiguous":
        manifest.append(source("asset:1:attachment:2", text))
    initial = parameters(specification_request_notes=[note(text, source_id=old_id)])
    recovery = parameters(specification_request_notes=[note(text, source_id=new_id)])
    if case == "unique":
        result = extract_twice(initial, recovery, manifest)
        assert result.specification_request_notes[0].source_id == new_id
        assert result._evidence_repairs[0]["before"]["source_id"] == old_id
    else:
        with pytest.raises(ValueError, match="unverified source/excerpt"):
            extract_twice(initial, recovery, manifest)


@pytest.mark.parametrize("old,new,overrides", [
    ("Maximum height: 150 mm.", "Maximum height 160 mm.", {}),
    ("Do not include the pink roof.", "Do include the pink roof.", {}),
    ("Target: -0.13", "Target 0.13", {}),
    ("Target: 0.13", "Target 0.130", {}),
    ("Scale: 1:100", "Scale 1/100", {}),
    ("Maximum height: 150 mm.", "Maximum height 150 mm.", {"scope": "Roof B"}),
    ("Maximum height: 150 mm.", "Maximum height 150 mm.", {"category": "option"}),
    ("Maximum height: 150 mm.", "Maximum height 150 mm.", {"source_id": "asset:2:attachment:0"}),
])
def test_note_recovery_cannot_change_facts_scope_category_or_email(old, new, overrides):
    manifest = [source("asset:1:attachment:0", "Roof B\n" + new),
                source("asset:2:attachment:0", "Roof B\n" + new)]
    initial = parameters(specification_request_notes=[note(old)])
    recovery = parameters(specification_request_notes=[note(new, **overrides)])
    with pytest.raises(ValueError, match="unverified source/excerpt"):
        extract_twice(initial, recovery, manifest)


def test_recovery_cannot_silently_drop_an_invalid_note():
    initial = parameters(specification_request_notes=[note("Maximum height 150 mm.")])
    with pytest.raises(ValueError, match="note index 0"):
        extract_twice(initial, parameters(), [source("asset:1:attachment:0", "No height specified")])


def test_source_link_repair_preserves_url_punctuation():
    initial = parameters(specification_request_notes=[note("https://example.test/a?x=1", category="source_link")])
    recovery = parameters(specification_request_notes=[note("https://example.test/a?x=2", category="source_link")])
    with pytest.raises(ValueError, match="unverified source/excerpt"):
        extract_twice(initial, recovery, [source("asset:1:attachment:0", "https://example.test/a?x=2")])


def test_source_link_attachment_repair_cannot_change_path_case():
    old_id, new_id = "asset:1:attachment:0", "asset:1:attachment:1"
    initial = parameters(specification_request_notes=[note("https://example.test/A", category="source_link")])
    recovery = parameters(specification_request_notes=[note("https://example.test/a", category="source_link", source_id=new_id)])
    with pytest.raises(ValueError, match="unverified source/excerpt"):
        extract_twice(initial, recovery, [source(old_id, "Signature"), source(new_id, "https://example.test/a")])


def test_request_note_alone_triggers_the_single_recovery_pass():
    initial = parameters()
    for name in type(initial).model_fields:
        if not name.startswith("specification_"):
            setattr(initial, name, "Fact")
    initial.drawing_reference = "TP12345_26.01 - B"
    initial.revision = "26.01 - B"
    values = {key.replace("U-Value", "U Value"): value for key, value in initial.as_canonical_parameters().items()}
    values["Bauder Roof Num"] = initial.bauder_roof_num
    evidence = [candidate(label, values[label], f"{label}: {values[label]}", source_id="asset:1:body",
                          request_role="direct_request")
                for label in initial.specification_assessed_fields if label != "Incoming Information"]
    initial = parameters(**{**initial.model_dump(), "specification_evidence": evidence,
                           "specification_request_notes": [note("Maximum height: 150 mm.", source_id="asset:1:body")]})
    recovery = parameters(**{**initial.model_dump(),
                            "specification_request_notes": [note("Maximum height 150 mm.", source_id="asset:1:body")]})
    text = "\n".join(e["snippet"] for e in evidence) + "\nMaximum height 150 mm."
    manifest = [source("asset:1:body", text, "email_body")]
    assert not resolve_email_evidence(extraction_payload(initial, manifest))[2]
    replies = iter([initial.model_dump(), recovery.model_dump()])
    calls = []
    def generate(model, prompt, config):
        calls.append(prompt)
        return SimpleNamespace(parsed=next(replies))
    result = LegacyGeminiClient("offline", generate_content=generate).extract_design_parameters_with_manifest(text, manifest)
    assert len(calls) == 2
    assert "Request-note diagnostics (zero-based indexes): {0:" in calls[1]
    assert resolve_request_notes(extraction_payload(result, manifest))


def test_missing_page_size_evidence_can_be_recovered_from_literal_title_block():
    text = "SCALE 1:100 @ A1"
    initial = parameters(page_size="A1")
    recovery = parameters(page_size="A1", specification_evidence=[candidate("Page Size", "A1", text)])
    result = extract_twice(initial, recovery, [source("asset:1:attachment:0", text)])
    assert result.page_size == "A1"


@pytest.mark.parametrize("absent", [None, "Not Provided"])
def test_page_size_lookup_can_be_cleared_only_with_verified_nonrequest_evidence(absent):
    text = "Unselected paper size option: A1"
    initial = parameters(page_size="A1")
    recovery = parameters(page_size=absent, specification_evidence=[candidate("Page Size", "A1", text, role="lookup")])
    result = extract_twice(initial, recovery, [source("asset:1:attachment:0", text)])
    assert result.page_size is None and result._evidence_repairs[0]["field"] == "Page Size"


def test_unsupported_page_size_still_blocks_and_logs_only_safe_role_counts():
    text = "Private client title block with no page size"
    initial = parameters(page_size="A1", specification_evidence=[candidate("Page Size", "A1", text, role="other")])
    manifest = [source("asset:1:attachment:0", text)]
    manifest[0]["pdfPageSizes"] = ["A1"]
    with pytest.raises(ValueError, match="Populated extraction has no verified applicable evidence") as error:
        extract_twice(initial, initial, manifest)
    assert "evidence_roles={'Page Size': {'other': 1}}" in str(error.value)
    assert text not in str(error.value) and "A1" not in str(error.value)


def test_note_recovery_does_not_bypass_combined_array_limit():
    notes = [note(f"Constraint {index}.") for index in range(65)]
    text = "\n".join(n["snippet"] for n in notes)
    with pytest.raises(ValueError, match="at most 64"):
        extract_twice(parameters(specification_request_notes=notes[:64]),
                      parameters(specification_request_notes=notes[64:]),
                      [source("asset:1:attachment:0", text)])


def test_literal_forwarded_header_replaces_reformatted_date_without_changing_fact():
    header = "Thursday, October 15, 2026 10:55 AM"
    text = ("From: Requester\nDate: Fri, 30 Oct 2026 11:32:17 +0000\n\nPlease revise.\n"
            f"From: Earlier requester\nSent: {header}\nSubject: Original request\n\nMinimum U-value 0.35")
    evidence = candidate("Target Min U Value", "0.35", "Minimum U-value 0.35", source_id="asset:1:body",
                         request_role="forwarded_request", message_date="Thu, 15 Oct 2026 10:55:00 +0000")
    manifest = [source("asset:1:body", text, "email_body")]
    result = extract_twice(parameters(target_min_u_value="0.35", specification_evidence=[evidence]),
                          parameters(target_min_u_value="0.35", specification_evidence=[{**evidence, "message_date": header}]), manifest)
    raw, provenance, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert not issues and raw["Target Min U Value"] == "0.35"
    assert provenance["Target Min U Value"]["selected"]["observedAt"] == "2026-10-15T09:55:00+00:00"
    assert result._evidence_repairs[0]["after"]["message_date"] == header


def _minimum_u_value_case(case):
    header = "15 October 2026 10:55"
    text = ("From: Requester\nDate: Fri, 30 Oct 2026 11:32:17 +0000\n\nPlease revise.\n"
            f"From: Earlier requester\nSent: {header}\nSubject: Request\n\nMinimum U-value 0.35")
    if case == "unrelated_message":
        text = text.replace("Minimum U-value", "From: Different requester\nSent: 14 October 2026 10:55\n\nMinimum U-value")
    elif case == "body_date":
        text = text.replace(f"Sent: {header}\n", "").replace("Minimum U-value", f"Body starts here.\nDate: {header}\nMinimum U-value")
    elif case == "duplicate":
        text += f"\nFrom: Duplicate requester\nSent: {header}\n\nMinimum U-value 0.35"
    old_date = "2026-10-15T10:55:00Z"
    if case == "different_time":
        old_date = "2026-10-15T11:55:00Z"
    if case == "different_date":
        old_date = "2026-10-14T10:55:00Z"
    evidence = candidate("Target Min U Value", "0.35", "Minimum U-value 0.35", source_id="asset:1:body",
                         request_role="direct_request" if case == "role" else "forwarded_request", message_date=old_date)
    manifest = [source("asset:1:body", text, "email_body")]
    return lambda: extract_twice(
        parameters(target_min_u_value="0.35", specification_evidence=[evidence]),
        parameters(target_min_u_value="0.35", specification_evidence=[{**evidence, "message_date": header}]),
        manifest), manifest


@pytest.mark.parametrize("case", ["unrelated_message", "body_date", "role"])
def test_date_repair_cannot_move_fact_to_another_message_or_time(case):
    extract, _ = _minimum_u_value_case(case)
    with pytest.raises(ValueError, match="recovery unresolved"):
        extract()


@pytest.mark.parametrize("case", ["different_time", "different_date", "duplicate"])
def test_unverifiable_first_date_is_redundant_beside_the_verified_literal_header(case):
    # The recovered citation verifies the same single value at its literal header.
    # The first claimed date never moves that fact; it is retained as redundant.
    extract, manifest = _minimum_u_value_case(case)
    raw, provenance, issues = resolve_email_evidence(extraction_payload(extract(), manifest))
    assert not issues and raw["Target Min U Value"] == "0.35"
    assert provenance["Target Min U Value"]["selected"]["observedAt"] == "2026-10-15T09:55:00+00:00"
    assert {e["status"] for e in provenance["Target Min U Value"]["rejectedCandidates"]} == {"redundant"}


def test_iso_message_date_preserves_month_and_day():
    text = "From: Requester\nDate: 2026-10-05T10:00:00Z\nCompany: Sample Ltd"
    evidence = candidate("Company", "Sample Ltd", "Company: Sample Ltd", source_id="asset:1:body",
                         request_role="direct_request", message_date="2026-10-05T10:00:00Z")
    _, provenance, issues = resolve_email_evidence(extraction([source("asset:1:body", text, "email_body")], [evidence]))
    assert not issues and provenance["Company"]["selected"]["observedAt"] == "2026-10-05T10:00:00+00:00"


def test_recovery_can_remove_only_an_unverified_optional_note_scope():
    text = "The pink area does not require a tapered scheme."
    initial = parameters(specification_request_notes=[note(text, scope="Block C&D")])
    recovered = parameters(specification_request_notes=[note(text)])
    result = extract_twice(initial, recovered, [source("asset:1:attachment:0", text)])
    assert len(result.specification_request_notes) == 1 and result.specification_request_notes[0].scope is None
    assert result._evidence_repairs[0]["before"]["scope"] == "Block C&D"
    # If that scope was in the source, the original note must survive.
    initial = parameters(specification_request_notes=[note(text, scope="Block C&D")])
    result = extract_twice(initial, recovered, [source("asset:1:attachment:0", "Block C&D: " + text)])
    assert any(n.scope == "Block C&D" for n in result.specification_request_notes)
    assert not result._evidence_repairs


@pytest.mark.parametrize("field,value", [("Drawing Reference", "AX14992_24.06 - E"), ("Revision", "24.06 - E")])
def test_contiguous_reference_can_have_redundant_reference_parts(field, value):
    text = "AX14992_24.06 - E- Sample project - Block EF"
    evidence = candidate(field, value, text, reference_parts=["AX14992_24.06", "E"])
    raw, _, issues = resolve_email_evidence(extraction([source("asset:1:attachment:0", text)], [evidence]))
    assert not issues and raw[field] == value


@pytest.mark.parametrize("parts", [["AX14992_24.06", "F"], ["AX14992_24.07", "E"], ["AX14992_24.06 - E", "F"]])
def test_redundant_reference_parts_cannot_change_literal_suffix(parts):
    text = "AX14992_24.06 - E- Sample project - Block EF"
    evidence = candidate("Revision", "24.06 - E", text, reference_parts=parts)
    assert "Revision" in resolve_email_evidence(extraction([source("asset:1:attachment:0", text)], [evidence]))[2]


@pytest.mark.parametrize("number,self_identifying", [("AX12345_26.01 - B", True), ("TP12345_26.01 - B", True),
                                                   ("12345_26.01 - B", False), ("D.S - 12345_26.01 - B", False)])
def test_only_self_identifying_reference_can_drop_unquoted_issuer(number, self_identifying):
    evidence = candidate("Drawing Reference", number, number, issuer="Invented Ltd")
    initial = parameters(drawing_reference=number, specification_evidence=[evidence])
    recovery = parameters(drawing_reference=number, specification_evidence=[{**evidence, "issuer": None}])
    manifest = [source("asset:1:attachment:0", number)]
    result = extract_twice(initial, recovery, manifest)
    if self_identifying:
        assert result._evidence_repairs[0]["after"]["issuer"] is None
    else:
        # A bare/D.S reference is neither confirmed nor blocked by a non-TP issuer:
        # no issuer repair is claimed, and Monday CRM decides at publication.
        assert not result._evidence_repairs
        issues = resolve_email_evidence(extraction_payload(result, manifest))[2]
        assert issues["Drawing Reference"] == UNCONFIRMED_REFERENCE


def test_company_recovery_cannot_expand_brand_to_unquoted_legal_name():
    evidence = candidate("Company", "Brand Ltd", "Brand", source_id="asset:1:body", request_role="direct_request")
    with pytest.raises(ValueError, match="Raw value is absent"):
        extract_twice(parameters(company="Brand Ltd", specification_evidence=[evidence]),
                      parameters(company="Brand", specification_evidence=[{**evidence, "value": "Brand"}]),
                      [source("asset:1:body", "Brand", "email_body")])


def test_flattened_note_restores_the_entire_contiguous_bullet_passage():
    text = "  *   Area around joint (Grid H/2C-4C)\r\n     *   Do not exceed 170 mm\r\n     *   Review 1 in 80 falls."
    old = "Area around joint (Grid H/2C-4C). Do not exceed 170 mm. Review 1 in 80 falls."
    initial = parameters(specification_request_notes=[note(old)])
    manifest = [source("asset:1:attachment:0", text)]
    repair_note_list_formatting(initial, manifest)
    restored, = initial.specification_request_notes
    # All original words and the middle constraint survive; the restored excerpt
    # is genuinely contiguous in the source, including the internal bullet markers.
    assert restored.snippet in text and "Do not exceed 170 mm" in restored.snippet
    assert restored.snippet.startswith("Area around joint") and "*" in restored.snippet
    assert initial._evidence_repairs[0]["before"]["snippet"] == old
    assert resolve_request_notes(extraction_payload(initial, manifest))


@pytest.mark.parametrize("text,old", [
    ("* Do not exceed 170 mm\n  * Review 1 in 80 falls", "Do exceed 170 mm. Review 1 in 80 falls"),
    ("* Target -0.13\n  * Review 1 in 80 falls", "Target 0.13. Review 1 in 80 falls"),
    ("* Target 0.13\n  * Review 1 in 80 falls", "Target 0.130. Review 1 in 80 falls"),
    ("* Maximum 170 mm\n  * Separate restriction\n  * Review 1 in 80 falls", "Maximum 170 mm. Review 1 in 80 falls"),
    ("* Maximum 170 mm\n ...\n * Review 1 in 80 falls", "Maximum 170 mm. Review 1 in 80 falls"),
    ("* Maximum 170 mm\n  * Review 1 in 80 falls\n* Maximum 170 mm\n  * Review 1 in 80 falls", "Maximum 170 mm. Review 1 in 80 falls"),
])
def test_list_formatting_repair_rejects_changed_facts_omitted_passages_and_duplicates(text, old):
    initial = parameters(specification_request_notes=[note(old)])
    manifest = [source("asset:1:attachment:0", text)]
    repair_note_list_formatting(initial, manifest)
    assert initial.specification_request_notes[0].snippet == old and not initial._evidence_repairs


def test_list_formatting_cannot_rewrite_source_link_punctuation():
    initial = parameters(specification_request_notes=[note("https://example.test/a. More", category="source_link")])
    repair_note_list_formatting(initial, [source("asset:1:attachment:0", "https://example.test/a\n * More")])
    assert not initial._evidence_repairs


@pytest.mark.parametrize("apostrophe", ["'", "\u2019"])
def test_drawing_title_recovery_can_restore_literal_possessive_apostrophe(apostrophe):
    title = f"St John{apostrophe}s School"
    text = "Project: " + title
    old = candidate("Drawing Title", "St Johns School", text)
    result = extract_twice(parameters(drawing_title=old["value"], specification_evidence=[old]),
                          parameters(drawing_title=title, specification_evidence=[{**old, "value": title}]),
                          [source("asset:1:attachment:0", text)])
    assert result._evidence_repairs[0]["after"]["value"] == title


@pytest.mark.parametrize("old,new", [("St Johns School", "St Johns Academy"),
                                      ("Plot A1s", "Plot A1's"), ("Cant build", "Can't build"),
                                      ("Site 12", "Site 13")])
def test_title_recovery_cannot_change_words_identifiers_negations_or_numbers(old, new):
    text = "Project: " + new
    evidence = candidate("Drawing Title", old, text)
    with pytest.raises(ValueError, match="recovery unresolved"):
        extract_twice(parameters(drawing_title=old, specification_evidence=[evidence]),
                      parameters(drawing_title=new, specification_evidence=[{**evidence, "value": new}]),
                      [source("asset:1:attachment:0", text)])


@pytest.mark.parametrize("value,ratio", [
    ("1:50", ("1", "50")), ("1/50", ("1", "50")), (" 1 / 50 ", ("1", "50")),
    ("1 to 50", ("1", "50")), ("50:1", ("50", "1")),
    ("1:50 @ A1", None), ("1to50", None), ("1.5:50", None), ("", None), (None, None),
])
def test_scale_ratio_reads_only_a_bare_ordered_ratio(value, ratio):
    assert scale_ratio(value) == ratio


@pytest.mark.parametrize("reverse", [False, True])
def test_verified_literal_scale_settles_a_reformatted_ratio_for_the_same_claim(reverse):
    # Render job 5af08583: a literal 1/50 and a CAD-style 1:50 cited the same title block.
    snippet = "scale: 1/50 @ A1"
    literal = candidate("Scale", "1/50", snippet)
    data = extraction([source(literal["source_id"], "Roof plan\n" + snippet)],
                      [{**literal, "value": "1:50"}, literal][::(-1 if reverse else 1)])
    raw, provenance, issues = resolve_email_evidence(data)
    assert raw["Scale"] == "1/50" and not issues
    assert provenance["Scale"]["rejectedCandidates"][0]["status"] == "repaired"


@pytest.mark.parametrize("change", [
    {"value": "50:1"}, {"value": "1:500"}, {"value": "1:50 @ A1"},
    {"scope": "Roof 5"}, {"source_id": "missing"},
])
def test_verified_literal_scale_does_not_hide_a_different_scale_claim(change):
    snippet = "scale: 1/50 @ A1"
    literal = candidate("Scale", "1/50", snippet)
    data = extraction([source(literal["source_id"], snippet)], [{**literal, "value": "1:50", **change}, literal])
    _, provenance, issues = resolve_email_evidence(data)
    assert "Scale" in issues
    assert provenance["Scale"]["rejectedCandidates"][0]["status"] == "unverified"


def test_scale_recovery_replaces_a_reformatted_ratio_with_its_literal_and_is_audited():
    snippet = "scale: 1/50 @ A1"
    manifest = [source("asset:1:attachment:0", snippet)]
    result = extract_twice(parameters(scale="1:50", specification_evidence=[candidate("Scale", "1:50", snippet)]),
                           parameters(scale="1/50", specification_evidence=[candidate("Scale", "1/50", snippet)]),
                           manifest)
    raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw["Scale"] == "1/50" and not issues
    assert [e.value for e in result.specification_evidence if e.field == "Scale"] == ["1/50"]
    repair, = result._evidence_repairs
    assert (repair["before"]["value"], repair["after"]["value"]) == ("1:50", "1/50")


@pytest.mark.parametrize("snippet", ["scale: 1/50 @A1", "**Scale @ A1:** `1/50`"])
def test_extraction_restores_literal_drawing_scale_without_model_recovery(snippet):
    manifest = [source("asset:1:attachment:0", snippet)]
    evidence = candidate("Scale", "1:50", snippet, scope="Roof 1")
    initial = parameters(scale="1:50", specification_evidence=[evidence])
    calls = []

    def generate(model, prompt, config):
        calls.append(prompt)
        return SimpleNamespace(parsed=initial.model_dump())

    result = LegacyGeminiClient("offline", generate_content=generate).extract_design_parameters_with_manifest(
        "Synthetic roof plan", manifest,
    )
    assert len(calls) == 1
    raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw["Scale"] == "1/50" and not issues
    repair, = result._evidence_repairs
    assert repair["after"] == {**repair["before"], "value": "1/50"}
    assert repair["contentSha256"] == manifest[0]["contentSha256"]


@pytest.mark.parametrize("snippet,source_text", [
    ("Fall: 1/50", "Fall: 1/50"),
    ("Scale: 1/50 @A1 and 1/100 @A3", "Scale: 1/50 @A1 and 1/100 @A3"),
    ("Scale @ A1: 1/50 @A3", "Scale @ A1: 1/50 @A3"),
    ("Scale: 50/1", "Scale: 50/1"),
    ("Scale: 1/500", "Scale: 1/500"),
    ("Scale: 1/50 @A1", "Scale: 1/100 @A1"),
])
def test_literal_scale_repair_leaves_unsupported_claims_for_evidence_recovery(snippet, source_text):
    initial = parameters(scale="1:50", specification_evidence=[candidate("Scale", "1:50", snippet)])
    manifest = [source("asset:1:attachment:0", source_text)]
    repair_literal_scale_citations(initial, manifest)
    assert initial.specification_evidence[0].value == "1:50"
    assert not initial._evidence_repairs
    assert "Scale" in resolve_email_evidence(extraction_payload(initial, manifest))[2]


@pytest.mark.parametrize("recovered", ["50/1", "1/500"])
def test_scale_recovery_cannot_change_the_ratio(recovered):
    text = f"scale: {recovered} @ A1"
    with pytest.raises(ValueError, match="recovery unresolved"):
        extract_twice(parameters(scale="1:50", specification_evidence=[candidate("Scale", "1:50", text)]),
                      parameters(scale=recovered, specification_evidence=[candidate("Scale", recovered, text)]),
                      [source("asset:1:attachment:0", text)])


def kent_drawing_titles():
    """Render job 18700b4f: two roof titles, repeated by a later forwarded email."""
    first, second = "asset:288731044", "asset:288785101"
    sources = [source(f"{first}:body", "From: Sales\nDate: Tue, 27 Oct 2026 14:43:13 +0000\n\nForwarded enquiry",
                      "email_body")]
    evidence = []
    for index, roof in enumerate(("Darwin College", "Registry Roof")):
        title, postcode = "University of Kent, " + roof, ("CT2 7NY", "CT2 7NZ")[index]
        plan = source(f"{first}:attachment:{index + 2}", f"Roof Plan \u2013 {title}, {postcode}")
        outlet = source(f"{second}:attachment:{index}", f"University of Kent\n27/10/26\nOutlet Plan\n{roof}")
        document = candidate("Drawing Title", title, plan["text"], source_id=plan["sourceId"], scope=roof)
        evidence += [
            document,
            # Neither the forwarded date nor the comma-joined title-block lines verify.
            {**document, "request_role": "forwarded_request", "message_date": "27 October 2026 14:38"},
            {**document, "source_id": outlet["sourceId"], "snippet": outlet["text"]},
        ]
        sources += [plan, outlet]
    return sources, evidence


def test_unverified_duplicates_of_an_undated_verified_title_are_redundant():
    sources, evidence = kent_drawing_titles()
    raw, provenance, issues = resolve_email_evidence(extraction(sources, evidence))
    assert raw["Drawing Title"] is None and issues == {"Drawing Title": VALUE_CONFLICT}
    rejected = provenance["Drawing Title"]["rejectedCandidates"]
    assert sorted(e["reason"] for e in rejected) == 2 * ["Candidate request timestamp could not be verified"] + 2 * [
        "Raw value is absent from the supporting excerpt"]
    assert {e["status"] for e in rejected} == {"redundant"}
    raw, _, issues = resolve_email_evidence(extraction(sources, evidence), ["Darwin College"])
    assert raw["Drawing Title"] == "University of Kent, Darwin College" and not issues


DUPLICATE_PLAN = "Roof Plan \u2013 Example Campus, North Roof"
DUPLICATE_OUTLET = "Example Campus\n27/10/26\nOutlet Plan\nNorth Roof"


@pytest.mark.parametrize("verified_change,duplicate_change,outlet_text", [
    ({}, {"value": "Example Campus, South Roof"}, DUPLICATE_OUTLET),
    ({}, {"scope": "South Roof"}, DUPLICATE_OUTLET),
    ({}, {"issuer": "Architect"}, DUPLICATE_OUTLET),
    ({}, {}, "North Roof\nOutlet Plan\nExample Campus"),  # Words out of order.
    ({}, {}, "Example Campus\nOutlet Plan"),  # A value word is absent.
    ({}, {"snippet": "Unlisted excerpt"}, DUPLICATE_OUTLET),
    ({"message_date": SENT}, {}, DUPLICATE_OUTLET),  # The verified twin is dated.
])
def test_only_an_undated_verified_twin_makes_an_unverified_duplicate_redundant(
        verified_change, duplicate_change, outlet_text):
    verified = candidate("Drawing Title", "Example Campus, North Roof", DUPLICATE_PLAN,
                         scope="North Roof", **verified_change)
    duplicate = {**verified, "source_id": "asset:2:attachment:0", "snippet": outlet_text,
                 "message_date": None, **duplicate_change}
    data = extraction([source("asset:1:body", f"From: Requester\nDate: {SENT}\n\nRequest", "email_body"),
                       source("asset:1:attachment:0", DUPLICATE_PLAN), source("asset:2:attachment:0", outlet_text)],
                      [verified, duplicate])
    _, provenance, issues = resolve_email_evidence(data)
    assert len(provenance["Drawing Title"]["candidates"]) == 1 and "Drawing Title" in issues
    assert provenance["Drawing Title"]["rejectedCandidates"][0]["status"] == "unverified"


def test_failure_names_unverified_candidates_masked_by_a_conflict():
    texts = {f"asset:1:attachment:{index}": f"Project: {roof} Roof"
             for index, roof in enumerate(("Alpha", "Beta", "Gamma"))}
    evidence = [candidate("Drawing Title", text.removeprefix("Project: "), text, source_id=identity,
                          scope=text.split()[1]) for identity, text in texts.items()]
    evidence[2] = {**evidence[2], "request_role": "forwarded_request", "message_date": "27 October 2026 14:38"}
    initial = parameters(specification_evidence=evidence)
    with pytest.raises(ValueError, match="Conflicting roof/drawing/request values") as error:
        extract_twice(initial, initial, [source(identity, text) for identity, text in texts.items()])
    assert ("unverified_candidates={'Drawing Title': ['Candidate request timestamp could not be verified']}"
            in str(error.value))
    assert "Gamma" not in str(error.value) and "14:38" not in str(error.value)


EN_DASH_EMAIL = "Please proceed with TP18954_26.03 \u2013 A as reduced insulation thickness."


@pytest.mark.parametrize("dash", ["\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212"])
def test_typographic_dash_in_a_reference_is_the_standard_hyphen(dash):
    reference = f"TP18954_26.03 {dash} A"
    assert tp_reference_revision(reference) == "26.03 - A"
    assert tp_reference_revision(f"D.S {dash} 18954_26.03 {dash} A", confirmed_crm=True) == "26.03 - A"
    assert drawing_reference_key(reference) == drawing_reference_key("TP18954_26.03 - A")


def test_en_dash_email_reference_resolves_to_the_standard_reference_and_revision():
    # Render job feffdc95: Outlook typeset the TaperedPlus reference with an en dash.
    reference = candidate("Drawing Reference", "TP18954_26.03 \u2013 A", EN_DASH_EMAIL, issuer="TaperedPlus")
    revision = candidate("Revision", "26.03 \u2013 A", EN_DASH_EMAIL, issuer="TaperedPlus")
    raw, provenance, issues = resolve_email_evidence(
        extraction([source("asset:1:attachment:0", EN_DASH_EMAIL)], [reference, revision]))
    assert (raw["Drawing Reference"], raw["Revision"]) == ("TP18954_26.03 - A", "26.03 - A")
    assert "Drawing Reference" not in issues and "Revision" not in issues
    assert provenance["Drawing Reference"]["selected"]["value"] == "TP18954_26.03 \u2013 A"


@pytest.mark.parametrize("value,verified", [
    ("TP18954_26.03 - A", True), ("TP18954_26.03 \u2013 B", False), ("TP18954_26.04 - A", False),
])
def test_reference_dash_equivalence_never_changes_the_number_or_letter(value, verified):
    data = extraction([source("asset:1:attachment:0", EN_DASH_EMAIL)],
                      [candidate("Drawing Reference", value, EN_DASH_EMAIL)])
    raw, _, issues = resolve_email_evidence(data)
    assert (raw["Drawing Reference"] == "TP18954_26.03 - A") is verified
    assert ("Drawing Reference" in issues) is not verified


def test_reference_excerpt_must_still_match_its_source_literally():
    snippet = EN_DASH_EMAIL.replace("\u2013", "-")
    data = extraction([source("asset:1:attachment:0", EN_DASH_EMAIL)],
                      [candidate("Drawing Reference", "TP18954_26.03 - A", snippet)])
    assert resolve_email_evidence(data)[2]["Drawing Reference"] == "Supporting source/excerpt could not be verified"


def test_reference_recovery_may_restate_an_en_dash_with_the_standard_hyphen():
    manifest = [source("asset:1:attachment:0", EN_DASH_EMAIL)]
    old = candidate("Drawing Reference", "TP18954_26.03 \u2013 A", EN_DASH_EMAIL + " Unverified tail")
    new = candidate("Drawing Reference", "TP18954_26.03 - A", EN_DASH_EMAIL)
    result = extract_twice(parameters(drawing_reference=old["value"], specification_evidence=[old]),
                           parameters(drawing_reference=new["value"], specification_evidence=[new]), manifest)
    raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw["Drawing Reference"] == "TP18954_26.03 - A" and "Drawing Reference" not in issues
    repair, = result._evidence_repairs
    assert (repair["before"]["value"], repair["after"]["value"]) == (old["value"], new["value"])


DS_TEXT = "Reference: D.S - 00121_26.01 - D"


@pytest.mark.parametrize("issuer", ["AXTER", None])
def test_literal_ds_reference_without_tp_issuer_awaits_crm_confirmation(issuer):
    # Render job e30fd92c: an AXTER-labelled D.S reference cannot be confirmed by extraction.
    data = extraction([source("asset:1:attachment:0", DS_TEXT)],
                      [candidate("Drawing Reference", "D.S - 00121_26.01 \u2013 D", DS_TEXT, issuer=issuer)])
    raw, provenance, issues = resolve_email_evidence(data)
    assert raw["Drawing Reference"] == "D.S - 00121_26.01 - D"
    assert issues["Drawing Reference"] == UNCONFIRMED_REFERENCE
    assert provenance["Drawing Reference"]["selected"]["crmConfirmation"] == "required"
    assert "rejectedCandidates" not in provenance["Drawing Reference"]


@pytest.mark.parametrize("value,issuer,reason", [
    ("D.S - 00121_26.01 - D", "TaperedPlus", "Drawing Reference is not verified as TaperedPlus-issued"),
    ("00121", None, "Drawing Reference is not verified as TaperedPlus-issued"),
    ("D.S - 00121_26.02 - D", None, "Raw value is absent from the supporting excerpt"),
])
def test_ds_reference_still_rejects_unsupported_claims(value, issuer, reason):
    data = extraction([source("asset:1:attachment:0", DS_TEXT)],
                      [candidate("Drawing Reference", value, DS_TEXT, issuer=issuer)])
    _, provenance, issues = resolve_email_evidence(data)
    assert issues["Drawing Reference"] == reason
    assert provenance["Drawing Reference"]["rejectedCandidates"][0]["status"] == "unverified"


def test_tp_evidenced_ds_reference_needs_no_crm_confirmation():
    text = "Tapered Plus drawing D.S - 00121_26.01 - D"
    data = extraction([source("asset:1:attachment:0", text)],
                      [candidate("Drawing Reference", "D.S - 00121_26.01 - D", text, issuer="TaperedPlus")])
    raw, _, issues = resolve_email_evidence(data)
    assert raw["Drawing Reference"] == "D.S - 00121_26.01 - D" and "Drawing Reference" not in issues


def test_unconfirmed_ds_reference_does_not_fail_extraction():
    evidence = candidate("Drawing Reference", "D.S - 00121_26.01 - D", DS_TEXT, issuer="AXTER")
    manifest = [source("asset:1:attachment:0", DS_TEXT)]
    initial = parameters(drawing_reference=evidence["value"], specification_evidence=[evidence])
    result = extract_twice(initial, initial, manifest)
    assert resolve_email_evidence(extraction_payload(result, manifest))[2]["Drawing Reference"] == UNCONFIRMED_REFERENCE


# Render job b604bbec (item 3406443915) failed all three attempts: the client
# typed TP18245_26.10 - B with '-' in place of the '_' separator.
HYPHEN_TP_TEXT = "Plot 10 - TP18245-26.10 \u2013 B will require perimeter gutter but not over habitable space"


@pytest.mark.parametrize("issuer", ["TaperedPlus", None])
def test_hyphen_separated_tp_reference_awaits_crm_confirmation(issuer):
    data = extraction([source("asset:1:attachment:0", HYPHEN_TP_TEXT)],
                      [candidate("Drawing Reference", "TP18245-26.10 \u2013 B", HYPHEN_TP_TEXT, issuer=issuer)])
    raw, provenance, issues = resolve_email_evidence(data)
    assert raw["Drawing Reference"] == "TP18245_26.10 - B"
    assert issues["Drawing Reference"] == UNCONFIRMED_REFERENCE
    selected = provenance["Drawing Reference"]["selected"]
    assert selected["crmConfirmation"] == "required" and selected["value"] == "TP18245-26.10 \u2013 B"
    assert "rejectedCandidates" not in provenance["Drawing Reference"]
    # The canonical value confirms against the project's Monday drawing.
    ranked = recommend_drawing_candidates(
        [{"id": "11", "board": {"id": "22"}, "name": "TP18245_26.10 - B", "state": "active"}],
        requested_reference=raw["Drawing Reference"], project_reference="TP18245")
    assert ranked["status"] == "exact" and ranked["selectedItemId"] == "11"


@pytest.mark.parametrize("value,text,issuer,reason", [
    ("AB18245-26.10 - B", "Plot 10 - AB18245-26.10 - B", "TaperedPlus",
     "Drawing Reference is not verified as TaperedPlus-issued"),
    ("TP18245-26.11 - B", HYPHEN_TP_TEXT, None, "Raw value is absent from the supporting excerpt"),
    ("TP18245-2610 - B", "Plot 10 - TP18245-2610 - B", None, "Drawing Reference is not verified as TaperedPlus-issued"),
])
def test_hyphen_separated_reference_still_rejects_unsupported_claims(value, text, issuer, reason):
    data = extraction([source("asset:1:attachment:0", text)],
                      [candidate("Drawing Reference", value, text, issuer=issuer)])
    _, provenance, issues = resolve_email_evidence(data)
    assert issues["Drawing Reference"] == reason
    assert provenance["Drawing Reference"]["rejectedCandidates"][0]["status"] == "unverified"


def test_hyphen_variant_and_title_block_reference_are_one_verified_value():
    title_block = "DWG No: TP18245_26.10 - B"
    data = extraction([source("asset:1:attachment:0", HYPHEN_TP_TEXT), source("asset:1:attachment:1", title_block)], [
        candidate("Drawing Reference", "TP18245-26.10 \u2013 B", HYPHEN_TP_TEXT),
        candidate("Drawing Reference", "TP18245_26.10 - B", title_block, source_id="asset:1:attachment:1"),
    ])
    raw, _, issues = resolve_email_evidence(data)
    assert raw["Drawing Reference"] == "TP18245_26.10 - B" and "Drawing Reference" not in issues


def extract_withholding(initial, recovered, manifest):
    replies = iter([initial.model_dump(), recovered.model_dump()])
    client = LegacyGeminiClient("offline", withhold_unverified_evidence=True,
                                generate_content=lambda model, prompt, config: SimpleNamespace(parsed=next(replies)))
    return client.extract_design_parameters_with_manifest("Synthetic source context", manifest)


def test_final_first_analysis_attempt_withholds_unverified_field_for_review():
    # Render job 3a51cb07's failure shape: the value is absent from its excerpt.
    text = "Insulation: Foamglas"
    claim = candidate("Tapered Insulation", "Foamglas T4+", text)
    initial = parameters(tapered_insulation="Foamglas T4+", specification_evidence=[claim])
    manifest = [source("asset:1:attachment:0", text)]
    with pytest.raises(ValueError, match="Raw value is absent from the supporting excerpt"):
        extract_twice(initial, initial, manifest)

    result = extract_withholding(initial, initial, manifest)
    assert result.tapered_insulation is None
    assert not [e for e in result.specification_evidence if e.field == "Tapered Insulation"]
    withheld, = result._withheld_evidence
    assert (withheld["value"], withheld["reason"]) == ("Foamglas T4+", "Raw value is absent from the supporting excerpt")
    raw, provenance, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw["Tapered Insulation"] is None and issues["Tapered Insulation"] == WITHHELD_EVIDENCE
    assert provenance["Tapered Insulation"]["rejectedCandidates"][0]["status"] == "withheld"


def test_final_first_analysis_attempt_withholds_unverified_note_as_source_issue():
    initial = parameters(specification_request_notes=[note("Maximum height 150 mm.")])
    manifest = [source("asset:1:attachment:0", "No height specified")]
    result = extract_withholding(initial, parameters(), manifest)
    assert result.specification_request_notes == []
    withheld, = result._withheld_request_notes
    assert withheld["snippet"] == "Maximum height 150 mm."
    assert withheld["reason"] == "Request note has an unverified source/excerpt"
    payload = extraction_payload(result, manifest)
    assert resolve_request_notes(payload) == []
    issue, = _withheld_note_issues(payload)
    assert (issue.source_id, issue.code) == ("asset:1:attachment:0", WITHHELD_REQUEST_NOTE_CODE)
    assert "Maximum height 150 mm." in issue.detail


def test_batched_final_attempt_never_refills_a_withheld_field():
    # One batch withholds an uncited Membrane; another batch's uncited scalar
    # must not refill it when the merged field reports the withheld issue.
    text = "Membrane achieved: Beta"
    first = parameters(membrane="Gamma")
    second = parameters(membrane="Alpha", specification_evidence=[
        candidate("Membrane", "Beta", text, role="achieved")])

    def generate(model, prompt, config):
        return SimpleNamespace(parsed=(first if "First batch" in str(prompt) else second).model_dump())

    client = LegacyGeminiClient("offline", withhold_unverified_evidence=True, generate_content=generate)
    result = client.extract_design_parameters_batches(
        ["First batch", "Second batch"], [source("asset:1:attachment:0", text)])
    assert result.membrane is None
    assert extract_parameters("", extracted_parameters=result)["Membrane"] == "Not provided"
    assert {entry["field"] for entry in result._withheld_evidence} == {"Membrane"}


U_VALUE_NOTE = "Notes: Falls Updated to 1:60 and 1:40, U-Value Changed to 0.15W/m\u00b2K"


@pytest.mark.parametrize("value,text", [
    ("0.15 W/m\u00b2K", U_VALUE_NOTE),  # Render job 9f990ae5.
    ("0.15W/m\u00b2K", "U-Value: 0.15 W/m\u00b2K"),
    ("0.15", "U-Value: 0.15 W/m\u00b2K"),  # A bare number remains a whole word.
    ("0.18", "U-Value*: 0.22 W/m\u00b2K (0.18 Target)"),
])
def test_u_value_number_unit_spacing_is_presentation(value, text):
    data = extraction([source("asset:1:attachment:0", text)], [candidate("Target U Value", value, text)])
    raw, _, issues = resolve_email_evidence(data)
    assert raw["Target U Value"] == value and "Target U Value" not in issues


@pytest.mark.parametrize("value", ["0.16 W/m\u00b2K", "0.1 5W/m\u00b2K", "0.15 W/mK", "0.15 W/m\u00b2K (target)"])
def test_u_value_spacing_tolerance_never_changes_the_number_or_unit(value):
    data = extraction([source("asset:1:attachment:0", U_VALUE_NOTE)], [candidate("Target U Value", value, U_VALUE_NOTE)])
    assert "Target U Value" in resolve_email_evidence(data)[2]


def test_spacing_variants_of_one_u_value_are_not_a_conflict():
    data = extraction([source("asset:1:attachment:0", U_VALUE_NOTE)], [
        candidate("Target U Value", "0.15 W/m\u00b2K", U_VALUE_NOTE, issuer="AXTER"),
        candidate("Target U Value", "0.15W/m\u00b2K", U_VALUE_NOTE),
    ])
    raw, _, issues = resolve_email_evidence(data)
    assert raw["Target U Value"] == "0.15 W/m\u00b2K" and "Target U Value" not in issues


@pytest.mark.parametrize("scopes", [(), ("Plot 10",)])
def test_verified_target_u_value_matches_same_number_with_units_without_merging_other_fields(scopes):
    email = "Target U-value is 0.15 W/m\u00b2K for heated areas."
    plan = "Main roof: 0.14 W/m\u00b2K achieved (0.15 target)."
    plot_one = "Drawing: TP18245_26.01 - C\nMembrane: three-layer felt"
    plot_ten = "Drawing: TP18245_26.10 - C\nMembrane: bitumen"
    ids = [f"asset:1:attachment:{i}" for i in range(4)]
    manifest = [source(source_id, text) for source_id, text in zip(ids, (email, plan, plot_one, plot_ten))]
    data = extraction(manifest, [
        candidate("Target U Value", "0.15 W/m\u00b2K", email, source_id=ids[0]),
        candidate("Target U Value", "0.15", plan, source_id=ids[1], scope="Plot 10"),
        candidate("Target U Value", "0.14 W/m\u00b2K", plan, source_id=ids[1], scope="Plot 10", role="achieved"),
        candidate("Membrane", "three-layer felt", plot_one, source_id=ids[2], scope="Plot 1"),
        candidate("Membrane", "bitumen", plot_ten, source_id=ids[3], scope="Plot 10"),
        candidate("Drawing Reference", "TP18245_26.01 - C", plot_one, source_id=ids[2], scope="Plot 1"),
        candidate("Drawing Reference", "TP18245_26.10 - C", plot_ten, source_id=ids[3], scope="Plot 10"),
    ])

    raw, provenance, issues = resolve_email_evidence(data, scopes)

    assert "Target U Value" not in issues
    assert raw["Target U Value"] == ("0.15" if scopes else "0.15 W/m\u00b2K")
    assert [(e["value"], e["scope"], e["snippet"]) for e in provenance["Target U Value"]["candidates"]] == [
        ("0.15 W/m\u00b2K", None, email), ("0.15", "Plot 10", plan),
    ]
    if not scopes:
        assert issues["Membrane"] == VALUE_CONFLICT
        assert issues["Drawing Reference"] == VALUE_CONFLICT


@pytest.mark.parametrize("other", ["0.14 W/m\u00b2K", "0.15 W/mK", "0.15 W/m\u00b2K at 30 mm"])
def test_distinct_or_qualified_u_value_claims_remain_in_conflict(other):
    text = "Design targets: 0.15 or " + other
    data = extraction([source("asset:1:attachment:0", text)], [
        candidate("Target U Value", "0.15", text), candidate("Target U Value", other, text),
    ])

    raw, provenance, issues = resolve_email_evidence(data)

    assert raw["Target U Value"] is None and issues["Target U Value"] == VALUE_CONFLICT
    assert [e["value"] for e in provenance["Target U Value"]["candidates"]] == ["0.15", other]


def test_u_value_recovery_may_restate_unit_spacing_and_is_audited():
    manifest = [source("asset:1:attachment:0", U_VALUE_NOTE)]
    old = candidate("Target U Value", "0.15 W/m\u00b2K", U_VALUE_NOTE + " Unverified tail")
    new = candidate("Target U Value", "0.15W/m\u00b2K", U_VALUE_NOTE)
    result = extract_twice(parameters(target_u_value=old["value"], specification_evidence=[old]),
                           parameters(target_u_value=new["value"], specification_evidence=[new]), manifest)
    raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw["Target U Value"] == "0.15W/m\u00b2K" and "Target U Value" not in issues
    repair, = result._evidence_repairs
    assert (repair["before"]["value"], repair["after"]["value"]) == (old["value"], new["value"])


J42_TEXT = r"1.8. Waterproof covering: Polyester reinforced \*\*\*PVC/ FPO\*\*\* single ply membrane."
J42_LITERAL = "Polyester reinforced ***PVC/ FPO*** single ply membrane"


@pytest.mark.parametrize("snippet", [
    "Waterproof covering: Polyester reinforced ***PVC/ FPO*** single ply membrane.",
    r"Waterproof covering: Polyester reinforced \*\*\*PVC/ FPO\*\*\* single ply membrane.",
])
def test_dropped_template_markers_are_restored_from_the_cited_excerpt(snippet):
    # Render job 84ec79b2: the response removed *** from a specification template value.
    evidence = candidate("Membrane", "Polyester reinforced PVC/ FPO single ply membrane", snippet)
    manifest = [source("asset:1:attachment:0", J42_TEXT)]
    initial = parameters(membrane=evidence["value"], specification_evidence=[evidence])
    result = extract_twice(initial, initial, manifest)
    raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw["Membrane"] == J42_LITERAL and "Membrane" not in issues
    repair = next(r for r in result._evidence_repairs if r["reason"] == "Verified literal template-marker repair")
    assert (repair["before"]["value"], repair["after"]["value"]) == (evidence["value"], J42_LITERAL)
    assert repair["after"]["snippet"] == snippet and repair["contentSha256"] == "abc"


@pytest.mark.parametrize("value,snippet", [
    ("Polyester reinforced PVC single ply membrane", J42_LITERAL),  # A word was removed.
    ("Polyester reinforced FPO/ PVC single ply membrane", J42_LITERAL),  # Words were reordered.
    ("Polyester PVC/ FPO single ply", "Polyester ***PVC/ FPO single ply"),  # Unbalanced markers.
    ("PVC/ FPO single ply", "***PVC/ FPO*** single ply; ***PVC/ FPO*** single ply"),  # Ambiguous passage.
])
def test_template_marker_repair_never_changes_words_or_guesses(value, snippet):
    result = SimpleNamespace(specification_evidence=[SpecificationEvidence.model_validate(
        candidate("Membrane", value, snippet))], _evidence_repairs=[])
    repair_template_markers(result, [source("asset:1:attachment:0", snippet)])
    assert result.specification_evidence[0].value == value and not result._evidence_repairs


TARGET_NOTE = "U-Value*: 0.22 W/m\u00b2K (0.18 Target)"


def test_unit_restatement_of_a_verified_bare_u_value_is_redundant():
    # Render job e30fd92c: a second citation of the same note added the 0.22 unit to 0.18.
    data = extraction([source("asset:1:attachment:0", TARGET_NOTE)], [
        candidate("Target U Value", "0.18", TARGET_NOTE, scope="ROOFS 2 & 3"),
        candidate("Target U Value", "0.18 W/m\u00b2K", TARGET_NOTE, scope="ROOFS 2 & 3", issuer="AXTER LTD"),
    ])
    raw, provenance, issues = resolve_email_evidence(data)
    assert raw["Target U Value"] == "0.18" and "Target U Value" not in issues
    rejected, = provenance["Target U Value"]["rejectedCandidates"]
    assert rejected["reason"] == "Raw value is absent from the supporting excerpt"
    assert rejected["status"] == "redundant"


def test_unit_restated_u_value_does_not_fail_extraction():
    bare = candidate("Target U Value", "0.18", TARGET_NOTE, scope="ROOFS 2 & 3")
    restated = candidate("Target U Value", "0.18 W/m\u00b2K", TARGET_NOTE, scope="ROOFS 2 & 3", issuer="AXTER LTD")
    manifest = [source("asset:1:attachment:0", TARGET_NOTE)]
    initial = parameters(target_u_value="0.18", specification_evidence=[bare, restated])
    result = extract_twice(initial, initial, manifest)
    assert resolve_email_evidence(extraction_payload(result, manifest))[0]["Target U Value"] == "0.18"


@pytest.mark.parametrize("value,overrides", [
    ("0.18 W/mK", {}),  # The unit is not in the excerpt.
    ("0.15 W/m\u00b2K", {}),  # A different number.
    ("0.18 W/m\u00b2K", {"scope": "ROOF 1"}),  # A different roof.
    ("0.18 W/m\u00b2K", {"message_date": "30 October 2026 11:04"}),  # A different request date.
    ("0.18 W/m\u00b2K", {"snippet": "U-Value*: 0.22 W/m\u00b2K"}),  # A different excerpt.
])
def test_u_value_unit_restatement_requires_the_same_number_unit_and_citation(value, overrides):
    rejected = {**candidate("Target U Value", value, TARGET_NOTE, scope="ROOFS 2 & 3"), **overrides}
    data = extraction([source("asset:1:attachment:0", TARGET_NOTE)], [
        candidate("Target U Value", "0.18", TARGET_NOTE, scope="ROOFS 2 & 3"), rejected])
    _, provenance, issues = resolve_email_evidence(data)
    assert issues["Target U Value"] == "Raw value is absent from the supporting excerpt"
    assert [e["status"] for e in provenance["Target U Value"]["rejectedCandidates"]] == ["unverified"]


def test_u_value_unit_restatement_without_a_verified_bare_value_still_blocks():
    data = extraction([source("asset:1:attachment:0", TARGET_NOTE)],
                      [candidate("Target U Value", "0.18 W/m\u00b2K", TARGET_NOTE)])
    assert resolve_email_evidence(data)[2]["Target U Value"] == "Raw value is absent from the supporting excerpt"


RENDER_U_VALUE_NOTE = "U-Value*: 0.12 W/m\u00b2K (0.16 Target) (EFFECTIVE)"


def test_parenthetical_target_is_repaired_before_requesting_recovery():
    old = candidate("Target U Value", "0.16 W/m\u00b2K", RENDER_U_VALUE_NOTE, scope="Roof 2")
    achieved = candidate("Target U Value", "0.12 W/m\u00b2K", RENDER_U_VALUE_NOTE, role="achieved")
    replies = iter([parameters(target_u_value=old["value"], specification_evidence=[old, achieved])])
    client = LegacyGeminiClient("offline", generate_content=lambda *args, **kwargs: SimpleNamespace(parsed=next(replies)))
    manifest = [source(old["source_id"], RENDER_U_VALUE_NOTE)]

    result = client.extract_design_parameters_with_manifest("Synthetic source context", manifest)
    raw, provenance, issues = resolve_email_evidence(extraction_payload(result, manifest))

    assert raw["Target U Value"] == "0.16" and not issues
    assert provenance["Target U Value"]["selected"]["scope"] == "Roof 2"
    assert result.specification_evidence[1].model_dump()["value"] == achieved["value"]
    repair, = result._evidence_repairs
    assert repair["before"]["value"] == old["value"] and repair["after"]["value"] == "0.16"
    assert repair["after"]["snippet"] == RENDER_U_VALUE_NOTE and repair["contentSha256"] == "abc"


def test_parenthetical_target_repair_preserves_competing_roof_values():
    other = RENDER_U_VALUE_NOTE.replace("0.16 Target", "0.13 Target")
    roof_one = candidate("Target U Value", "0.16 W/m\u00b2K", RENDER_U_VALUE_NOTE, scope="Roof 1")
    roof_two = candidate("Target U Value", "0.13 W/m\u00b2K", other, scope="Roof 2")
    manifest = [source(roof_one["source_id"], RENDER_U_VALUE_NOTE + "\n" + other)]
    recovered = parameters(specification_evidence=[roof_one, roof_two])

    result = extract_twice(parameters(specification_evidence=[roof_one]), recovered, manifest)

    payload = extraction_payload(result, manifest)
    assert resolve_email_evidence(payload)[2]["Target U Value"] == VALUE_CONFLICT
    assert resolve_email_evidence(payload, scopes=["Roof 2"])[0]["Target U Value"] == "0.13"


@pytest.mark.parametrize("overrides", [
    {"value": "0.13 W/m\u00b2K"},
    {"value": "0.16 W/mK"},
    {"field": "Target Min U Value"},
    {"role": "achieved"},
    {"snippet": "Do not use the earlier " + RENDER_U_VALUE_NOTE},
    {"snippet": RENDER_U_VALUE_NOTE + " or " + RENDER_U_VALUE_NOTE.replace("0.16", "0.13")},
    {"snippet": RENDER_U_VALUE_NOTE.replace("EFFECTIVE", "calculated")},
])
def test_parenthetical_target_repair_requires_one_matching_literal_target(overrides):
    old = candidate("Target U Value", "0.16 W/m\u00b2K", RENDER_U_VALUE_NOTE)
    old.update(overrides)
    result = parameters(specification_evidence=[old])
    manifest = [source(old["source_id"], old["snippet"])]

    repair_literal_u_value_citations(result, manifest)

    assert result.specification_evidence[0].value == old["value"] and not result._evidence_repairs


def test_parenthetical_target_repair_requires_the_literal_source_excerpt():
    old = candidate("Target U Value", "0.16 W/m\u00b2K", RENDER_U_VALUE_NOTE)
    result = parameters(specification_evidence=[old])
    manifest = [source(old["source_id"], RENDER_U_VALUE_NOTE.replace("0.16", "0.13"))]

    repair_literal_u_value_citations(result, manifest)

    assert result.specification_evidence[0].value == old["value"] and not result._evidence_repairs


FA_REFERENCE = "FA18910_26.01 - A"
FA_TEXT = "PROJECT DETAILS\n1 Broadway Avenue, Giffard Park\nReference: " + FA_REFERENCE


@pytest.mark.parametrize("scalar", [FA_REFERENCE, "FA18910_26.01 \u2013 A"])
def test_scalar_cited_only_as_existing_drawing_is_withdrawn_even_if_recovery_restates_it(scalar):
    # Render job 246c1170: both responses filled Drawing Reference/Revision from baseline-only citations.
    evidence = [candidate("Drawing Reference", FA_REFERENCE, FA_TEXT, role="baseline"),
                candidate("Revision", "26.01 - A", FA_TEXT, role="baseline")]
    manifest = [source("asset:1:attachment:0", FA_TEXT)]
    initial = parameters(drawing_reference=scalar, revision="26.01 - A", specification_evidence=evidence)
    result = extract_twice(initial, initial, manifest)
    assert result.drawing_reference is None and result.revision is None
    assert {r["field"] for r in result._evidence_repairs
            if r["reason"] == "Verified fact is not a current request"} == {"Drawing Reference", "Revision"}
    payload = extraction_payload(result, manifest)
    assert resolve_email_evidence(payload)[0]["Drawing Reference"] is None
    candidates, reason = resolve_baseline_drawing_identity(payload)
    assert [c["value"] for c in candidates] == [FA_REFERENCE] and reason is None


# Render job 686e38a9 (item 3408952565) failed all three attempts: Decking was
# filled from an existing drawing inside an attached email the request did not adopt.
EXISTING_DECK = "225mm Concrete + Cement Board 12.5mm"
EXISTING_DECK_NOTE = f"U Value Calculation(s) Based On A {EXISTING_DECK} Deck Construction."


@pytest.mark.parametrize("adopted", [False, True])
def test_existing_deck_outside_the_adopted_request_is_withdrawn(monkeypatch, adopted):
    monkeypatch.setattr(settings, "design_processing_internal_email_domains", "taperedplus.co.uk")
    manifest = request_sources(child_body=EXISTING_DECK_NOTE, **(
        {} if adopted else {"outer_body": "Earlier correspondence for information."}))
    deck = attached_candidate("Decking", EXISTING_DECK, EXISTING_DECK_NOTE, role="baseline")
    initial = parameters(decking=EXISTING_DECK, specification_evidence=[deck])
    result = extract_twice(initial, parameters(specification_evidence=[deck]), manifest)
    raw, provenance, issues = resolve_email_evidence(extraction_payload(result, manifest))
    withdrawn = [r for r in result._evidence_repairs if r.get("field") == "Decking"]
    assert "Decking" not in issues
    if adopted:  # Described existing decking of the adopted request remains applicable.
        assert result.decking == raw["Decking"] == EXISTING_DECK and not withdrawn
    else:
        assert result.decking is None and raw["Decking"] is None
        assert provenance["Decking"]["excludedCandidates"]
        assert withdrawn[0]["reason"] == "Verified fact is not a current request"


def test_scalar_with_a_different_baseline_value_is_not_withdrawn():
    evidence = [candidate("Drawing Reference", FA_REFERENCE, FA_TEXT, role="baseline")]
    initial = parameters(drawing_reference="FA18910_26.01 - B", specification_evidence=evidence)
    with pytest.raises(ValueError, match="Populated extraction has no verified applicable evidence"):
        extract_twice(initial, initial, [source("asset:1:attachment:0", FA_TEXT)])


@pytest.mark.parametrize("reference,suffix", [
    (FA_REFERENCE, "26.01 - A"),
    ("FA 18910_26.01 \u2013 A", "26.01 - A"),
    ("fa18910_26.01", "26.01"),
    ("TP18910_26.01 - A", "26.01 - A"),
    ("AX 16670_26.12 - B", "26.12 - B"),
    ("D.S - 00121_26.01 - D", None),
    ("18910_26.01 - A", None),
    ("FAB18910_26.01 - A", None),
])
def test_general_reference_family_accepts_all_two_letter_prefixes(reference, suffix):
    assert tp_reference_revision(reference) == suffix


@pytest.mark.parametrize("issuer", [None, "AXTER LTD", "TaperedPlus"])
def test_general_reference_keeps_issuer_evidence_checks(issuer):
    text = FA_TEXT + ("\n" + issuer if issuer else "")
    data = extraction([source("asset:1:attachment:0", text)], [
        candidate("Drawing Reference", FA_REFERENCE, text, issuer=issuer),
        candidate("Revision", "26.01 - A", text),
    ])
    raw, provenance, issues = resolve_email_evidence(data)
    assert raw["Drawing Reference"] == FA_REFERENCE and raw["Revision"] == "26.01 - A"
    assert not issues
    assert "rejectedCandidates" not in provenance["Drawing Reference"]


def test_general_reference_does_not_need_prefix_only_review():
    evidence = candidate("Drawing Reference", FA_REFERENCE, FA_TEXT)
    manifest = [source("asset:1:attachment:0", FA_TEXT)]
    initial = parameters(drawing_reference=FA_REFERENCE, specification_evidence=[evidence])
    result = extract_twice(initial, initial, manifest)
    assert resolve_email_evidence(extraction_payload(result, manifest))[2] == {}


def test_general_reference_cannot_claim_an_unquoted_issuer():
    data = extraction([source("asset:1:attachment:0", FA_TEXT)], [
        candidate("Drawing Reference", FA_REFERENCE, FA_TEXT, issuer="TaperedPlus"),
    ])
    assert resolve_email_evidence(data)[2]["Drawing Reference"] == "Drawing issuer is absent from the supporting excerpt"


@pytest.mark.parametrize("value", ["FA18910_26.02 - A", "FA18910_26.01 - B"])
def test_review_prefix_reference_must_still_be_literal(value):
    data = extraction([source("asset:1:attachment:0", FA_TEXT)], [candidate("Drawing Reference", value, FA_TEXT)])
    assert resolve_email_evidence(data)[2]["Drawing Reference"] == "Raw value is absent from the supporting excerpt"


BERMUDA_SUBJECT = "Subject: FW: B265674_Bermuda Road Retirement Living - Tapered design"


@pytest.mark.parametrize("snippet,fields", [
    (BERMUDA_SUBJECT, {"Drawing Title": "Bermuda Road Retirement Living", "Bauder Contract Number": "B265674"}),
    ("Bermuda Road Retirement Living", {"Drawing Title": "Bermuda Road Retirement Living"}),
    ("B265674", {"Bauder Contract Number": "B265674"}),
])
def test_underscore_separated_subject_words_verify(snippet, fields):
    # Render jobs 0c498572/ae9b0976/8bc1710e (item 3345436089): '_' joined the Bauder
    # contract number to the title, so no title/contract citation could verify.
    text = f"From: Requester\nDate: {SENT}\n{BERMUDA_SUBJECT}\n\nPlease see attached."
    evidence = [candidate(field, value, snippet, source_id="asset:1:body",
                          request_role="direct_request", message_date=SENT) for field, value in fields.items()]
    raw, _, issues = resolve_email_evidence(extraction([source("asset:1:body", text, "email_body")], evidence))
    assert not issues and {field: raw[field] for field in fields} == fields


@pytest.mark.parametrize("value,text", [
    ("B26567", BERMUDA_SUBJECT),  # A truncated number is not a separate token.
    ("Bermuda Road Retirement Liv", BERMUDA_SUBJECT),
    ("265674", BERMUDA_SUBJECT),
])
def test_underscore_separation_keeps_whole_token_matching(value, text):
    data = extraction([source("asset:1:attachment:0", text)], [candidate("Drawing Title", value, value)])
    assert resolve_email_evidence(data)[2]["Drawing Title"] == "Supporting source/excerpt could not be verified"


@pytest.mark.parametrize("field,value", [("Revision", "26.02 - A"), ("Drawing Reference", "26.02 - A")])
def test_reference_excerpt_cannot_start_after_the_number_underscore(field, value):
    # Render job ae9b0976: in TP references '_' joins the number to its revision.
    text = "Drawing TP18954_26.02 - A issued"
    data = extraction([source("asset:1:attachment:0", text)], [candidate(field, value, value)])
    assert field in resolve_email_evidence(data)[2]


CLIENT_DATE = "Thu, 12 Nov 2026 09:51:19 +0000"
FORWARDED_DATE = "11 November 2026 16:09"
FORWARDED_SPEC = (f"From: Client <client@example.com>\nDate: {CLIENT_DATE}\n\nPlease price the attached.\n\n"
                  f"From: Architect <architect@example.org>\nSent: {FORWARDED_DATE}\nSubject: Roof\n\n"
                  "Membrane: VM Zinc membrane\nVCL: Aludex Max\nRoof 2 membrane: Single ply")


def forwarded_fact(value, snippet, **overrides):
    return candidate("Membrane", value, snippet, source_id="asset:1:body",
                     request_role="forwarded_request", message_date=FORWARDED_DATE, **overrides)


def test_same_fact_with_an_unverifiable_alternate_date_is_redundant():
    # Render job 4b0b514d (item 3352626143): Membrane, VCL and Decking each verified
    # from the forwarded specification, and a copy claiming the carrying email's
    # direct-request date blocked all three attempts.
    verified = forwarded_fact("VM Zinc membrane", "Membrane: VM Zinc membrane")
    copy = {**verified, "request_role": "direct_request", "message_date": CLIENT_DATE}
    raw, provenance, issues = resolve_email_evidence(
        extraction([source("asset:1:body", FORWARDED_SPEC, "email_body")], [verified, copy]))
    assert raw["Membrane"] == "VM Zinc membrane" and not issues
    rejected, = provenance["Membrane"]["rejectedCandidates"]
    assert (rejected["reason"], rejected["status"]) == ("Candidate request timestamp could not be verified",
                                                        "redundant")
    assert provenance["Membrane"]["selected"]["message_date"] == FORWARDED_DATE


def test_date_only_copy_is_redundant_when_its_roof_has_one_value():
    # Render jobs f1d76f61 and 7a9ba4b8 (item 3420694354): Tapered Insulation `VIP`
    # verified on L6 at its forwarded message, and a copy dated by the forwarding
    # email blocked all six attempts because another roof had `Bauder PIR G16`.
    # Dates order values only within one roof (or against project-wide values).
    verified = forwarded_fact("VM Zinc membrane", "Membrane: VM Zinc membrane", scope="Roof 1")
    other = forwarded_fact("Single ply", "Roof 2 membrane: Single ply", scope="Roof 2")
    copy = {**verified, "request_role": "direct_request", "message_date": CLIENT_DATE}
    data = extraction([source("asset:1:body", FORWARDED_SPEC, "email_body")], [verified, other, copy])
    raw, provenance, issues = resolve_email_evidence(data)
    assert provenance["Membrane"]["rejectedCandidates"][0]["status"] == "redundant"
    assert issues["Membrane"] == VALUE_CONFLICT and not _unresolved_fields(provenance, issues)
    raw, _, issues = resolve_email_evidence(data, ["Roof 1"])
    assert raw["Membrane"] == "VM Zinc membrane" and "Membrane" not in issues


@pytest.mark.parametrize("competitor", [
    {"scope": None},  # A project-wide value is ordered against the roof by date.
    {"scope": "Roof 1"},  # The copy's own roof has another value.
])
def test_unverifiable_alternate_date_still_blocks_when_its_date_could_reorder_a_value(competitor):
    verified = forwarded_fact("VM Zinc membrane", "Membrane: VM Zinc membrane", scope="Roof 1")
    other = forwarded_fact("Single ply", "Roof 2 membrane: Single ply", **competitor)
    copy = {**verified, "request_role": "direct_request", "message_date": CLIENT_DATE}
    data = extraction([source("asset:1:body", FORWARDED_SPEC, "email_body")], [verified, other, copy])
    _, provenance, issues = resolve_email_evidence(data, ["Roof 1"])
    assert provenance["Membrane"]["rejectedCandidates"][0]["status"] == "unverified"
    assert "Membrane" in _unresolved_fields(provenance, issues)


RENDER_SPREADSHEET = (
    "Workbook: Drawing_Request_B252582.xlsx\n"
    "Worksheet: Sheet1\n"
    "First populated row (excerpt): A1=Rockwool - Tapered Drawing Request\n"
    "A1=Rockwool - Tapered Drawing Request\n"
    "A3=Contract No.: | B3=B252582\n"
    "A5=Deck Type | B5=Plywood | C5=Roof 1"
)


@pytest.mark.parametrize("snippet", ["Contract No.: | B252582", "A3=Contract No.: | B252582"])
def test_spreadsheet_cell_citation_repair_restores_unique_literal_coordinates(snippet):
    # Render job c71174d0 (item 3371050313): initial extraction omitted B3= from a spreadsheet row.
    old = candidate("Bauder Contract Number", "B252582", snippet, issuer="Bauder")
    replies = iter([parameters(bauder_contract_number="B252582", specification_evidence=[old])])
    client = LegacyGeminiClient("offline", generate_content=lambda *args, **kwargs: SimpleNamespace(parsed=next(replies)))
    manifest = [{**source(old["source_id"], RENDER_SPREADSHEET), "filename": "Drawing_Request_B252582.xlsx"}]

    result = client.extract_design_parameters_with_manifest("Synthetic source context", manifest)
    raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))

    assert raw["Bauder Contract Number"] == "B252582" and not issues
    repair, = result._evidence_repairs
    assert repair["reason"] == "Verified literal spreadsheet-cell citation repair"
    assert repair["before"]["snippet"] == snippet
    assert repair["after"]["snippet"] == "A3=Contract No.: | B3=B252582"
    assert repair["contentSha256"] == "abc"


@pytest.mark.parametrize("filename,text,snippet,value", [
    ("request.pdf", RENDER_SPREADSHEET, "Contract No.: | B252582", "B252582"),
    ("request.xlsx", RENDER_SPREADSHEET + "\nA9=Contract No.: | B9=B252582", "Contract No.: | B252582", "B252582"),
    ("request.xlsx", RENDER_SPREADSHEET, "Deck Type | Roof 1", "Plywood"),  # Skips intervening B5 cell.
    ("request.xlsx", RENDER_SPREADSHEET, "Contract No.: | B252582", "B999999"),  # Value absent from restored row.
    ("request.xlsx", RENDER_SPREADSHEET, "Contract No.: | B252582\nDeck Type | Plywood", "B252582"),
])
def test_spreadsheet_cell_citation_repair_rejects_non_spreadsheet_ambiguous_or_spliced_rows(
        filename, text, snippet, value):
    old = candidate("Bauder Contract Number", value, snippet)
    result = parameters(specification_evidence=[old])
    manifest = [{**source(old["source_id"], text), "filename": filename}]

    repair_spreadsheet_cell_citations(result, manifest)

    assert result.specification_evidence[0].snippet == snippet and not result._evidence_repairs


@pytest.mark.parametrize("old_issuer,new_issuer,text,allowed", [
    ("Bauder", None, "A3=Contract No.: | B3=B252582", True),
    ("Bauder", "Rockwool", "A3=Rockwool Contract No.: | B3=B252582", True),
    (None, "Bauder", "A3=Bauder Contract No.: | B3=B252582", True),
    ("Bauder", "Invented Ltd", "A3=Contract No.: | B3=B252582", False),
    ("Bauder", "Rockwool", "A3=Bauder Rockwool Contract No.: | B3=B252582", False),
])
def test_non_reference_recovery_can_clear_unquoted_issuer_without_inventing_branding(
        old_issuer, new_issuer, text, allowed):
    # Render job c71174d0 (item 3371050313): recovery repaired the excerpt and cleared the
    # unquoted issuer 'Bauder', which previously failed merge_recovery for non-reference fields.
    old = candidate("Bauder Contract Number", "B252582", "Unverified Contract No.: B252582", issuer=old_issuer)
    new = candidate("Bauder Contract Number", "B252582", text, issuer=new_issuer)
    manifest = [source(old["source_id"], text)]
    initial = parameters(bauder_contract_number="B252582", specification_evidence=[old])
    recovery = parameters(bauder_contract_number="B252582", specification_evidence=[new])

    if allowed:
        result = extract_twice(initial, recovery, manifest)
        raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))
        assert raw["Bauder Contract Number"] == "B252582" and not issues
        repair, = result._evidence_repairs
        assert repair["before"]["issuer"] == old_issuer and repair["after"]["issuer"] == new_issuer
    else:
        with pytest.raises(ValueError, match="recovery unresolved"):
            extract_twice(initial, recovery, manifest)


def test_dated_twin_copy_from_the_same_plan_is_redundant():
    # Formerly blocking: the verified twin is dated and the copy claims another date.
    verified = candidate("Drawing Title", "Example Campus, North Roof", DUPLICATE_PLAN,
                         scope="North Roof", message_date=SENT)
    copy = {**verified, "request_role": "forwarded_request", "message_date": "27 October 2026 14:38"}
    data = extraction([source("asset:1:body", f"From: Requester\nDate: {SENT}\n\nRequest", "email_body"),
                       source("asset:1:attachment:0", DUPLICATE_PLAN)], [verified, copy])
    raw, provenance, issues = resolve_email_evidence(data)
    assert raw["Drawing Title"] == "Example Campus, North Roof" and not issues
    assert provenance["Drawing Title"]["rejectedCandidates"][0]["status"] == "redundant"


PREMIER_SUBJECT = "Subject: RE: Premier inn littlehampton"


def test_case_and_comma_restatement_of_a_verified_title_is_redundant():
    # Render job 6c7626a8 (item 3383299718): the literal subject title verified, but a
    # copy restating it as 'Premier Inn, Littlehampton' failed all three attempts.
    verified = candidate("Drawing Title", "Premier inn littlehampton", PREMIER_SUBJECT)
    copy = {**verified, "value": "Premier Inn, Littlehampton"}
    manifest = [source("asset:1:attachment:0", PREMIER_SUBJECT)]
    initial = parameters(drawing_title=copy["value"], specification_evidence=[copy, verified])

    result = extract_twice(initial, initial, manifest)

    raw, provenance, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw["Drawing Title"] == "Premier inn littlehampton" and not issues
    assert {(e["value"], e["status"]) for e in provenance["Drawing Title"]["rejectedCandidates"]} == {
        ("Premier Inn, Littlehampton", "redundant")}


def test_foamglas_restatement_preserves_the_current_and_older_literal_candidates():
    field = "Tapered Insulation"
    latest_date = "Thursday, 26 November 2026 15:44:12"
    older_date = "Friday, 20 November 2026 16:20"
    latest_excerpt = "Roof A requires a tapered foamglass drawing and quotation."
    older_excerpt = "The Roof A specification currently names Foamglas insulation."
    body = ("From: Staff <staff@taperedplus.co.uk>\nTo: Team <sales@taperedplus.co.uk>\n"
            "Date: Thu, 26 Nov 2026 15:50:31 +0000\n\nDesign and quotation please.\n"
            "From: Client <client@example.test>\nTo: Sales <sales@taperedplus.co.uk>\n"
            f"Sent: {latest_date}\n\n{latest_excerpt}\n"
            "From: Architect <architect@example.test>\nTo: Client <client@example.test>\n"
            f"Sent: {older_date}\n\n{older_excerpt}")
    manifest = [source("asset:1:body", body, "email_body")]
    latest = candidate(field, "foamglass", latest_excerpt, source_id="asset:1:body",
                       scope="Roof A", request_role="forwarded_request", message_date=latest_date)
    copy = {**latest, "value": "Foamglas"}
    older = {**latest, "value": "Foamglas", "snippet": older_excerpt, "message_date": older_date}
    initial = parameters(tapered_insulation="Foamglas", specification_evidence=[copy, latest, older])

    replies = iter([initial, parameters()])
    client = LegacyGeminiClient("offline", generate_content=lambda *_: SimpleNamespace(parsed=next(replies)))
    result = client.extract_design_parameters_batches((body, "No additional insulation evidence."), manifest)
    raw, provenance, issues = resolve_email_evidence(extraction_payload(result, manifest))

    assert not issues
    assert raw[field] == "foamglass"
    assert extract_parameters(body, extracted_parameters=result)[field] == "foamglass"
    assert [(entry["value"], entry["snippet"], entry["message_date"]) for entry in provenance[field]["candidates"]] == [
        ("foamglass", latest_excerpt, latest_date), ("Foamglas", older_excerpt, older_date),
    ]
    rejected, = provenance[field]["rejectedCandidates"]
    assert (rejected["value"], rejected["snippet"], rejected["message_date"], rejected["reason"], rejected["status"]) == (
        "Foamglas", latest_excerpt, latest_date, "Raw value is absent from the supporting excerpt", "redundant",
    )


@pytest.mark.parametrize("verified_overrides,copy_overrides", [
    ({}, {"value": "Foamglas T3+"}),
    ({}, {"value": "Foamglaze"}),
    ({}, {"source_id": "asset:2:attachment:0"}),
    ({}, {"snippet": "tapered foamglass is required."}),
    ({}, {"scope": "Roof B"}),
    ({}, {"issuer": "Another architect"}),
    ({}, {"request_role": "forwarded_request"}),
    ({}, {"message_date": "20 November 2026 16:20"}),
    ({"role": "baseline"}, {"role": "requested"}),
    ({"field": "Membrane"}, {}),
], ids=["grade", "other-product", "source", "excerpt", "scope", "issuer", "request-role", "date",
        "no-verified-sibling", "other-field"])
def test_foamglas_restatement_cannot_hide_a_distinct_or_unsupported_claim(verified_overrides, copy_overrides):
    excerpt = "Roof A: tapered foamglass is required."
    verified = {**candidate("Tapered Insulation", "foamglass", excerpt, scope="Roof A"), **verified_overrides}
    copy = {**verified, "value": "Foamglas", **copy_overrides}
    manifest = [source("asset:1:attachment:0", excerpt), source("asset:2:attachment:0", excerpt)]

    _, provenance, issues = resolve_email_evidence(extraction(manifest, [verified, copy]))

    field = copy["field"]
    assert issues[field] == "Raw value is absent from the supporting excerpt"
    rejected, = provenance[field]["rejectedCandidates"]
    assert rejected["status"] == "unverified"


@pytest.mark.parametrize("field,value,copy_value,text,overrides", [
    ("Drawing Title", "Premier inn littlehampton", "Littlehampton Premier Inn", PREMIER_SUBJECT, {}),
    ("Drawing Title", "Premier inn littlehampton", "Premier Inn Bognor", PREMIER_SUBJECT, {}),
    ("Drawing Title", "Premier inn littlehampton", "Premier Inn, Littlehampton", PREMIER_SUBJECT,
     {"scope": "Roof 2"}),
    ("Drawing Title", "Premier inn littlehampton", "Premier Inn, Littlehampton", PREMIER_SUBJECT,
     {"issuer": "Architect"}),
    ("Drawing Title", "Cant Lodge", "Can't Lodge", "Project: Cant Lodge", {}),  # Apostrophe splits words.
    ("Tapered Insulation", "Fall 1.5 to outlets", "Fall 1,5 to outlets", "Fall 1.5 to outlets", {}),
    ("Tapered Insulation", "Fall 1.5 to outlets", "Fall 1.5% to outlets", "Fall 1.5 to outlets", {}),
])
def test_word_restatement_cannot_change_words_order_numbers_symbols_or_claim(
        field, value, copy_value, text, overrides):
    verified = candidate(field, value, text)
    copy = {**verified, "value": copy_value, **overrides}
    _, provenance, issues = resolve_email_evidence(
        extraction([source("asset:1:attachment:0", text)], [verified, copy]))
    assert field in issues
    assert provenance[field]["rejectedCandidates"][0]["status"] == "unverified"


@pytest.mark.parametrize("blank", ["", "   "])
@pytest.mark.parametrize("key", ["value", "snippet"])
def test_blank_evidence_citation_is_dropped_and_audited(blank, key):
    # Render job 8bc1710e (item 3345436089), attempt 1: one citation had an empty
    # value, so schema validation failed the whole extraction before recovery.
    text = "Project: Example Roof"
    manifest = [source("asset:1:attachment:0", text)]
    valid = candidate("Drawing Title", "Example Roof", text)
    reply = parameters(drawing_title="Example Roof", specification_evidence=[valid]).model_dump()
    reply["specification_evidence"].append({**valid, "field": "Scale", key: blank})
    calls = []

    def generate(model, prompt, config):
        calls.append(prompt)
        return SimpleNamespace(parsed=dict(reply))

    result = LegacyGeminiClient("offline", generate_content=generate).extract_design_parameters_with_manifest(
        "Synthetic source context", manifest)
    assert len(calls) == 1 and [e.field for e in result.specification_evidence] == ["Drawing Title"]
    repair, = result._evidence_repairs
    assert repair["reason"] == "Dropped blank evidence citation" and repair["before"][key] == blank
    assert resolve_email_evidence(extraction_payload(result, manifest))[0]["Drawing Title"] == "Example Roof"


def test_dropped_blank_citation_leaves_a_populated_scalar_for_recovery():
    text = "Project: Example Roof"
    manifest = [source("asset:1:attachment:0", text)]
    reply = parameters(drawing_title="Example Roof").model_dump()
    reply["specification_evidence"] = [{**candidate("Drawing Title", "Example Roof", text), "value": ""}]
    calls = []

    def generate(model, prompt, config):
        calls.append(prompt)
        return SimpleNamespace(parsed=dict(reply))

    with pytest.raises(ValueError, match="Drawing Title"):
        LegacyGeminiClient("offline", generate_content=generate).extract_design_parameters_with_manifest(
            "Synthetic source context", manifest)
    assert len(calls) == 2 and "Drawing Title" in calls[1]


STAFF_RELAY = ("From: Sales Rep <rep@taperedplus.co.uk>\nTo: Sales <sales@taperedplus.co.uk>\n"
               f"Subject: Example Roof\nDate: {SENT}\n\nDesign and quotation please for Alex Example - Example Roofing")


def test_staff_relay_without_a_client_email_clears_client_identity_before_verification():
    # Render jobs d73a99ee (item 3359486811) and d1c91622/fa5c9ec3 (item 3362399426):
    # a salesperson emailed sales naming the client. No external request exists, so
    # these citations are excluded; populated scalars then failed every attempt.
    snippet = "Alex Example - Example Roofing"
    cited = dict(source_id="asset:1:body", request_role="direct_request", message_date=SENT)
    reply = parameters(company="Example Roofing", contact="Alex Example", specification_evidence=[
        candidate("Company", "Example Roofing", snippet, **cited),
        candidate("Contact", "Alex Example", snippet, **cited)]).model_dump()
    calls = []

    def generate(model, prompt, config):
        calls.append(prompt)
        return SimpleNamespace(parsed=dict(reply))

    result = LegacyGeminiClient("offline", generate_content=generate).extract_design_parameters_with_manifest(
        "Synthetic source context", [source("asset:1:body", STAFF_RELAY, kind="email_body")])
    assert result.company is None and result.contact is None
    assert not {e.field for e in result.specification_evidence} & {"Company", "Contact", "Date Received"}
    assert "Company, Contact, Date Received and Hour Received must remain null" in calls[0]


def test_external_client_identity_is_kept_beside_a_staff_relay():
    client_email = (f"From: Alex Example <alex@example.com>\nTo: Sales <sales@taperedplus.co.uk>\n"
                    f"Subject: Example Roof\nDate: {SENT}\n\nPlease price this roof.\nAlex Example")
    manifest = [source("asset:1:body", STAFF_RELAY, kind="email_body"),
                source("asset:2:body", client_email, kind="email_body")]
    evidence = candidate("Contact", "Alex Example", "Alex Example", source_id="asset:2:body",
                         request_role="direct_request", message_date=SENT)
    reply = parameters(contact="Alex Example", specification_evidence=[evidence]).model_dump()
    result = LegacyGeminiClient("offline", generate_content=lambda *args: SimpleNamespace(parsed=dict(reply))
                                ).extract_design_parameters_with_manifest("Synthetic source context", manifest)
    assert result.contact == "Alex Example"


INLINE_IMAGE_NOTE = ("Please see below for Block B level 6.\n{image}\n"
                     "@Designer, this is not going to achieve the U-value.\nMembrane: {image} Bauder Thermofol")


@pytest.mark.parametrize("image", ["[cid:image001.png@01DD87B7.D91C2C10]",
                                   " [Image: cid:image001.png@01DD87B7.D91C2C10] "])
def test_excerpt_may_omit_an_inline_image_placeholder(image):
    # Render job 6327d6e9 (item 3420799943): a request note quoted the email text
    # around Outlook's inline-image placeholder without it, failing all three attempts.
    quote = "Please see below for Block B level 6. @Designer, this is not going to achieve the U-value."
    data = {**extraction([source("asset:1:body", INLINE_IMAGE_NOTE.format(image=image), "email_body")],
                         [candidate("Membrane", "Bauder Thermofol", "Membrane: Bauder Thermofol",
                                    source_id="asset:1:body")]),
            "specificationRequestNotes": [note(quote, source_id="asset:1:body")]}
    assert len(resolve_request_notes(data)) == 1
    raw, _, issues = resolve_email_evidence(data)
    assert raw["Membrane"] == "Bauder Thermofol" and "Membrane" not in issues


@pytest.mark.parametrize("text,quote", [
    ("Use Rock[cid:image001.png@01DD87B7]deck", "Use Rockdeck"),  # Never joins two words.
    (INLINE_IMAGE_NOTE.format(image="[cid:a@b]"), "Please see below for Block C level 6."),
])
def test_inline_image_placeholder_never_verifies_changed_text(text, quote):
    data = {**extraction([source("asset:1:body", text, "email_body")], []),
            "specificationRequestNotes": [note(quote, source_id="asset:1:body")]}
    assert request_note_diagnostics(data) == {0: "Request note has an unverified source/excerpt"}


LOGO_THREAD = ("From: Alex Example <{requester}>\nTo: Sales <sales@taperedplus.co.uk>\n"
               f"Subject: Example Roof\nDate: {SENT}\n\nPlease price the roof.\nKind regards\n[cid:logo@client]\n\n"
               "From: Sam Example <{colleague}>\nSent: 29 October 2026 10:00\nTo: Sales <sales@taperedplus.co.uk>\n"
               "Subject: Example Roof\n\nEarlier enquiry.\n[cid:logo@client]")


def logo_thread(colleague, requester="alex@client.example"):
    logo = source("asset:1:attachment:0", "Alex Example - Example Roofing")
    logo["contentId"] = "logo@client"
    return [source("asset:1:body", LOGO_THREAD.format(requester=requester, colleague=colleague), "email_body"),
            logo]


@pytest.mark.parametrize("requester,colleague,field,value,applies", [
    ("alex@client.example", "sam@client.example", "Company", "Example Roofing", True),
    ("alex@client.example", "sam@other.example", "Company", "Example Roofing", False),
    ("alex@gmail.com", "sam@gmail.com", "Company", "Example Roofing", False),  # A free mailbox is no organisation.
    ("alex@client.example", "sam@client.example", "Contact", "Alex Example", False),  # Never identifies a person.
])
def test_requester_logo_reused_by_a_same_domain_colleague_identifies_only_the_company(
        monkeypatch, requester, colleague, field, value, applies):
    # Render job 0b5d0029 (item 3423712315): the requester's signature logo was also
    # embedded by a colleague at the same client domain, so Company never verified.
    monkeypatch.setattr(settings, "design_processing_internal_email_domains", "taperedplus.co.uk")
    fact = candidate(field, value, "Alex Example - Example Roofing", request_role="direct_request")
    raw, provenance, _ = resolve_email_evidence(extraction(logo_thread(colleague, requester), [fact]))
    assert (raw[field] == value) is applies
    assert bool(provenance[field].get("excludedCandidates")) is not applies


@pytest.mark.parametrize("field,value", [("Company", "Example Roofing"), ("Contact", "Alex Example")])
def test_client_identity_cited_only_from_another_sender_is_withdrawn_not_failed(monkeypatch, field, value):
    # Render job 0b5d0029 failed all three attempts on a populated Company whose only
    # citation verification excluded from the selected client request.
    monkeypatch.setattr(settings, "design_processing_internal_email_domains", "taperedplus.co.uk")
    manifest = logo_thread("sam@other.example")
    fact = candidate(field, value, "Alex Example - Example Roofing", request_role="direct_request")
    initial = parameters(**{field.lower(): value}, specification_evidence=[fact])
    result = extract_twice(initial, initial, manifest)
    assert getattr(result, field.lower()) is None
    withdrawn, = [r for r in result._evidence_repairs if r.get("field") == field]
    assert withdrawn["reason"] == "Verified fact is not a current request"
    assert withdrawn["exclusionReason"] == "Evidence does not belong to the selected client request"
    raw, provenance, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw[field] is None and field not in issues and provenance[field]["excludedCandidates"]


def test_client_identity_without_a_literal_excluded_citation_still_fails(monkeypatch):
    monkeypatch.setattr(settings, "design_processing_internal_email_domains", "taperedplus.co.uk")
    fact = candidate("Company", "Example Roofing Ltd", "Alex Example - Example Roofing Ltd",
                     request_role="direct_request")
    initial = parameters(company="Example Roofing Ltd", specification_evidence=[fact])
    with pytest.raises(ValueError, match="Populated extraction has no verified applicable evidence"):
        extract_twice(initial, initial, logo_thread("sam@other.example"))


INLINE_IMAGE_DATE = "Thursday, December 10, 2026 2:22 PM"
INLINE_IMAGE_EMAIL = (
    f"From: Client <client@example.com>\nTo: Sales <sales@taperedplus.co.uk>\n"
    f"Subject: Example Roof\nDate: {SENT}\n\nPlease proceed.\n\n"
    f"From: Sales <sales@taperedplus.co.uk>\nSent: {INLINE_IMAGE_DATE}\n"
    "To: Client <client@example.com>\nSubject: Example Roof\n\n[cid:plan@inline]"
)


def inline_image_manifest(*, duplicate=False):
    text = INLINE_IMAGE_EMAIL
    if duplicate:
        text += ("\n\nFrom: Sales <sales@taperedplus.co.uk>\nSent: Wednesday, December 9, 2026 1:00 PM\n"
                 "To: Client <client@example.com>\nSubject: Example Roof\n\n[cid:plan@inline]")
    image = source("asset:1:attachment:0", "BauderROCK")
    image["contentId"] = "plan@inline"
    return [source("asset:1:body", text, "email_body"), image]


@pytest.mark.parametrize("claimed_date,claimed_role,expected_role", [
    (INLINE_IMAGE_DATE, "direct_request", "forwarded_request"),
    (SENT, "direct_request", "forwarded_request"),
    ("10 December 2026 14:22", "direct_request", "forwarded_request"),
    (SENT, "document", "document"),
])
def test_unique_inline_image_citation_repairs_wrong_date_or_role(claimed_date, claimed_role, expected_role):
    # Render job e1def50a (item 3421452415): BauderROCK from a uniquely owned
    # inline PNG failed attempt 1 when its date or direct/forwarded role did not
    # match the containing forwarded message header.
    fact = candidate("Tapered Insulation", "BauderROCK", "BauderROCK",
                     request_role=claimed_role, message_date=claimed_date, scope="Main Flat Roof")
    replies = iter([parameters(tapered_insulation="BauderROCK", specification_evidence=[fact])])
    client = LegacyGeminiClient("offline", generate_content=lambda *args, **kwargs: SimpleNamespace(parsed=next(replies)))
    manifest = inline_image_manifest()

    result = client.extract_design_parameters_with_manifest("Synthetic source context", manifest)
    repaired = result.specification_evidence[0]
    assert (repaired.message_date, repaired.request_role) == (INLINE_IMAGE_DATE, expected_role)
    raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw["Tapered Insulation"] == "BauderROCK" and not issues
    repair, = result._evidence_repairs
    assert repair["reason"] == "Verified unique containing-message image citation repair"
    assert repair["contentSha256"] == "abc" and repair["parentEmailContentSha256"] == "abc"


@pytest.mark.parametrize("case", ["reused_cid", "invented_time", "client_field"])
def test_inline_image_date_repair_rejects_reused_cid_invented_time_and_client_fields(case):
    manifest = inline_image_manifest(duplicate=case == "reused_cid")
    field = "Company" if case == "client_field" else "Tapered Insulation"
    date = "Wednesday, December 9, 2026 9:00 AM" if case == "invented_time" else SENT
    fact = candidate(field, "BauderROCK", "BauderROCK", request_role="direct_request", message_date=date)
    result = parameters(**{field.lower().replace(" ", "_"): "BauderROCK"}, specification_evidence=[fact])

    repair_message_dates(result, manifest)

    assert result.specification_evidence[0].message_date == date
    assert result.specification_evidence[0].request_role == "direct_request"
    assert not result._evidence_repairs


SOHO_U_VALUE_LINE = "U-Value: 0.17 W/m\u00b2K (0.18 Target)"


@pytest.mark.parametrize("scalar,roles", [
    ("0.18", [("achieved", "0.17 W/m\u00b2K"), ("baseline", "0.18")]),
    ("0.18 W/m\u00b2K", [("achieved", "0.17 W/m\u00b2K")]),
])
def test_populated_target_u_value_adds_requested_role_from_literal_parenthetical_line(scalar, roles):
    # Render job b8b90c77 (item 3430970139): Target U Value was populated from
    # 'U-Value: 0.17 W/m²K (0.18 Target)' while citing it only as achieved/baseline.
    evidence = [candidate("Target U Value", val, SOHO_U_VALUE_LINE, role=role) for role, val in roles]
    replies = iter([parameters(target_u_value=scalar, specification_evidence=evidence)])
    client = LegacyGeminiClient("offline", generate_content=lambda *args, **kwargs: SimpleNamespace(parsed=next(replies)))
    manifest = [source("asset:1:attachment:0", SOHO_U_VALUE_LINE)]

    result = client.extract_design_parameters_with_manifest("Synthetic source context", manifest)
    raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))

    assert raw["Target U Value"] == "0.18" and not issues
    assert any(e.role == "achieved" and e.value == "0.17 W/m\u00b2K" for e in result.specification_evidence)
    assert any(e.role == "requested" and e.value == "0.18" for e in result.specification_evidence)
    repair, = result._evidence_repairs
    assert repair["reason"] == "Verified literal parenthetical U-value target role repair"
    assert repair["after"]["role"] == "requested" and repair["after"]["value"] == "0.18"


def test_split_initial_scalar_and_recovered_achieved_parenthetical_target_resolves():
    achieved = candidate("Target U Value", "0.17 W/m\u00b2K", SOHO_U_VALUE_LINE, role="achieved")
    manifest = [source("asset:1:attachment:0", SOHO_U_VALUE_LINE)]
    result = extract_twice(parameters(target_u_value="0.18"), parameters(specification_evidence=[achieved]), manifest)
    raw, _, issues = resolve_email_evidence(extraction_payload(result, manifest))
    assert raw["Target U Value"] == "0.18" and not issues
    assert any(r["reason"] == "Verified literal parenthetical U-value target role repair"
               for r in result._evidence_repairs)


@pytest.mark.parametrize("case", ["achieved_value", "withdrawn_present", "competing_target", "unadopted_attached"])
def test_parenthetical_target_role_repair_never_promotes_achieved_withdrawn_competing_or_unadopted(monkeypatch, case):
    monkeypatch.setattr(settings, "design_processing_internal_email_domains", "taperedplus.co.uk")
    if case == "unadopted_attached":
        manifest = request_sources(outer_body="Earlier correspondence for information.", child_body=SOHO_U_VALUE_LINE)
        evidence = [attached_candidate("Target U Value", "0.17 W/m\u00b2K", SOHO_U_VALUE_LINE, role="achieved")]
        scalar = "0.18"
    else:
        other = SOHO_U_VALUE_LINE.replace("0.18", "0.15")
        manifest = [source("asset:1:attachment:0", SOHO_U_VALUE_LINE + "\n" + other)]
        evidence = [candidate("Target U Value", "0.17 W/m\u00b2K", SOHO_U_VALUE_LINE, role="achieved")]
        scalar = "0.17 W/m\u00b2K" if case == "achieved_value" else "0.18"
        if case == "withdrawn_present":
            evidence.append(candidate("Target U Value", "0.18", SOHO_U_VALUE_LINE, role="withdrawn"))
        elif case == "competing_target":
            evidence.append(candidate("Target U Value", "0.14 W/m\u00b2K", other, role="achieved", scope="Roof 2"))
    result = parameters(target_u_value=scalar, specification_evidence=evidence)

    repair_literal_u_value_citations(result, manifest)

    assert not any(e.role == "requested" for e in result.specification_evidence)
    assert not result._evidence_repairs

