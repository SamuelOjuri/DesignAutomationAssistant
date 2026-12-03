from __future__ import annotations

from dataclasses import asdict, dataclass, field
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import logging
import time
from pathlib import Path
from typing import Protocol, Sequence
from zoneinfo import ZoneInfo

from ..design_processing_inputs import DownloadedDesignEmailAsset
from .email_extraction import (
    AttachmentTextExtractor,
    email_body_record,
    extract_text_from_email,
    process_email_content,
)
from .parameter_extraction import (
    DesignParameterExtraction,
    QueryLlm,
    extract_parameters,
    extract_project_name_from_content,
)
from .source_documents import (
    IncompleteSourceExtraction, MAX_CONTEXT_CHARS, archive_file_records, extract_source_records,
    source_failure_details, source_record,
)
from .source_analysis_failures import SourceAnalysisReviewRequired
from .source_context import bounded_source_contexts, source_context_review
from ..specification_semantics import (
    COMPLETE_SOURCE_STATUSES, MISSING_CLIENT_EMAIL_REVIEW_STATUS, SpecificationEvidence, canonical_label, missing,
)
from ..source_progress import SourceProgress
from ..specification_request_context import (
    email_messages, internal_address, select_client_request,
)
from ..source_text import require_json_safe_text
from ..specification_intent import build_request_intent, reason_for_change

logger = logging.getLogger(__name__)
WITHHELD_EVIDENCE_SOURCE = "Review required - unverified evidence withheld"


class LegacyAnalysisClient(AttachmentTextExtractor, Protocol):
    def extract_design_parameters(self, context: str) -> DesignParameterExtraction: ...

    def query_llm(self, context: str, query: str) -> str: ...


@dataclass(frozen=True, slots=True)
class EmailContentAudit:
    asset_id: str
    filename: str
    content_sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class LegacyAnalysisResult:
    parameters: dict[str, str]
    sources: dict[str, str]
    project_name: str
    email_content_audit: tuple[EmailContentAudit, ...]
    extracted_text_sha256: str
    performance_parameters: dict[str, str | None] = field(default_factory=dict)
    specification_evidence: tuple[dict, ...] = ()
    specification_assessed_fields: tuple[str, ...] = ()
    source_manifest: tuple[dict, ...] = ()
    specification_request_notes: tuple[dict, ...] = ()
    specification_evidence_repairs: tuple[dict, ...] = ()
    specification_withheld_evidence: tuple[dict, ...] = ()
    specification_withheld_request_notes: tuple[dict, ...] = ()
    specification_request_intent: dict = field(default_factory=dict)
    stage_timings: dict[str, float] = field(default_factory=dict)


