from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import signal
import tempfile
import threading
from types import SimpleNamespace
import uuid

from google.genai import types
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app.config import settings
from backend.app.db import Base
from backend.app.models import (
    DesignProcessingArtifact,
    DesignProcessingItem,
    DesignProcessingJob,
)
from backend.app.monday_client import MondayProjectBoardItem, MondayProjectSearchResult
from backend.app.services.auto_sync import utc_now
from backend.app.services import design_processing_pipeline, design_processing_worker
from backend.app.services.ai_data_report import render_ai_data_pdf
from backend.app.services.design_processing_inputs import (
    DownloadedDesignEmailAsset,
    DesignEmailAsset,
    DesignProcessingTargetSnapshot,
    compute_design_input_revision,
)
from backend.app.services.design_processing_queue import queue_design_processing_snapshot
from backend.app.services.design_processing_state import ProcessingIdentity
from backend.app.services.design_processing_target import DesignProcessingTargetMismatch
from backend.app.services.legacy_enquiry.analysis import analyze_downloaded_email_assets
from backend.app.services.legacy_enquiry.formatting import build_ai_data_csv_bytes
from backend.app.services.legacy_enquiry.llm import LegacyGeminiClient
from backend.app.services.legacy_enquiry.matching import match_projects
from backend.app.services.legacy_enquiry.parameter_extraction import (
    CANONICAL_PARAMETER_ORDER,
    DesignParameterExtraction,
    PARAMETER_EXTRACTION_PROMPT,
    extract_parameters,
)
from backend.app.services.design_processing_worker import (
    claim_due_analysis_jobs,
    recover_expired_analysis_leases,
    run_worker_once,
)


WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_ROOT = Path(__file__).parent / "fixtures" / "legacy_enquiry" / "v1"
BOARD_ID = "1882196103"
GROUP_ID = "group_mkpbd6vy"
ITEM_ID = "2657106977"


@pytest.fixture()
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


@pytest.fixture()
def golden():
    return (
        json.loads((FIXTURE_ROOT / "input.json").read_text(encoding="utf-8")),
        json.loads((FIXTURE_ROOT / "expected.json").read_text(encoding="utf-8")),
    )


def test_legacy_gemini_client_uses_thinking_level_without_sampling_parameters():
    captured = {}

    def generate_content(model, contents, config):
        captured.update(model=model, contents=contents, config=config)
        return SimpleNamespace(text="Project Name: Test")

    client = LegacyGeminiClient(
        "gemini-3.8-flash",
        thinking_level="medium",
        generate_content=generate_content,
    )

    assert client.query_llm("email context", "extract project") == "Project Name: Test"
    config = captured["config"]
    assert captured["model"] == "gemini-3.8-flash"
    assert config.thinking_config.thinking_level == types.ThinkingLevel.MEDIUM
    assert config.temperature is None
    assert config.top_p is None
    assert config.top_k is None
    assert config.candidate_count is None
    assert config.thinking_config.thinking_budget is None


@pytest.mark.parametrize("model", ["gemini-3.8-flash", "models/gemini-3.8-flash"])
def test_legacy_gemini_client_rejects_minimal_thinking_for_gemini_38(model):
    with pytest.raises(ValueError, match="gemini-3.8-flash.*minimal"):
        LegacyGeminiClient(model, thinking_level="minimal")


def test_legacy_gemini_client_preserves_other_model_thinking_configuration():
    client = LegacyGeminiClient("gemini-3.5-flash", thinking_level="minimal")

    assert client.generation_config.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL


def test_parameter_extraction_uses_schema_and_keeps_overlapping_fields_separate():
    payload = {
        name: None for name in DesignParameterExtraction.model_fields if not name.startswith("specification_")
    }
    payload.update(
        specification_evidence=[], specification_assessed_fields=[],
        fall_of_tapered=(
            "Not provided (The document states that a 1:80 fall for gutters will not "
            "be achieved, but does not specify a target fall for the tapered insulation "
            "scheme itself)."
        ),
        tapered_insulation=None,
        scale="1:100",
        page_size="A1",
        bauder_contract_number="B123456",
        bauder_roof_num="007",
        membrane="SBS modified bitumen",
        vcl="BauderTEC KSA DUO",
    )
    from backend.app.services.specification_semantics import FIELD_DEFINITIONS, missing
    payload["specification_assessed_fields"] = list(FIELD_DEFINITIONS)
    payload["specification_evidence"] = [
        {"field": label, "value": payload[label.lower().replace(" ", "_")], "source_id": "email:body",
         "location": "body", "snippet": str(payload[label.lower().replace(" ", "_")]),
         "scope": None, "issuer": None, "role": "requested", "rationale": "Explicit source fact"}
        for label in FIELD_DEFINITIONS if not missing(payload.get(label.lower().replace(" ", "_")))
    ]
    captured = {}

    def generate_content(model, contents, config):
        captured.update(model=model, contents=contents, config=config)
        return SimpleNamespace(text=json.dumps(payload), parsed=None)

    client = LegacyGeminiClient(
        "gemini-3.8-flash",
        thinking_level="medium",
        generate_content=generate_content,
    )
    extracted = client.extract_design_parameters("email and attachment content")
    parameters = extract_parameters("", extracted_parameters=extracted)
    assert extracted.bauder_roof_num == "007"
    assert "Bauder Roof Num" not in parameters  # Historical CSV contract is preserved.

    assert parameters["Fall of Tapered"].endswith("scheme itself).")
    assert parameters["Tapered Insulation"] == "Not provided"
    assert parameters["Scale"] == "1:100"
    assert parameters["Page Size"] == "A1"
    assert parameters["Bauder Contract Number"] == "B123456"
    assert parameters["Membrane"] == "SBS modified bitumen"
    assert parameters["VCL"] == "BauderTEC KSA DUO"
    csv_content = build_ai_data_csv_bytes(parameters).decode("utf-8")
    assert "Tapered Insulation,Not provided" in csv_content
    assert "Tapered Insulation,scheme itself)." not in csv_content
    assert "Scale,1:100" in csv_content
    assert "Page Size,A1" in csv_content
    assert "Bauder Contract Number,B123456" in csv_content
    assert "Membrane,SBS modified bitumen" in csv_content
    assert "VCL,BauderTEC KSA DUO" in csv_content
    pdf_content = render_ai_data_pdf(parameters)
    assert pdf_content.startswith(b"%PDF")
    assert b"(Scale)" in pdf_content
    assert b"(1:100)" in pdf_content
    assert b"(Bauder Contract Number)" in pdf_content
    config = captured["config"]
    assert captured["model"] == "gemini-3.8-flash"
    assert config.response_mime_type == "application/json"
    from backend.app.services.gemini_schema import gemini_response_schema
    assert config.response_json_schema == gemini_response_schema(DesignParameterExtraction)
    assert "maxItems" not in config.response_json_schema["properties"]["specification_evidence"]
    assert DesignParameterExtraction.model_json_schema()["properties"]["specification_evidence"]["maxItems"] == 512
    schema_properties = config.response_json_schema["properties"]
    assert list(schema_properties).index("drawing_title") < list(
        schema_properties
    ).index("drawing_reference")
    assert schema_properties["drawing_reference"]["description"] == FIELD_DEFINITIONS["Drawing Reference"]
    assert "AB12345_26.01 - A" in schema_properties["drawing_reference"]["description"]
    assert schema_properties["revision"]["description"] == FIELD_DEFINITIONS["Revision"]
    assert "future" in schema_properties["revision"]["description"]
    assert CANONICAL_PARAMETER_ORDER.index("Drawing Title") < (
        CANONICAL_PARAMETER_ORDER.index("Drawing Reference")
    )
    assert config.thinking_config.thinking_level == types.ThinkingLevel.MEDIUM
    assert config.temperature is None
    assert config.top_p is None
    assert config.top_k is None
    assert config.candidate_count is None


def test_reason_for_change_remains_in_csv_schema_but_not_llm_prompt():
    assert len(CANONICAL_PARAMETER_ORDER) == 21
    assert "Reason for Change" in CANONICAL_PARAMETER_ORDER
    assert "Reason for Change" not in PARAMETER_EXTRACTION_PROMPT
    assert CANONICAL_PARAMETER_ORDER[-5:] == (
        "Scale",
        "Page Size",
        "Bauder Contract Number",
        "Membrane",
        "VCL",
    )


def _snapshot(golden_input, *, name: str = "Human enquiry name", revision=None):
    source_path = WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]
    asset = DesignEmailAsset(
        asset_id="300",
        filename=source_path.name,
        file_extension="msg",
        size=source_path.stat().st_size,
        created_at="2026-01-30T15:45:07Z",
        download_url="https://monday.invalid/private/300",
        download_requires_auth=True,
    )
    return DesignProcessingTargetSnapshot(
        board_id=BOARD_ID,
        item_id=ITEM_ID,
        group_id=GROUP_ID,
        item_state="active",
        name=name,
        email_assets=(asset,),
        input_revision=revision or compute_design_input_revision((asset,)),
    )


def _project_items(golden_input):
    result = []
    for row in golden_input["matching"]["items"]:
        columns = {column["id"]: column.get("text") for column in row["column_values"]}
        result.append(
            MondayProjectBoardItem(
                item_id=str(row["id"]),
                project_reference=row["name"],
                project_title=columns.get("text3__1") or row["name"],
                state=row["state"],
                created_date=columns.get("date9__1"),
            )
        )
    return tuple(result)


class FakeReadGateway:
    def __init__(self, snapshot, golden_input):
        self.snapshot = snapshot
        self.items = _project_items(golden_input)
        self.fetch_target_calls = 0
        self.mutation_calls = []

    def fetch_target(self, item_id):
        assert item_id == ITEM_ID
        self.fetch_target_calls += 1
        return self.snapshot

    def inspect_file_columns(self, item_id):
        return {}

    def fetch_project_title_candidates(self, *, exact_title=None, words=(), match_all=False, budget):
        budget.pages_read += 1
        items = tuple(item for item in self.items if item.state == "active" and (
            item.project_title.casefold() == exact_title.casefold() if exact_title is not None
            else (all if match_all else any)(word.casefold() in item.project_title.casefold() for word in words)
        ))
        return MondayProjectSearchResult(items=items, complete=True)

    def update_design_owned_columns(self, *args, **kwargs):
        self.mutation_calls.append(("update", args, kwargs))
        raise AssertionError("shadow analysis attempted a Monday mutation")

    def upload_design_file(self, *args, **kwargs):
        self.mutation_calls.append(("upload", args, kwargs))
        raise AssertionError("shadow analysis attempted a Monday upload")

    def delete_design_file(self, *args, **kwargs):
        self.mutation_calls.append(("delete", args, kwargs))
        raise AssertionError("shadow analysis attempted a Monday delete")


class FakeLegacyClient:
    max_attachment_workers = 1

    def __init__(self, golden_input):
        self.responses = golden_input["recordedResponses"]
        self.query_count = 0
        self.attachment_count = 0

    def should_batch_pdfs(self, pdf_files):
        return True

    def process_pdf_batch(self, pdf_files):
        self.attachment_count += 1
        return self.responses["attachmentExtractionText"]

    def process_pdf(self, pdf_content, filename):
        self.attachment_count += 1
        return self.responses["attachmentExtractionText"]

    def process_image(self, image_content, filename, image_type="ATTACHMENT"):
        self.attachment_count += 1
        return self.responses["attachmentExtractionText"]

    def extract_design_parameters(self, context):
        del context
        self.query_count += 1
        values = {}
        for line in self.responses["parameterExtraction"].splitlines():
            label, separator, value = line.partition(":")
            if separator:
                values[label.strip()] = value.strip()
        return DesignParameterExtraction(
            email_subject=values.get("Email Subject"),
            post_code=values.get("Post Code of Project Location"),
            drawing_reference=values.get("Drawing Reference"),
            drawing_title=values.get("Drawing Title"),
            revision=values.get("Revision"),
            date_received=values.get("Date Received"),
            hour_received=values.get("Hour Received"),
            company=values.get("Company"),
            contact=values.get("Contact"),
            surveyor=values.get("Surveyor"),
            target_u_value=values.get("Target U-Value"),
            target_min_u_value=values.get("Target Min U-Value"),
            fall_of_tapered=values.get("Fall of Tapered"),
            tapered_insulation=values.get("Tapered Insulation"),
            decking=values.get("Decking"),
            scale=values.get("Scale"),
            page_size=values.get("Page Size"),
            bauder_contract_number=values.get("Bauder Contract Number"),
            membrane=values.get("Membrane"),
            vcl=values.get("VCL"),
        )

    def query_llm(self, context, query):
        self.query_count += 1
        return (
            self.responses["parameterExtraction"]
            if query
            else self.responses["projectTitle"]
        )


class MemoryArtifactStorage:
    def __init__(self, *, fail_writes=0):
        self.objects = {}
        self.write_count = 0
        self.fail_writes = fail_writes

    def write_private(self, bucket, object_key, content, content_type):
        self.write_count += 1
        if self.fail_writes:
            self.fail_writes -= 1
            raise RuntimeError("simulated private storage outage")
        self.objects[(bucket, object_key)] = bytes(content)

    def read_private(self, bucket, object_key):
        return self.objects[(bucket, object_key)]


class SupersedingArtifactStorage(MemoryArtifactStorage):
    def __init__(self, db_session, gateway, superseding_snapshot):
        super().__init__()
        self.db_session = db_session
        self.gateway = gateway
        self.superseding_snapshot = superseding_snapshot

    def write_private(self, bucket, object_key, content, content_type):
        super().write_private(bucket, object_key, content, content_type)
        if self.write_count == 2:
            item = self.db_session.query(DesignProcessingItem).one()
            item.latest_desired_input_revision = self.superseding_snapshot.input_revision
            item.latest_desired_pipeline_version = settings.design_processing_pipeline_version
            item.supersession_requested_at = utc_now()
            self.gateway.snapshot = self.superseding_snapshot


class TransientSupersedingArtifactStorage(MemoryArtifactStorage):
    def __init__(self, db_session):
        super().__init__()
        self.db_session = db_session

    def write_private(self, bucket, object_key, content, content_type):
        super().write_private(bucket, object_key, content, content_type)
        if self.write_count == 2:
            item = self.db_session.query(DesignProcessingItem).one()
            item.latest_desired_input_revision = "transient-revision"
            item.supersession_requested_at = utc_now()


class FixtureDownloader:
    def __init__(self, source_path):
        self.source_path = source_path
        self.call_count = 0

    def __call__(self, asset, access_token):
        assert access_token == "test-token"
        self.call_count += 1
        content = self.source_path.read_bytes()
        temporary = tempfile.NamedTemporaryFile(delete=False, suffix=".msg")
        temporary.write(content)
        temporary.close()
        return SimpleNamespace(
            temp_path=temporary.name,
            content_type="application/vnd.ms-outlook",
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
        )


def _queue(db_session, snapshot):
    now = utc_now()
    result = queue_design_processing_snapshot(
        db_session,
        snapshot,
        trigger_type="phase5_test",
        mode="shadow",
        pipeline_version=settings.design_processing_pipeline_version,
        expected_board_id=BOARD_ID,
        expected_group_id=GROUP_ID,
        now=now,
    )
    db_session.commit()
    return result


def _run_shadow(db_session, golden_input, *, storage=None):
    snapshot = _snapshot(golden_input)
    gateway = FakeReadGateway(snapshot, golden_input)
    client = FakeLegacyClient(golden_input)
    source_path = WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]
    downloader = FixtureDownloader(source_path)
    storage = storage or MemoryArtifactStorage()
    result = run_worker_once(
        db_session,
        worker_id="phase5-worker",
        access_token="test-token",
        gateway=gateway,
        analysis_client=client,
        artifact_storage=storage,
        downloader=downloader,
        mode="shadow",
        claim_limit=1,
        recover_leases=False,
        heartbeat_interval_seconds=0,
    )
    return result, gateway, client, downloader, storage


def test_attachment_read_failure_retains_manifest_and_schedules_extraction_retry(db_session, golden, monkeypatch, caplog):
    monkeypatch.setenv("RENDER_GIT_COMMIT", "a" * 40)
    golden_input, _ = golden
    _queue(db_session, _snapshot(golden_input))
    def fail(*args):
        raise TimeoutError("attachment service unavailable")
    monkeypatch.setattr(FakeLegacyClient, "process_pdf", fail)
    result, gateway, client, _, storage = _run_shadow(db_session, golden_input)
    job = db_session.query(DesignProcessingJob).one()
    assert result.retry_wait == 1
    assert job.status == "retry_wait"
    manifest = job.result_json["sourceExtractionFailure"]
    assert any(source["status"] == "failed:TimeoutError" for source in manifest)
    assert any(source["sourceType"] == "email_body" and source["status"] == "read" for source in manifest)
    assert client.query_count == 0 and not storage.objects
    failure_log = next(record.getMessage() for record in caplog.records if "failed runtime=" in record.getMessage())
    runtime = json.loads(failure_log.split("runtime=", 1)[1])
    assert runtime["worker_id"] == "phase5-worker"
    assert runtime["pipeline_revision"] == "output-v22"
    assert runtime["commit"] == "a" * 12 and runtime["pid"] > 0
    assert "test-token" not in failure_log