def analyze_downloaded_email_assets(
    downloaded_assets: Sequence[DownloadedDesignEmailAsset],
    *,
    client: LegacyAnalysisClient,
    on_progress=None,
) -> LegacyAnalysisResult:
    if not downloaded_assets:
        raise ValueError("at least one downloaded Email asset is required")
    started = time.monotonic()
    stage_timings = {}

    all_text = ""
    first_email_text = ""
    audits: list[EmailContentAudit] = []
    manifest = []
    supplementary_records = []
    supplementary_assets = []
    parsed_assets = []
    progress = SourceProgress(on_progress)
    for downloaded in downloaded_assets:
        progress.record({"sourceId": f"asset:{downloaded.source.asset_id}" + (
            ":body" if downloaded.source.filename.lower().endswith((".eml", ".msg")) else ""), "status": "pending"})
    for downloaded in downloaded_assets:
        if not downloaded.source.filename.lower().endswith((".eml", ".msg")):
            # Supplementary files are validated by their reader below. This
            # lets an oversized ZIP be hashed in bounded chunks for review
            # rather than loading its full contents into memory before referral.
            supplementary_assets.append(downloaded)
            continue
        content = Path(downloaded.temp_path).read_bytes()
        actual_digest = hashlib.sha256(content).hexdigest()
        if actual_digest != downloaded.content_sha256:
            raise ValueError(
                f"downloaded Email asset {downloaded.source.asset_id} hash changed on disk"
            )
        if len(content) != downloaded.size_bytes:
            raise ValueError(
                f"downloaded Email asset {downloaded.source.asset_id} size changed on disk"
            )
        try:
            metadata = {}
            header, body, attachments, inline_images = process_email_content(
                content, downloaded.source.filename, source_metadata=metadata)
        except Exception as exc:
            manifest.append(source_record(f"asset:{downloaded.source.asset_id}", downloaded.source.filename, content,
                                          source_type="email_body", status="failed:" + type(exc).__name__,
                                          error=source_failure_details(exc)))
            progress.record({**manifest[-1], "sourceId": f"asset:{downloaded.source.asset_id}:body"})
            continue
        raw_date = next((line[6:] for line in header.splitlines() if line.startswith("Date: ")), "")
        try:
            request_time = parsedate_to_datetime(raw_date)
            if request_time.tzinfo is None:
                request_time = request_time.replace(tzinfo=timezone.utc)
            request_time = request_time.astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError, OverflowError):
            request_time = None  # Upload time is not the date of the request.
        parsed_assets.append((request_time or "", downloaded.source.asset_id, downloaded, header, body, attachments, inline_images, metadata))
    client_request = None
    if not manifest:
        unreadable_dates = [f"asset:{asset_id}:body" for request_time, asset_id, *_ in parsed_assets if not request_time]
        if len(parsed_assets) > 1 and unreadable_dates:
            raise SourceAnalysisReviewRequired("Multiple email requests have unreadable sent dates; chronology requires review",
                code="unreadable_request_date", source_ids=unreadable_dates)
        # The chronology check reads only the original top-level message headers
        # and bodies. Resolve it before transcribing any attachments.
        client_request = select_client_request([
            email_body_record(f"{header}\n{body}", f"asset:{asset_id}:body", observed_at=request_time or None,
                              source_metadata=metadata)
            for request_time, asset_id, _, header, body, _, _, metadata in parsed_assets
        ])

    def read_supplementary(downloaded):
        records = archive_file_records(downloaded.temp_path, downloaded.source.filename, client,
            source_id=f"asset:{downloaded.source.asset_id}",
            file_extension=getattr(downloaded.source, "file_extension", None),
            expected_sha256=downloaded.content_sha256, expected_size=downloaded.size_bytes,
            on_source=progress.record)
        if records is not None:
            return records
        content = Path(downloaded.temp_path).read_bytes()
        if hashlib.sha256(content).hexdigest() != downloaded.content_sha256 or len(content) != downloaded.size_bytes:
            raise ValueError("Downloaded source changed before transcription")
        return extract_source_records(content, downloaded.source.filename, client,
            source_id=f"asset:{downloaded.source.asset_id}",
            file_extension=getattr(downloaded.source, "file_extension", None), on_source=progress.record)

    def read_email(entry):
        request_time, _, downloaded, header, body, attachments, inline_images, metadata = entry
        records = []
        try:
            text = extract_text_from_email(f"{header}\n{body}", attachments, extractor=client,
                inline_images=inline_images, manifest=records, source_prefix=f"asset:{downloaded.source.asset_id}",
                observed_at=request_time or None, source_metadata=metadata, on_source=progress.record,
                allow_large_context=True)
        except IncompleteSourceExtraction:
            text = None
        return text, records

    # Independent top-level sources overlap; source IDs and chronological output
    # remain deterministic. ZIP budgets remain local to each archive traversal.
    completed = {}
    with ThreadPoolExecutor(max_workers=max(1, min(getattr(client, "max_attachment_workers", 4), len(downloaded_assets)))) as pool:
        futures = {pool.submit(read_supplementary, downloaded): ("supplementary", index)
                   for index, downloaded in enumerate(supplementary_assets)}
        futures.update({pool.submit(read_email, entry): ("email", index) for index, entry in enumerate(parsed_assets)})
        for future in as_completed(futures):
            completed[futures[future]] = future.result()
    for index in range(len(supplementary_assets)):
        records = completed[("supplementary", index)]
        manifest.extend(records)
        supplementary_records.extend(records)
    # Display chronologically. ID is only a stable tie-breaker, never recency.
    for request_time, _, downloaded, header, body, attachments, inline_images, metadata in sorted(parsed_assets, key=lambda entry: (entry[0], int(entry[1]))):
        email_text = f"{header}\n{body}"
        index = next(index for index, entry in enumerate(parsed_assets) if entry[2] is downloaded)
        extracted, records = completed[("email", index)]
        manifest.extend(records)
        if extracted is None:
            continue
        all_text += (
            f"\n\nEMAIL FILE: {downloaded.source.filename}\n"
            f"{extracted}\n{'=' * 50}\n"
        )
        first_email_text = email_text  # Most recent request for title extraction.
        audits.append(
            EmailContentAudit(
                asset_id=downloaded.source.asset_id,
                filename=downloaded.source.filename,
                content_sha256=downloaded.content_sha256,
                size_bytes=downloaded.size_bytes,
            )
        )

    if any(source["status"] not in COMPLETE_SOURCE_STATUSES for source in manifest):
        raise IncompleteSourceExtraction(manifest)
    files_only = not any(downloaded.source.filename.lower().endswith((".eml", ".msg"))
                         for downloaded in downloaded_assets)
    if files_only:
        # This is an application-authored absence marker, not a synthetic email
        # or a source of requester/date evidence. Actual file identities remain
        # separately recorded in the same immutable input inventory.
        missing_email_source = source_record("request:missing-client-email", "Client email", b"",
            source_type="request_context", status=MISSING_CLIENT_EMAIL_REVIEW_STATUS)
        manifest.append(missing_email_source)
        progress.record(missing_email_source)
    if not any(source["status"] == "read" for source in manifest):
        # Every source was skipped or referred for review. Extraction would have
        # no evidence, and unchanged inputs produce the same result on retry.
        raise IncompleteSourceExtraction(manifest)
    for record in supplementary_records:
        if record["status"] == "read":
            all_text += f"\nSOURCE ID: {record['sourceId']}\nFILE: {record['filename']}\nATTACHMENT CONTENT:\n{record['text']}\n"

    stage_timings["reading_sources_seconds"] = round(time.monotonic() - started, 3)
    internal_only = bool(parsed_assets) and all(
        (messages := email_messages(entry[3])) and internal_address(messages[0]["sender"])
        for entry in parsed_assets
    ) and client_request is None
    extract_with_manifest = getattr(client, "extract_design_parameters_with_manifest", None)
    progress.phase("extracting_fields")
    extracting_started = time.monotonic()
    batched = len(all_text) > MAX_CONTEXT_CHARS
    if batched:
        extract_batches = getattr(client, "extract_design_parameters_batches", None)
        if extract_batches is None:
            raise source_context_review(manifest, limit=MAX_CONTEXT_CHARS, character_count=len(all_text), batch_limit=1)
        contexts = bounded_source_contexts(manifest, limit=MAX_CONTEXT_CHARS, character_count=len(all_text))
        structured_parameters = extract_batches(contexts, manifest)
    else:
        structured_parameters = (extract_with_manifest(all_text, manifest) if extract_with_manifest
                                 else client.extract_design_parameters(all_text))
    stage_timings["extracting_fields_seconds"] = round(time.monotonic() - extracting_started, 3)
    dated_requests = [entry for entry in parsed_assets if entry[0]]

    def drop_withheld(fields):
        # Header-derived or policy-cleared fields no longer rest on the withheld claim.
        structured_parameters._withheld_evidence = [
            entry for entry in structured_parameters._withheld_evidence if entry["field"] not in fields]

    if client_request:
        from ..performance_specification_evidence import resolve_email_evidence
        from ..specification_recovery import extraction_payload
        # The same context governs model validation, persisted raw fields and CAD.
        if structured_parameters.specification_evidence:
            resolved, _, _ = resolve_email_evidence(extraction_payload(structured_parameters, manifest))
            withheld = {entry["field"] for entry in structured_parameters._withheld_evidence}
            structured_parameters.company = None if "Company" in withheld else resolved["Company"]
            structured_parameters.contact = None if "Contact" in withheld else resolved["Contact"]
        drop_withheld({"Date Received"})
        request_date = datetime.fromisoformat(client_request["sentAt"]).astimezone(
            ZoneInfo("Europe/London"))
        structured_parameters.date_received = request_date.strftime("%d %b %Y")
        structured_parameters.hour_received = request_date.strftime("%H:%M")
        structured_parameters.specification_evidence = [
            e for e in structured_parameters.specification_evidence if e.field != "Date Received"
        ] + [SpecificationEvidence(
            field="Date Received", value=structured_parameters.date_received,
            source_id=client_request["sourceId"], location="selected client request header",
            snippet=client_request["headerSnippet"], scope=None, issuer=None, role="requested",
            request_role=client_request["requestRole"], message_date=client_request["sentDate"],
            rationale="Client-request context shared by Company, Contact and Date Received",
        )]
    elif dated_requests and not internal_only:
        latest = max(dated_requests, key=lambda entry: (entry[0], int(entry[1])))
        timestamp, asset_id, _, header, _, _, _, _ = latest
        request_date = parsedate_to_datetime(next(line[6:] for line in header.splitlines() if line.startswith("Date: ")))
        drop_withheld({"Date Received"})
        structured_parameters.date_received = request_date.strftime("%d %b %Y")
        structured_parameters.hour_received = request_date.strftime("%H:%M")
        structured_parameters.specification_evidence = [
            e for e in structured_parameters.specification_evidence if e.field != "Date Received"
        ] + [SpecificationEvidence(
            field="Date Received", value=structured_parameters.date_received,
            source_id=f"asset:{asset_id}:body", location="outer request Date header",
            snippet=next(line for line in header.splitlines() if line.startswith("Date: ")),
            scope=None, issuer=None, role="requested",
            request_role="direct_request",
            rationale="Latest actual outer request timestamp; earlier forwarded dates and upload times excluded",
        )]
    elif internal_only or files_only:
        structured_parameters.date_received = structured_parameters.hour_received = None
        structured_parameters.company = structured_parameters.contact = None
        structured_parameters.specification_evidence = [
            e for e in structured_parameters.specification_evidence if e.field not in {"Company", "Contact", "Date Received"}]
        drop_withheld({"Company", "Contact", "Date Received"})
    parameters = extract_parameters(
        all_text,
        extracted_parameters=structured_parameters,
    )
    if internal_only or files_only:
        parameters["Date Received"] = parameters["Hour Received"] = "Not provided"
    query_llm: QueryLlm = client.query_llm
    title_started = time.monotonic()
    project_name = None
    if structured_parameters.specification_evidence:
        from ..performance_specification_evidence import resolve_email_evidence
        from ..specification_recovery import extraction_payload
        verified, _, issues = resolve_email_evidence(extraction_payload(structured_parameters, manifest))
        if not missing(verified.get("Drawing Title")) and "Drawing Title" not in issues:
            project_name = verified["Drawing Title"]
    if not project_name:
        title_context = all_text
        if batched:
            title_context = client_request["text"] if client_request else first_email_text
            if not title_context or len(title_context) > MAX_CONTEXT_CHARS:
                raise SourceAnalysisReviewRequired("Large source bundle has no verified project title; review required",
                    code="combined_source_title_missing", scope="item", character_count=len(all_text))
        project_name = extract_project_name_from_content(first_email_text, title_context, query_llm=query_llm)
    if not project_name:
        raise ValueError("project-name extraction returned no title")
    stage_timings["project_title_seconds"] = round(time.monotonic() - title_started, 3)
    stage_timings["analysis_seconds"] = round(time.monotonic() - started, 3)
    logger.info("analysis_stage_timings %s", stage_timings)
    sources = {parameter: "Provided Files" if files_only else "Email Content" for parameter in parameters}
    withheld_fields = {entry["field"] for entry in structured_parameters._withheld_evidence}
    for parameter in parameters:
        if canonical_label(parameter) in withheld_fields:
            sources[parameter] = WITHHELD_EVIDENCE_SOURCE
    intent = build_request_intent(manifest, structured_parameters.specification_request_intent)
    parameters["Reason for Change"] = reason_for_change(intent)
    sources["Reason for Change"] = "Reviewer classification required" if files_only else "AI recommendation from Email Context"

    result = LegacyAnalysisResult(
        parameters=parameters,
        sources=sources,
        project_name=project_name,
        email_content_audit=tuple(audits),
        extracted_text_sha256=hashlib.sha256(all_text.encode("utf-8")).hexdigest(),
        performance_parameters={
            **structured_parameters.as_canonical_parameters(),
            "Date Received": None if internal_only or files_only else parameters["Date Received"],
            "Bauder Roof Num": structured_parameters.bauder_roof_num,
        },
        specification_evidence=tuple(e.model_dump() for e in structured_parameters.specification_evidence),
        specification_request_notes=tuple(n.model_dump() for n in structured_parameters.specification_request_notes),
        specification_evidence_repairs=tuple(structured_parameters._evidence_repairs),
        specification_withheld_evidence=tuple(structured_parameters._withheld_evidence),
        specification_withheld_request_notes=tuple(structured_parameters._withheld_request_notes),
        specification_request_intent=intent.model_dump(mode="json"),
        specification_assessed_fields=tuple(structured_parameters.specification_assessed_fields),
        source_manifest=tuple(manifest),
        stage_timings=stage_timings,
    )
    require_json_safe_text(asdict(result))
    return result