@pytest.mark.parametrize("transient_sibling", [False, True])
def test_permanent_source_rejection_fails_without_retry_and_is_not_requeued(
        db_session, golden, monkeypatch, transient_sibling):
    # Render jobs 65d14c7f/ecc45db0 (491 MiB ZIP) and e3e10183 (128-byte MacBinary
    # stub) repeated the same byte-level rejection on all three attempts.
    from backend.app.services.legacy_enquiry.source_documents import SourceDocumentError
    golden_input, _ = golden
    snapshot = _snapshot(golden_input)
    _queue(db_session, snapshot)
    calls = []

    def fail(*args):
        calls.append(args)
        if transient_sibling and len(calls) > 1:
            raise TimeoutError("attachment service unavailable")
        raise SourceDocumentError("unreadable_pdf", "PDF could not be read; supply a valid PDF export.")
    monkeypatch.setattr(FakeLegacyClient, "process_pdf", fail)
    result, _, client, _, storage = _run_shadow(db_session, golden_input)
    job = db_session.query(DesignProcessingJob).one()
    assert job.attempt_count == 1 and client.query_count == 0 and not storage.objects
    codes = {source.get("error", {}).get("code") for source in job.result_json["sourceExtractionFailure"]}
    assert "unreadable_pdf" in codes
    if transient_sibling:
        # Another source's provider failure can still succeed on a later attempt.
        assert len(calls) > 1 and (result.retry_wait, job.status) == (1, "retry_wait")
        return
    assert (result.failed, result.retry_wait, job.status) == (1, 0, "failed")
    queued = _queue(db_session, snapshot)
    assert (queued.outcome, queued.readiness) == ("ignored", "attempts_exhausted")
    assert db_session.query(DesignProcessingJob).count() == 1


def test_evidence_failure_retains_private_replay_payload_on_job(db_session, golden, monkeypatch):
    from backend.app.services.specification_failures import SpecificationEvidenceError
    golden_input, _ = golden
    _queue(db_session, _snapshot(golden_input))
    details = {"fieldIssues": {"Company": "Unverified"}, "extraction": {"sourceManifest": []}}
    def fail(*args, **kwargs):
        raise SpecificationEvidenceError("Evidence recovery unresolved", details)
    monkeypatch.setattr(FakeLegacyClient, "extract_design_parameters", fail)
    result, _, _, _, storage = _run_shadow(db_session, golden_input)
    job = db_session.query(DesignProcessingJob).one()
    assert result.retry_wait == 1 and not storage.objects
    assert job.result_json["specificationEvidenceFailure"] == details
    assert job.last_error == "Evidence recovery unresolved"


def _running_failure_log_job(db, *, attempts=3, execution_kind="analysis"):
    now = utc_now()
    identity = ProcessingIdentity("failure-log-revision", settings.design_processing_pipeline_version)
    item = DesignProcessingItem(board_id=BOARD_ID, item_id=ITEM_ID, state="processing",
        latest_desired_input_revision=identity.input_revision,
        latest_desired_pipeline_version=identity.pipeline_version, warnings_json=[])
    job = DesignProcessingJob(id=uuid.uuid4(), board_id=BOARD_ID, item_id=ITEM_ID,
        trigger_type="test", execution_kind=execution_kind,
        execution_input_revision=identity.input_revision,
        execution_pipeline_version=identity.pipeline_version, status="running", stage="extracting",
        attempt_count=attempts, readiness_check_count=0, max_attempts=3, locked_by="log-test",
        locked_at=now - timedelta(hours=2), heartbeat_at=now - timedelta(hours=2),
        scheduled_for=now - timedelta(hours=2))
    db.add_all([item, job])
    db.commit()
    return job


def _terminal_failure_events(caplog):
    return [json.loads(record.getMessage().split("design_processing_event=", 1)[1])
        for record in caplog.records if "design_processing_event=" in record.getMessage()
        and '"event":"analysis_failed"' in record.getMessage()]


@pytest.mark.parametrize("attempts,permanent,outcome", [
    (3, False, "failed"), (1, False, "retry_wait"), (1, True, "failed"),
])
def test_analysis_failure_logs_exhaustion_only_after_final_attempt(
    db_session, caplog, attempts, permanent, outcome,
):
    job = _running_failure_log_job(db_session, attempts=attempts)
    manifest = [{"status": "failed:SourceDocumentError", "filename": "private-source.pdf",
        "error": {"stage": "source_document", "code": "unreadable_pdf"}}] if permanent else None
    assert design_processing_worker._record_execution_failure(db_session, job.id,
        worker_id="log-test", error="private source text and token", now=utc_now(),
        source_manifest=manifest) == outcome
    events = _terminal_failure_events(caplog)
    assert job.status == outcome
    if outcome == "retry_wait":
        assert events == []
    else:
        assert len(events) == 1
        event = events[0]
        assert event["board_id"] == BOARD_ID and event["item_id"] == ITEM_ID
        assert event["job_id"] == str(job.id) and event["stage"] == "extracting"
        assert event["attempt_count"] == attempts and event["max_attempts"] == 3
        assert event["automatic_retries_exhausted"] == (attempts == 3)
        assert event["message"] == ("Analysis failed & automatic retries exhausted" if attempts == 3
            else "Analysis failed & source rejection is permanent")
    assert "private source" not in caplog.text and "private-source.pdf" not in caplog.text


def test_source_review_stops_retries_until_input_changes(db_session, caplog):
    job = _running_failure_log_job(db_session, attempts=1)
    source_review = {"code": "combined_source_text_limit", "character_count": 600_000}
    assert design_processing_worker._record_execution_failure(
        db_session, job.id, worker_id="log-test", error="Combined source text requires review",
        now=utc_now(), source_review=source_review,
    ) == "failed"
    assert job.attempt_count == 1
    assert job.result_json["sourceAnalysisReview"] == source_review
    [event] = _terminal_failure_events(caplog)
    assert event["source_analysis_review"] == source_review
    assert not event["automatic_retries_exhausted"]

    asset = DesignEmailAsset(
        asset_id="300", filename="request.eml", file_extension="eml", size=100,
        created_at="2026-11-27T09:00:00Z", download_url="https://monday.invalid/private/300",
        download_requires_auth=True,
    )
    snapshot = DesignProcessingTargetSnapshot(
        board_id=BOARD_ID, item_id=ITEM_ID, group_id=GROUP_ID, item_state="active",
        name="Request", email_assets=(asset,), input_revision=job.execution_input_revision,
    )
    blocked = _queue(db_session, snapshot)
    assert (blocked.outcome, blocked.readiness) == ("ignored", "attempts_exhausted")
    fresh = _queue(db_session, replace(snapshot, input_revision="new-source-revision"))
    assert fresh.outcome == "queued" and fresh.job.id != job.id


def test_terminal_analysis_failure_is_not_logged_when_commit_fails(db_session, monkeypatch, caplog):
    job = _running_failure_log_job(db_session)
    def fail_commit():
        raise RuntimeError("commit failed")
    monkeypatch.setattr(db_session, "commit", fail_commit)
    with pytest.raises(RuntimeError, match="commit failed"):
        design_processing_worker._record_execution_failure(db_session, job.id,
            worker_id="log-test", error="failure", now=utc_now())
    assert _terminal_failure_events(caplog) == []


@pytest.mark.parametrize("recover", [
    design_processing_worker.recover_expired_analysis_leases,
    design_processing_worker.recover_expired_design_processing_leases,
])
def test_exhausted_analysis_lease_logs_terminal_failure(db_session, caplog, recover):
    job = _running_failure_log_job(db_session)
    assert recover(db_session, lease_timeout_seconds=60, now=utc_now()) == 1
    assert job.status == "failed"
    events = _terminal_failure_events(caplog)
    assert len(events) == 1
    assert events[0]["message"] == "Analysis failed & automatic retries exhausted"
    assert events[0]["job_id"] == str(job.id)
    caplog.clear()
    assert recover(db_session, lease_timeout_seconds=60, now=utc_now()) == 0
    assert _terminal_failure_events(caplog) == []


def test_failed_publication_lease_does_not_log_analysis_failure(db_session, caplog):
    job = _running_failure_log_job(db_session, execution_kind="publication")
    assert design_processing_worker.recover_expired_design_processing_leases(
        db_session, lease_timeout_seconds=60, now=utc_now()) == 1
    assert job.status == "failed"
    assert _terminal_failure_events(caplog) == []


def test_allowlist_removal_during_extraction_holds_execution_without_rendering(db_session, golden, monkeypatch):
    golden_input, _ = golden
    snapshot = _snapshot(golden_input)
    monkeypatch.setattr(settings, "design_processing_mode", "allowlist")
    monkeypatch.setattr(settings, "design_processing_allowlist_item_ids", [snapshot.item_id])
    _queue(db_session, snapshot)
    client = FakeLegacyClient(golden_input)
    original = client.extract_design_parameters
    def remove_after_response(context):
        response = original(context)
        monkeypatch.setattr(settings, "design_processing_allowlist_item_ids", [])
        return response
    client.extract_design_parameters = remove_after_response
    storage = MemoryArtifactStorage()
    result = run_worker_once(db_session, worker_id="allowlist-test", access_token="test-token",
        gateway=FakeReadGateway(snapshot, golden_input), analysis_client=client, artifact_storage=storage,
        downloader=FixtureDownloader(WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]),
        recover_leases=False, heartbeat_interval_seconds=0)
    job = db_session.query(DesignProcessingJob).one()
    assert result.deferred == 1 and result.analyzed == result.published == 0
    assert job.status == "scheduled" and job.locked_by is None and job.execution_kind == "analysis"
    assert not storage.objects and db_session.query(DesignProcessingArtifact).count() == 0


def test_shadow_analysis_matches_golden_and_issues_no_monday_writes(
    db_session,
    golden,
):
    golden_input, golden_expected = golden
    queued = _queue(db_session, _snapshot(golden_input))
    assert queued.job is not None

    result, gateway, client, downloader, storage = _run_shadow(
        db_session,
        golden_input,
    )

    item = db_session.query(DesignProcessingItem).one()
    job = db_session.query(DesignProcessingJob).one()
    artifacts = db_session.query(DesignProcessingArtifact).all()
    assert result.analyzed == 1
    assert item.state == "analyzed"
    assert item.latest_analyzed_input_revision == item.latest_desired_input_revision
    assert item.latest_analyzed_pipeline_version == item.latest_desired_pipeline_version
    assert item.latest_published_input_revision is None
    expected_parameters = dict(golden_expected["extraction"]["parameters"])
    expected_parameters["Reason for Change"] = "Reviewer decision required"
    expected_parameters.update(
        {
            "Scale": "Not provided",
            "Page Size": "Not provided",
            "Bauder Contract Number": "Not provided",
            "Membrane": "Not provided",
            "VCL": "Not provided",
            # The client sent the request at 15:12; 15:45 is the internal forward.
            "Hour Received": "15:12",
        }
    )
    assert item.extracted_parameters_json["parameters"] == expected_parameters
    assert item.extracted_parameters_json["performanceParameters"]["Tapered Insulation"] == "TR27"
    assert item.extracted_parameters_json["performanceParameters"]["Bauder Roof Num"] is None
    assert item.extracted_parameters_json["sources"]["Reason for Change"] == "AI recommendation from Email Context"
    # The historical extraction and relevant candidates remain pinned. Matching
    # now also records admission rationale and bounded-lookup diagnostics.
    actual_matching = item.match_result_json["legacyDiagnostics"]
    expected_matching = golden_expected["matching"]
    for key in ("exists", "type", "similarity_score", "error"):
        assert actual_matching[key] == expected_matching[key]
    assert len(actual_matching["matches"]) == len(expected_matching["matches"])
    for actual, expected in zip(actual_matching["matches"], expected_matching["matches"], strict=True):
        assert {key: actual[key] for key in expected} == expected
        assert actual["match_kind"] == "title_similarity"
    assert {
        key: actual_matching["best_match"][key] for key in expected_matching["best_match"]
    } == expected_matching["best_match"]
    assert actual_matching["titleLookup"]["status"] == "available"
    assert actual_matching["titleLookup"]["pagesRead"] == 2
    assert actual_matching["searchDiagnostics"]["totalQualifiedCandidateCount"] == 2
    assert actual_matching["searchDiagnostics"]["truncated"] is False
    assert job.status == "completed"
    assert job.attempt_count == 1
    assert {artifact.artifact_kind for artifact in artifacts} == {
        "ai_data",
        "ai_data_pdf",
        "match_report",
    }
    assert all(artifact.status == "rendered" for artifact in artifacts)
    assert all(artifact.monday_asset_id is None for artifact in artifacts)
    assert len(storage.objects) == 3
    csv_content = next(
        content
        for (_, object_key), content in storage.objects.items()
        if object_key.endswith(".csv")
    )
    preview_pdf_content = next(
        content
        for (_, object_key), content in storage.objects.items()
        if "/AI_Data_Preview_" in object_key
    )
    match_pdf_content = next(
        content
        for (_, object_key), content in storage.objects.items()
        if "/Matched_Projects_" in object_key
    )
    legacy_csv_content = (FIXTURE_ROOT / "ai_data.csv").read_bytes()
    expected_sources = {
        parameter: "Email Content" for parameter in expected_parameters
    }
    expected_sources["Reason for Change"] = "AI recommendation from Email Context"
    expected_csv_content = build_ai_data_csv_bytes(
        expected_parameters,
        expected_sources,
    )
    assert expected_csv_content != legacy_csv_content
    assert csv_content == expected_csv_content
    assert preview_pdf_content.startswith(b"%PDF")
    assert b"(AI Data Preview)" in preview_pdf_content
    assert b"(Scale)" in preview_pdf_content
    assert b"(Not provided)" in preview_pdf_content
    assert b"Extracted Company Name \\(context only" in match_pdf_content
    assert b"Example Roofing Limited" in match_pdf_content
    assert b"Candidate TP Ref: 16771" in match_pdf_content
    assert b"Candidate TP Ref: 20442" in match_pdf_content
    assert b"Title similarity: 81.8%" in match_pdf_content
    assert b"Title similarity: 62.7%" in match_pdf_content
    assert b"Accounts" in match_pdf_content
    assert b"New Enq / Amend" in match_pdf_content
    assert b"candidate TP Ref" in match_pdf_content
    assert downloader.call_count == 1
    assert client.query_count == 2
    assert gateway.mutation_calls == []


def test_analysis_rejects_deleted_item_before_download_or_model_call(
    db_session,
    golden,
):
    golden_input, _ = golden
    active_snapshot = _snapshot(golden_input)
    _queue(db_session, active_snapshot)
    deleted_snapshot = replace(active_snapshot, item_state="deleted")
    gateway = FakeReadGateway(deleted_snapshot, golden_input)
    client = FakeLegacyClient(golden_input)
    source_path = WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]
    downloader = FixtureDownloader(source_path)
    storage = MemoryArtifactStorage()

    result = run_worker_once(
        db_session,
        worker_id="inactive-analysis-worker",
        access_token="test-token",
        gateway=gateway,
        analysis_client=client,
        artifact_storage=storage,
        downloader=downloader,
        mode="shadow",
        claim_limit=1,
        recover_leases=False,
        heartbeat_interval_seconds=0,
    )

    item = db_session.query(DesignProcessingItem).one()
    job = db_session.query(DesignProcessingJob).one()
    assert result.cancelled == 1
    assert job.status == "cancelled"
    assert item.state == "ineligible"
    assert downloader.call_count == 0
    assert client.query_count == 0
    assert client.attachment_count == 0
    assert storage.write_count == 0


def test_retry_resumes_persisted_outputs_without_repeating_gemini(db_session, golden):
    golden_input, _ = golden
    _queue(db_session, _snapshot(golden_input))
    storage = MemoryArtifactStorage(fail_writes=1)

    first, _, client, downloader, storage = _run_shadow(
        db_session,
        golden_input,
        storage=storage,
    )
    assert first.retry_wait == 1
    assert client.query_count == 2
    assert downloader.call_count == 1

    job = db_session.query(DesignProcessingJob).one()
    job.scheduled_for = utc_now() - timedelta(seconds=1)
    job.next_retry_at = job.scheduled_for
    db_session.commit()

    snapshot = _snapshot(golden_input)
    gateway = FakeReadGateway(snapshot, golden_input)
    def unexpected_download(*args, **kwargs):
        raise AssertionError("retry repeated a completed extraction download")
    second = run_worker_once(
        db_session,
        worker_id="phase5-worker-2",
        access_token="test-token",
        gateway=gateway,
        analysis_client=client,
        artifact_storage=storage,
        downloader=unexpected_download,
        mode="shadow",
        claim_limit=1,
        recover_leases=False,
        heartbeat_interval_seconds=0,
    )

    assert second.analyzed == 1
    assert client.query_count == 2
    assert db_session.query(DesignProcessingJob).one().attempt_count == 2


def test_postgres_deadlock_retries_the_same_execution_attempt(
    db_session,
    golden,
    monkeypatch,
):
    golden_input, _ = golden
    _queue(db_session, _snapshot(golden_input))
    original_pipeline = design_processing_worker.run_analysis_pipeline
    pipeline_calls = 0

    class FakeDeadlockError(Exception):
        pgcode = "40P01"

    def deadlock_once(*args, **kwargs):
        nonlocal pipeline_calls
        pipeline_calls += 1
        if pipeline_calls == 1:
            raise OperationalError("SELECT ... FOR UPDATE", {}, FakeDeadlockError())
        return original_pipeline(*args, **kwargs)

    monkeypatch.setattr(
        design_processing_worker,
        "run_analysis_pipeline",
        deadlock_once,
    )

    result, _, _, _, _ = _run_shadow(db_session, golden_input)

    assert result.analyzed == 1
    assert pipeline_calls == 2
    assert db_session.query(DesignProcessingJob).one().attempt_count == 1


@pytest.mark.parametrize("destination, completed", [("topics", False), ("completed", True)])
def test_move_during_extraction_continues_only_in_active_groups(db_session, golden, monkeypatch, destination, completed):
    monkeypatch.setattr(settings, "auto_sync_active_group_ids", "topics")
    monkeypatch.setattr(settings, "auto_sync_completed_group_id", "completed")
    golden_input, _ = golden
    snapshot = _snapshot(golden_input)
    _queue(db_session, snapshot)
    gateway = FakeReadGateway(snapshot, golden_input)

    class MovingClient(FakeLegacyClient):
        def query_llm(self, context, query):
            result = super().query_llm(context, query)
            gateway.snapshot = replace(snapshot, group_id=destination)
            return result

    source_path = WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]
    result = run_worker_once(
        db_session, worker_id="moving-worker", access_token="test-token", gateway=gateway,
        analysis_client=MovingClient(golden_input), artifact_storage=MemoryArtifactStorage(),
        downloader=FixtureDownloader(source_path), mode="enabled", claim_limit=1,
        recover_leases=False, heartbeat_interval_seconds=0,
    )
    item = db_session.query(DesignProcessingItem).one()
    jobs = db_session.query(DesignProcessingJob).order_by(DesignProcessingJob.created_at).all()
    if completed:
        assert result.cancelled == 1
        assert item.state == "ineligible"
        assert item.extracted_parameters_json is None
        assert jobs[0].last_error == "completed_folder"
        assert len(jobs) == 1
        assert db_session.query(DesignProcessingArtifact).count() == 0
    else:
        assert result.analyzed == 1
        assert item.latest_analyzed_input_revision == snapshot.input_revision
        assert jobs[0].status == "completed"
        assert jobs[1].status == "scheduled"
        assert db_session.query(DesignProcessingArtifact).count() == 3


def test_extraction_local_polls_reload_state_without_monday_reads(db_session, golden, monkeypatch):
    golden_input, _ = golden
    snapshot = _snapshot(golden_input)
    _queue(db_session, snapshot)
    gateway = FakeReadGateway(snapshot, golden_input)
    original_analysis = design_processing_pipeline.run_interruptible_analysis
    monkeypatch.setattr(settings, "design_processing_extraction_remote_validation_seconds", 30)
    poll_count = 0

    def analyze(downloaded_assets, *, check_local, remote_validation_seconds, **kwargs):
        nonlocal poll_count
        remote_reads = gateway.fetch_target_calls
        assert remote_validation_seconds == 30
        for _ in range(120):
            check_local()
            poll_count += 1
            assert not db_session.in_transaction()
        assert gateway.fetch_target_calls == remote_reads
        return original_analysis(downloaded_assets, check_local=check_local, **kwargs)

    monkeypatch.setattr(design_processing_pipeline, "run_interruptible_analysis", analyze)
    result = run_worker_once(
        db_session, worker_id="local-check-worker", access_token="test-token", gateway=gateway,
        analysis_client=FakeLegacyClient(golden_input), artifact_storage=MemoryArtifactStorage(),
        downloader=FixtureDownloader(WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]),
        mode="shadow", claim_limit=1, recover_leases=False, heartbeat_interval_seconds=0,
    )
    assert result.analyzed == 1
    assert poll_count == 120


@pytest.mark.parametrize("max_attempts,published,withhold", [
    (1, False, True),   # Final attempt and no AI Data published yet.
    (3, False, False),  # Earlier attempts still fail unverified evidence for retry.
    (1, True, False),   # A re-analysis keeps its last published AI Data instead.
])
def test_only_a_never_published_items_final_attempt_withholds_unverified_evidence(
    db_session, golden, monkeypatch, max_attempts, published, withhold,
):
    golden_input, _ = golden
    snapshot = _snapshot(golden_input)
    _queue(db_session, snapshot)
    db_session.query(DesignProcessingJob).one().max_attempts = max_attempts
    if published:
        item = db_session.query(DesignProcessingItem).one()
        item.latest_published_input_revision = "earlier-revision"
        item.latest_published_pipeline_version = settings.design_processing_pipeline_version
    db_session.commit()
    original_analysis = design_processing_pipeline.run_interruptible_analysis
    requested = []

    def analyze(downloaded_assets, *, withhold_unverified_evidence, **kwargs):
        requested.append(withhold_unverified_evidence)
        return original_analysis(downloaded_assets, **kwargs)

    monkeypatch.setattr(design_processing_pipeline, "run_interruptible_analysis", analyze)
    result = run_worker_once(
        db_session, worker_id="withhold-worker", access_token="test-token",
        gateway=FakeReadGateway(snapshot, golden_input),
        analysis_client=FakeLegacyClient(golden_input), artifact_storage=MemoryArtifactStorage(),
        downloader=FixtureDownloader(WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]),
        mode="shadow", claim_limit=1, recover_leases=False, heartbeat_interval_seconds=0,
    )
    assert result.analyzed == 1 and requested == [withhold]


def test_withheld_claims_are_persisted_logged_and_labelled_in_ai_data(db_session, golden, caplog):
    from backend.app.services.legacy_enquiry.analysis import WITHHELD_EVIDENCE_SOURCE

    golden_input, _ = golden
    snapshot = _snapshot(golden_input)
    _queue(db_session, snapshot)
    withheld = {"field": "Surveyor", "value": "Unverified surveyor",
                "reason": "Raw value is absent from the supporting excerpt"}

    class WithholdingClient(FakeLegacyClient):
        def extract_design_parameters(self, context):
            result = super().extract_design_parameters(context)
            result.surveyor = None
            result._withheld_evidence = [withheld]
            return result

    caplog.set_level(logging.WARNING, logger=design_processing_pipeline.__name__)
    result = run_worker_once(
        db_session, worker_id="withhold-worker", access_token="test-token",
        gateway=FakeReadGateway(snapshot, golden_input),
        analysis_client=WithholdingClient(golden_input), artifact_storage=MemoryArtifactStorage(),
        downloader=FixtureDownloader(WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]),
        mode="shadow", claim_limit=1, recover_leases=False, heartbeat_interval_seconds=0,
    )
    extraction = db_session.query(DesignProcessingItem).one().extracted_parameters_json
    assert result.analyzed == 1
    assert extraction["specificationWithheldEvidence"] == [withheld]
    assert extraction["parameters"]["Surveyor"] == "Not provided"
    assert extraction["sources"]["Surveyor"] == WITHHELD_EVIDENCE_SOURCE
    assert '"event":"analysis_evidence_withheld"' in caplog.text and '"fields":["Surveyor"]' in caplog.text
    assert "Unverified surveyor" not in caplog.text


@pytest.mark.parametrize("change, reason", [
    ("cancel", "lease_lost"),
    ("lease", "lease_lost"),
    ("input", "stored_identity_changed"),
    ("pipeline", "stored_identity_changed"),
    ("execution_pipeline", "pipeline_changed"),
    ("execution_kind", "execution_changed"),
    ("policy", "execution_disabled"),
])
def test_extraction_local_poll_detects_committed_changes(
    db_session, golden, monkeypatch, change, reason,
):
    golden_input, _ = golden
    snapshot = _snapshot(golden_input)
    _queue(db_session, snapshot)
    gateway = FakeReadGateway(snapshot, golden_input)
    policy_enabled = True
    detected = []

    def analyze(downloaded_assets, *, check_local, **kwargs):
        nonlocal policy_enabled
        check_local()
        assert not db_session.in_transaction()
        with sessionmaker(bind=db_session.bind)() as writer:
            item = writer.query(DesignProcessingItem).one()
            job = writer.query(DesignProcessingJob).one()
            if change == "cancel":
                job.status = "cancelled"
            elif change == "lease":
                job.locked_by = "another-worker"
            elif change == "input":
                item.latest_desired_input_revision = "revision-b"
            elif change == "pipeline":
                item.latest_desired_pipeline_version = "pipeline-v2"
            elif change == "execution_pipeline":
                item.latest_desired_pipeline_version = "pipeline-v2"
                job.execution_pipeline_version = "pipeline-v2"
            elif change == "execution_kind":
                job.execution_kind = "publication"
            elif change == "policy":
                policy_enabled = False
            writer.commit()
        remote_reads = gateway.fetch_target_calls
        with pytest.raises(DesignProcessingTargetMismatch) as error:
            check_local()
        assert error.value.reason == reason
        assert gateway.fetch_target_calls == remote_reads
        assert not db_session.in_transaction()
        detected.append(reason)
        raise error.value

    monkeypatch.setattr(design_processing_pipeline, "run_interruptible_analysis", analyze)
    run_worker_once(
        db_session, worker_id="local-check-worker", access_token="test-token", gateway=gateway,
        analysis_client=FakeLegacyClient(golden_input), artifact_storage=MemoryArtifactStorage(),
        downloader=FixtureDownloader(WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]),
        mode="shadow", execution_policy=lambda kind, item_id: policy_enabled,
        claim_limit=1, recover_leases=False, heartbeat_interval_seconds=0,
    )
    assert detected == [reason]
    assert db_session.query(DesignProcessingItem).one().extracted_parameters_json is None
    assert db_session.query(DesignProcessingArtifact).count() == 0


def test_supersession_at_final_checkpoint_never_advances_analyzed_identity(
    db_session,
    golden,
):
    golden_input, _ = golden
    original_snapshot = _snapshot(golden_input, revision="revision-a")
    superseding_snapshot = _snapshot(golden_input, revision="revision-b")
    _queue(db_session, original_snapshot)
    gateway = FakeReadGateway(original_snapshot, golden_input)
    storage = SupersedingArtifactStorage(
        db_session,
        gateway,
        superseding_snapshot,
    )
    source_path = WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]

    result = run_worker_once(
        db_session,
        worker_id="superseded-worker",
        access_token="test-token",
        gateway=gateway,
        analysis_client=FakeLegacyClient(golden_input),
        artifact_storage=storage,
        downloader=FixtureDownloader(source_path),
        mode="shadow",
        claim_limit=1,
        recover_leases=False,
        heartbeat_interval_seconds=0,
    )

    item = db_session.query(DesignProcessingItem).one()
    jobs = db_session.query(DesignProcessingJob).order_by(DesignProcessingJob.created_at).all()
    artifacts = db_session.query(DesignProcessingArtifact).all()
    assert result.cancelled == 1
    assert item.latest_desired_input_revision == "revision-b"
    assert item.latest_analyzed_input_revision is None
    assert jobs[0].status == "cancelled"
    assert jobs[0].superseded_by_revision == "revision-b"
    assert jobs[1].status == "scheduled"
    assert len(
        [job for job in jobs if job.status in {"scheduled", "running", "retry_wait"}]
    ) == 1
    # Stop before the third artifact after detecting the changed source.
    assert len(artifacts) == 2
    assert {artifact.input_revision for artifact in artifacts} == {"revision-a"}
    assert all(artifact.status == "rendered" for artifact in artifacts)


def test_transient_stored_supersession_retries_current_execution(
    db_session,
    golden,
):
    golden_input, _ = golden
    original_snapshot = _snapshot(golden_input, revision="revision-a")
    _queue(db_session, original_snapshot)
    gateway = FakeReadGateway(original_snapshot, golden_input)
    storage = TransientSupersedingArtifactStorage(db_session)
    source_path = WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]

    result = run_worker_once(
        db_session,
        worker_id="transient-supersession-worker",
        access_token="test-token",
        gateway=gateway,
        analysis_client=FakeLegacyClient(golden_input),
        artifact_storage=storage,
        downloader=FixtureDownloader(source_path),
        mode="shadow",
        claim_limit=1,
        recover_leases=False,
        heartbeat_interval_seconds=0,
    )

    item = db_session.query(DesignProcessingItem).one()
    job = db_session.query(DesignProcessingJob).one()
    assert result.retry_wait == 1
    assert item.latest_desired_input_revision == "revision-a"
    assert item.latest_analyzed_input_revision is None
    assert item.supersession_requested_at is None
    assert job.status == "retry_wait"
    assert job.execution_input_revision == "revision-a"
    assert db_session.query(DesignProcessingJob).count() == 1


def test_supersession_after_a_newer_availability_event_is_reconciled(
    db_session, golden, monkeypatch, caplog,
):
    # Render job 537ea3a8 (item 3362399426, 17 Nov): a webhook superseded the
    # analysis after its target read. The mismatch handler re-raised "Newer item
    # availability was observed", so the job became retry_wait, not a successor.
    from backend.app.services.monday_item_availability import observe_item

    golden_input, _ = golden
    _queue(db_session, _snapshot(golden_input, revision="revision-a"))
    gateway = FakeReadGateway(_snapshot(golden_input, revision="revision-a"), golden_input)
    superseding = _snapshot(golden_input, revision="revision-b")

    def analyze(downloaded_assets, *, check_local, **kwargs):
        with sessionmaker(bind=db_session.bind)() as writer:
            writer.query(DesignProcessingItem).one().latest_desired_input_revision = "revision-b"
            observe_item(writer, BOARD_ID, {"id": ITEM_ID, "state": "active", "board": {"id": BOARD_ID},
                                            "group": {"id": GROUP_ID}},
                         access_token="test-token", observed_at=utc_now() + timedelta(seconds=1))
            writer.commit()
        gateway.snapshot = superseding
        check_local()

    monkeypatch.setattr(design_processing_pipeline, "run_interruptible_analysis", analyze)
    result = run_worker_once(
        db_session, worker_id="availability-supersession-worker", access_token="test-token",
        gateway=gateway, analysis_client=FakeLegacyClient(golden_input), artifact_storage=MemoryArtifactStorage(),
        downloader=FixtureDownloader(WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]),
        mode="shadow", claim_limit=1, recover_leases=False, heartbeat_interval_seconds=0,
    )

    jobs = db_session.query(DesignProcessingJob).order_by(DesignProcessingJob.created_at).all()
    assert result.cancelled == 1
    assert [job.status for job in jobs] == ["cancelled", "scheduled"]
    assert jobs[0].superseded_by_revision == "revision-b"
    assert "Unhandled error" not in caplog.text


def test_retry_of_a_superseded_execution_is_replaced_without_failing(db_session, golden, caplog):
    # Render job 537ea3a8 then failed resume_execution on every claim
    # ("execution identity has been superseded") without consuming an attempt,
    # looping in retry_wait until reconciliation replaced it 10 minutes later.
    golden_input, _ = golden
    now = utc_now()
    pipeline = settings.design_processing_pipeline_version
    db_session.add_all([
        DesignProcessingItem(
            id=uuid.uuid4(), board_id=BOARD_ID, item_id=ITEM_ID, state="processing", warnings_json=[],
            latest_desired_input_revision="revision-b", latest_desired_pipeline_version=pipeline,
            created_at=now - timedelta(hours=1), updated_at=now,
        ),
        DesignProcessingJob(
            id=uuid.uuid4(), board_id=BOARD_ID, item_id=ITEM_ID, trigger_type="test",
            execution_kind="analysis", execution_input_revision="revision-a",
            execution_pipeline_version=pipeline, status="retry_wait", stage="extracting",
            scheduled_for=now - timedelta(minutes=1), next_retry_at=now - timedelta(minutes=1),
            attempt_count=2, readiness_check_count=0, max_attempts=3,
            created_at=now - timedelta(hours=1), updated_at=now - timedelta(minutes=2),
        ),
    ])
    db_session.commit()
    gateway = FakeReadGateway(_snapshot(golden_input, revision="revision-b"), golden_input)

    result = run_worker_once(
        db_session, worker_id="superseded-retry-worker", access_token="test-token", gateway=gateway,
        analysis_client=FakeLegacyClient(golden_input), artifact_storage=MemoryArtifactStorage(),
        downloader=FixtureDownloader(WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]),
        mode="shadow", claim_limit=1, recover_leases=False, heartbeat_interval_seconds=0,
    )

    jobs = db_session.query(DesignProcessingJob).order_by(DesignProcessingJob.created_at).all()
    assert result.cancelled == 1 and result.retry_wait == 0
    assert [job.status for job in jobs] == ["cancelled", "scheduled"]
    assert jobs[0].superseded_by_revision == "revision-b" and jobs[0].attempt_count == 2
    assert "failed runtime=" not in caplog.text


def test_policy_revoked_during_analysis_cancels_before_persisting_outputs(
    db_session,
    golden,
):
    golden_input, _ = golden
    snapshot = _snapshot(golden_input)
    _queue(db_session, snapshot)
    gateway = FakeReadGateway(snapshot, golden_input)
    policy_enabled = True

    class RevokingClient(FakeLegacyClient):
        def query_llm(self, context, query):
            nonlocal policy_enabled
            result = super().query_llm(context, query)
            if self.query_count == 2:
                policy_enabled = False
            return result

    source_path = WORKSPACE_ROOT / golden_input["sourceEmail"]["path"]
    result = run_worker_once(
        db_session,
        worker_id="phase7-analysis-worker",
        access_token="test-token",
        gateway=gateway,
        analysis_client=RevokingClient(golden_input),
        artifact_storage=MemoryArtifactStorage(),
        downloader=FixtureDownloader(source_path),
        mode="shadow",
        execution_policy=lambda kind, item_id: policy_enabled,
        claim_limit=1,
        recover_leases=False,
        heartbeat_interval_seconds=0,
    )

    item = db_session.query(DesignProcessingItem).one()
    job = db_session.query(DesignProcessingJob).one()
    assert result.cancelled == 1
    assert job.status == "cancelled"
    assert item.latest_analyzed_input_revision is None
    assert item.extracted_parameters_json is None
    assert db_session.query(DesignProcessingArtifact).count() == 0


def test_readiness_wait_does_not_consume_normal_attempt(db_session, golden):
    golden_input, _ = golden
    snapshot = _snapshot(golden_input, name="")
    _queue(db_session, snapshot)
    gateway = FakeReadGateway(snapshot, golden_input)

    result = run_worker_once(
        db_session,
        worker_id="readiness-worker",
        access_token="test-token",
        gateway=gateway,
        analysis_client=FakeLegacyClient(golden_input),
        artifact_storage=MemoryArtifactStorage(),
        mode="shadow",
        claim_limit=1,
        recover_leases=False,
        heartbeat_interval_seconds=0,
    )

    job = db_session.query(DesignProcessingJob).one()
    assert result.readiness_wait == 1
    assert job.status == "retry_wait"
    assert job.stage == "waiting_for_name"
    assert job.readiness_check_count == 1
    assert job.attempt_count == 0


def test_analysis_worker_does_not_claim_publication_only_job(db_session):
    identity = ProcessingIdentity("revision-a", settings.design_processing_pipeline_version)
    item = DesignProcessingItem(
        id=uuid.uuid4(),
        board_id=BOARD_ID,
        item_id=ITEM_ID,
        latest_desired_input_revision=identity.input_revision,
        latest_desired_pipeline_version=identity.pipeline_version,
        latest_analyzed_input_revision=identity.input_revision,
        latest_analyzed_pipeline_version=identity.pipeline_version,
        state="analyzed",
        warnings_json=[],
        created_at=utc_now(),
        updated_at=utc_now(),
    )
    job = DesignProcessingJob(
        id=uuid.uuid4(),
        board_id=BOARD_ID,
        item_id=ITEM_ID,
        trigger_type="publication_pending",
        status="scheduled",
        scheduled_for=utc_now(),
        attempt_count=0,
        readiness_check_count=0,
        max_attempts=3,
        created_at=utc_now(),
        updated_at=utc_now(),
    )
    db_session.add_all([item, job])
    db_session.commit()

    assert claim_due_analysis_jobs(
        db_session,
        worker_id="analysis-only",
        limit=1,
    ) == []
    assert db_session.get(DesignProcessingJob, job.id).status == "scheduled"


def test_worker_claims_publication_then_first_analysis_then_reanalysis(db_session):
    # 26 Nov 2026: item 3390324091's 35-second publication waited 52 minutes behind
    # a 113-source re-analysis of an item that already had AI Data.
    version = settings.design_processing_pipeline_version
    now = utc_now()

    def add(item_id, *, minutes_ago, analyzed=None, published=None):
        due = now - timedelta(minutes=minutes_ago)
        db_session.add_all([
            DesignProcessingItem(
                id=uuid.uuid4(), board_id=BOARD_ID, item_id=item_id, state="scheduled", warnings_json=[],
                latest_desired_input_revision="revision-2", latest_desired_pipeline_version=version,
                latest_analyzed_input_revision=analyzed, latest_analyzed_pipeline_version=analyzed and version,
                latest_published_input_revision=published, latest_published_pipeline_version=published and version,
                created_at=due, updated_at=due,
            ),
            DesignProcessingJob(
                id=uuid.uuid4(), board_id=BOARD_ID, item_id=item_id, trigger_type="reconciliation",
                status="scheduled", scheduled_for=due, attempt_count=0, readiness_check_count=0,
                max_attempts=3, created_at=due, updated_at=due,
            ),
        ])

    add("1", minutes_ago=60, analyzed="revision-1", published="revision-1")  # Re-analysis.
    add("2", minutes_ago=30)  # First analysis.
    add("3", minutes_ago=45)  # Older first analysis.
    add("4", minutes_ago=1, analyzed="revision-2", published="revision-1")  # Publication only.
    db_session.commit()

    claimed = design_processing_worker.claim_due_design_processing_jobs(
        db_session, worker_id="priority-test", limit=4)

    assert [job.item_id for job in claimed] == ["4", "3", "2", "1"]


def test_incomplete_project_lookup_persists_reviewable_unknown_without_monday_writes(
    db_session, golden, monkeypatch,
):
    golden_input, _ = golden
    _queue(db_session, _snapshot(golden_input))

    def incomplete(self, **kwargs):
        return MondayProjectSearchResult(items=(), complete=False, reason="Project title search budget exhausted")

    monkeypatch.setattr(FakeReadGateway, "fetch_project_title_candidates", incomplete)
    result, gateway, _, _, storage = _run_shadow(db_session, golden_input)
    item = db_session.query(DesignProcessingItem).one()
    assert result.analyzed == 1
    assert item.match_result_json["legacyDiagnostics"]["type"] == "unknown"
    contract = item.match_result_json["result"]
    assert contract["titleLookup"]["status"] == "incomplete"
    assert contract["candidateCount"] == 0
    assert contract["searchDiagnostics"]["totalQualifiedCandidateCount"] is None
    assert contract["specificationCandidates"]["lookup"]["status"] == "pending"
    match_pdf = next(content for (_, key), content in storage.objects.items() if "/Matched_Projects_" in key)
    assert b"Project lookup incomplete" in match_pdf
    assert b"No matches found." not in match_pdf
    assert gateway.mutation_calls == []


def test_project_search_failure_is_not_reported_as_no_matches(golden):
    golden_input, _ = golden

    class FailingGateway:
        def fetch_project_title_candidates(self, **kwargs):
            raise RuntimeError("simulated Monday search failure")

    with pytest.raises(RuntimeError, match="simulated Monday search failure"):
        match_projects(golden_input["matching"]["projectName"], FailingGateway())


def test_empty_project_title_is_retryable_instead_of_becoming_no_matches(
    tmp_path,
    golden,
):
    golden_input, _ = golden
    email_content = (
        b"From: sender@example.com\nTo: sales@example.com\n"
        b"Subject: Enquiry\nDate: Wed, 05 Aug 2026 12:00:00 +0000\n\nBody"
    )
    email_path = tmp_path / "empty-title.eml"
    email_path.write_bytes(email_content)
    source = DesignEmailAsset(
        asset_id="1",
        filename=email_path.name,
        file_extension="eml",
        size=len(email_content),
        created_at="2026-08-05T12:00:00Z",
        download_url="unused",
        download_requires_auth=False,
    )
    downloaded = DownloadedDesignEmailAsset(
        source=source,
        temp_path=str(email_path),
        content_type="message/rfc822",
        content_sha256=hashlib.sha256(email_content).hexdigest(),
        size_bytes=len(email_content),
    )
    client = FakeLegacyClient(golden_input)
    original_query_llm = client.query_llm
    client.query_llm = lambda context, query: (
        original_query_llm(context, query) if query else ""
    )

    with pytest.raises(ValueError, match="returned no title"):
        analyze_downloaded_email_assets((downloaded,), client=client)


def test_multi_email_analysis_sorts_by_numeric_asset_id(tmp_path, golden):
    golden_input, _ = golden
    downloaded_assets = []
    for asset_id, filename, body in (
        ("20", "later.eml", "LATER EMAIL BODY"),
        ("3", "earlier.eml", "EARLIER EMAIL BODY"),
    ):
        content = (
            "From: sender@example.com\nTo: sales@example.com\n"
            f"Subject: {filename}\nDate: Wed, 05 Aug 2026 12:00:00 +0000\n\n{body}"
        ).encode("utf-8")
        path = tmp_path / filename
        path.write_bytes(content)
        source = DesignEmailAsset(
            asset_id=asset_id,
            filename=filename,
            file_extension="eml",
            size=len(content),
            created_at="2026-08-05T12:00:00Z",
            download_url="unused",
            download_requires_auth=False,
        )
        downloaded_assets.append(
            DownloadedDesignEmailAsset(
                source=source,
                temp_path=str(path),
                content_type="message/rfc822",
                content_sha256=hashlib.sha256(content).hexdigest(),
                size_bytes=len(content),
            )
        )

    client = FakeLegacyClient(golden_input)
    contexts = []
    original_query_llm = client.query_llm

    def recording_query(context, query):
        contexts.append(context)
        return original_query_llm(context, query)

    client.query_llm = recording_query
    result = analyze_downloaded_email_assets(
        tuple(downloaded_assets),
        client=client,
    )

    assert [audit.asset_id for audit in result.email_content_audit] == ["3", "20"]
    assert contexts[0].index("EARLIER EMAIL BODY") < contexts[0].index(
        "LATER EMAIL BODY"
    )


def test_expired_superseded_lease_is_cancelled_and_replaced_in_sqlite(db_session):
    now = utc_now()
    identity_a = ProcessingIdentity("revision-a", settings.design_processing_pipeline_version)
    identity_b = ProcessingIdentity("revision-b", settings.design_processing_pipeline_version)
    item = DesignProcessingItem(
        id=uuid.uuid4(),
        board_id=BOARD_ID,
        item_id=ITEM_ID,
        latest_desired_input_revision=identity_b.input_revision,
        latest_desired_pipeline_version=identity_b.pipeline_version,
        state="processing",
        warnings_json=[],
        created_at=now - timedelta(hours=2),
        updated_at=now,
    )
    job = DesignProcessingJob(
        id=uuid.uuid4(),
        board_id=BOARD_ID,
        item_id=ITEM_ID,
        trigger_type="test",
        execution_kind="analysis",
        execution_input_revision=identity_a.input_revision,
        execution_pipeline_version=identity_a.pipeline_version,
        status="running",
        stage="extracting",
        scheduled_for=now - timedelta(hours=2),
        attempt_count=1,
        readiness_check_count=0,
        max_attempts=3,
        locked_by="dead-worker",
        locked_at=now - timedelta(hours=2),
        heartbeat_at=now - timedelta(hours=2),
        created_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
    )
    db_session.add_all([item, job])
    db_session.commit()

    recovered = recover_expired_analysis_leases(
        db_session,
        lease_timeout_seconds=60,
        now=now,
    )

    jobs = db_session.query(DesignProcessingJob).order_by(DesignProcessingJob.created_at).all()
    assert recovered == 1
    assert jobs[0].status == "cancelled"
    assert jobs[0].superseded_by_revision == "revision-b"
    assert jobs[1].status == "scheduled"
    assert len([candidate for candidate in jobs if candidate.status in {"scheduled", "running", "retry_wait"}]) == 1


@pytest.fixture()
def no_stop_signal(monkeypatch):
    stopping = threading.Event()
    monkeypatch.setattr(design_processing_worker, "_shutdown_requested", stopping)
    return stopping


def test_stop_signal_raises_once_and_never_interrupts_the_release(no_stop_signal):
    with pytest.raises(design_processing_worker.WorkerShutdown, match="SIGTERM"):
        design_processing_worker._request_shutdown(signal.SIGTERM, None)
    assert no_stop_signal.is_set()
    design_processing_worker._request_shutdown(signal.SIGTERM, None)  # Ignored while releasing.


def test_idle_worker_polls_are_not_logged_but_work_is(caplog):
    caplog.set_level(logging.INFO, logger=design_processing_worker.logger.name)
    batch = design_processing_worker.DesignProcessingWorkerResult
    design_processing_worker._log_worker_batch(batch(), worker_id="w", mode="enabled")
    assert "worker_batch" not in caplog.text
    design_processing_worker._log_worker_batch(batch(claimed=1, analyzed=1), worker_id="w", mode="enabled")
    assert "worker_batch" in caplog.text


def test_worker_logging_shows_app_events_without_third_party_requests(monkeypatch):
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [])
    saved = {name: logging.getLogger(name).level for name in ("", "backend", design_processing_worker.logger.name)}
    try:
        design_processing_worker.configure_worker_logging()
        assert len(root.handlers) == 1
        assert design_processing_worker.logger.isEnabledFor(logging.INFO)
        assert logging.getLogger("backend.app.services.design_processing_pipeline").isEnabledFor(logging.INFO)
        assert not logging.getLogger("httpx").isEnabledFor(logging.INFO)
    finally:
        for name, level in saved.items():
            logging.getLogger(name).setLevel(level)


def test_worker_shutdown_releases_running_job_for_immediate_retry(db_session, golden, monkeypatch, no_stop_signal):
    golden_input, _ = golden
    _queue(db_session, _snapshot(golden_input))
    original = FakeLegacyClient.extract_design_parameters
    stopped = []

    def stop_during_first_extraction(self, *args, **kwargs):
        if not stopped:
            stopped.append(True)
            raise design_processing_worker.WorkerShutdown("SIGTERM")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(FakeLegacyClient, "extract_design_parameters", stop_during_first_extraction)
    with pytest.raises(design_processing_worker.WorkerShutdown):
        _run_shadow(db_session, golden_input)

    job = db_session.query(DesignProcessingJob).one()
    assert job.status == "retry_wait" and job.locked_by is None and job.heartbeat_at is None
    assert job.execution_kind == "analysis" and job.attempt_count == 0  # A platform stop is not an attempt.
    assert job.next_retry_at == job.scheduled_for and job.scheduled_for <= utc_now().replace(tzinfo=None)
    assert job.last_error == design_processing_worker.SHUTDOWN_RELEASE_REASON
    assert not (job.result_json or {}).get("specificationEvidenceFailure")

    result, *_ = _run_shadow(db_session, golden_input)  # The replacement worker claims it at once.
    job = db_session.query(DesignProcessingJob).one()
    assert result.analyzed == 1 and job.attempt_count == 1


def test_failure_raised_by_a_stop_signal_is_released_not_recorded(db_session, golden, monkeypatch, no_stop_signal):
    golden_input, _ = golden
    _queue(db_session, _snapshot(golden_input))

    def child_killed_by_the_same_signal(*args, **kwargs):
        no_stop_signal.set()
        raise RuntimeError("Design extraction process failure: exited without a result")

    monkeypatch.setattr(FakeLegacyClient, "extract_design_parameters", child_killed_by_the_same_signal)
    with pytest.raises(design_processing_worker.WorkerShutdown):
        _run_shadow(db_session, golden_input)
    job = db_session.query(DesignProcessingJob).one()
    assert job.status == "retry_wait" and job.attempt_count == 0
    assert job.last_error == design_processing_worker.SHUTDOWN_RELEASE_REASON


def test_shutdown_release_keeps_queue_position_and_touches_only_this_worker(db_session):
    now = utc_now()
    scheduled = now - timedelta(minutes=30)
    pipeline = settings.design_processing_pipeline_version
    rows = []
    for item_id, worker_id in (("1001", "stopping-worker"), ("1002", "other-worker")):
        rows.append(DesignProcessingItem(
            id=uuid.uuid4(), board_id=BOARD_ID, item_id=item_id, state="processing", warnings_json=[],
            latest_desired_input_revision="revision-a", latest_desired_pipeline_version=pipeline,
            created_at=scheduled, updated_at=now,
        ))
        rows.append(DesignProcessingJob(
            id=uuid.uuid4(), board_id=BOARD_ID, item_id=item_id, trigger_type="test",
            execution_kind="analysis", execution_input_revision="revision-a",
            execution_pipeline_version=pipeline, status="running", stage="extracting",
            scheduled_for=scheduled, attempt_count=1, readiness_check_count=0, max_attempts=3,
            locked_by=worker_id, locked_at=now, heartbeat_at=now, created_at=scheduled, updated_at=now,
        ))
    db_session.add_all(rows)
    db_session.commit()

    # Without a claim-time count this run never began an attempt, so none is refunded.
    released = design_processing_worker.release_jobs_for_shutdown(db_session, worker_id="stopping-worker", now=now)

    stopping, other = (db_session.query(DesignProcessingJob).filter_by(item_id=item_id).one() for item_id in ("1001", "1002"))
    assert released == 1
    assert stopping.status == "retry_wait" and stopping.locked_by is None and stopping.attempt_count == 1
    assert stopping.next_retry_at == stopping.scheduled_for == scheduled.replace(tzinfo=None)
    assert other.status == "running" and other.locked_by == "other-worker"
