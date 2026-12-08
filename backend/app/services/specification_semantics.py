"""Shared field meanings and evidence contract for extraction and CAD export.

These definitions describe business fields, not material aliases. Product-to-CAD
translation remains a model task, checked against the export schema.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .specification_references import (
    REFERENCE_TEXT_PATTERN, drawing_reference_key, normalize_reference_dashes,
    reference_revision,
)


EVIDENCE_VERSION = 3
# Canonical PDF label order is shared by automated export and reviewer contracts.
PDF_FIELD_NAMES = (
    "Scale", "Page Size", "Drawing Reference", "Drawing Title",
    "Bauder Contract Number", "Bauder Roof Num", "Incoming Information",
    "Revision", "Date Received", "Company", "Contact", "Surveyor",
    "Target U Value", "Target Min U Value", "Membrane", "Tapered Insulation",
    "VCL", "Decking",
)
ANIMATED_IMAGE_SKIP_STATUS = "skipped:animated_image"
DWG_SKIP_STATUS = "skipped:dwg"
UNSUPPORTED_SOURCE_SKIP_STATUS = "skipped:unsupported_format"
ENCRYPTED_PDF_SKIP_STATUS = "skipped:encrypted_pdf"
# TaperedView per-scan height grids and fall surveys: dense measurements, no specification text.
SURVEY_DATA_SKIP_STATUS = "skipped:survey_data"
ARCHIVE_EXPANDED_STATUS = "expanded:archive"
DOCX_EXPANDED_STATUS = "expanded:docx"
# Gemini withheld a transcription with finish_reason=RECITATION. The source has
# no text and cannot supply evidence, but unlike a skip it is never silent: it is
# published as an explicit source-review note instead of blocking extraction.
PROVIDER_RECITATION_REVIEW_STATUS = "review:provider_recitation"
# ZIPs over the existing size allowance remain unread and require an explicit
# reviewer disposition; their presence need not fail readable email extraction.
OVERSIZED_ARCHIVE_REVIEW_STATUS = "review:oversized_archive"
MISSING_CLIENT_EMAIL_REVIEW_STATUS = "review:missing_client_email"
ARCHIVE_MEMBER_REVIEW_STATUS = "review:unsupported_archive_member"
REVIEW_SOURCE_STATUSES = frozenset({
    PROVIDER_RECITATION_REVIEW_STATUS, OVERSIZED_ARCHIVE_REVIEW_STATUS,
    MISSING_CLIENT_EMAIL_REVIEW_STATUS, ARCHIVE_MEMBER_REVIEW_STATUS,
})
COMPLETE_SOURCE_STATUSES = frozenset({
    "read", ANIMATED_IMAGE_SKIP_STATUS, DWG_SKIP_STATUS, UNSUPPORTED_SOURCE_SKIP_STATUS,
    ENCRYPTED_PDF_SKIP_STATUS, SURVEY_DATA_SKIP_STATUS, ARCHIVE_EXPANDED_STATUS, DOCX_EXPANDED_STATUS,
}) | REVIEW_SOURCE_STATUSES
FIELD_DEFINITIONS = {
    "Scale": "The drawing scale, usually found in a drawing title block (for example, 1:100).",
    "Page Size": "The drawing page or paper size, usually found in a drawing title block (for example, A1).",
    "Drawing Reference": (
        "The drawing reference number issued for a TaperedPlus project. Its usual "
        "format has a two-letter alphabetic prefix followed by the project number "
        "and drawing/version suffix, for example AB12345_26.01 - A. Preserve the "
        "actual prefix, leading zeros and issuer; never invent or replace branding. "
        "Use the reference relevant to the current request; when several relevant "
        "versions are present, use the latest applicable existing version. If none "
        "is suitable, offer an appropriate existing CRM drawing for reviewer selection. "
        "Bare-number and D.S forms still require verified provenance or CRM confirmation."
    ),
    "Drawing Title": "The drawing project name, usually the project location.",
    "Revision": (
        "The complete suffix after the underscore in the selected Drawing Reference, "
        "for example 26.01 - A from AB12345_26.01 - A. It describes the selected "
        "existing drawing; never generate a future issued revision. An explicit "
        "reviewer value overrides automatic derivation."
    ),
    "Date Received": (
        "The date the selected client sent the request to TaperedPlus. Company, "
        "Contact and Date Received share that client-request context. An internal "
        "TaperedPlus follow-up does not replace the client's date. A verified "
        "forwarded client header can identify that request when its original email is absent."
    ),
    "Company": (
        "The company directly requesting drawings or services from TaperedPlus. For "
        "a forwarded email, use the client sending to TaperedPlus, not an earlier "
        "third-party sender or the internal employee forwarding it. Preserve literal "
        "visible branding; never expand a domain or invent a legal suffix."
    ),
    "Contact": (
        "The person directly requesting the job or drawings from TaperedPlus. For a "
        "forwarded email, use the client sending to TaperedPlus, not an earlier "
        "third-party sender or an internal TaperedPlus follow-up."
    ),
    "Surveyor": "The surveyor's name, when provided.",
    "Target U Value": "The primary requested target U-value for the main insulation area, never an achieved calculation.",
    "Target Min U Value": (
        "A secondary or minimum requested target U-value, often for an area such as "
        "upstands. The source must establish that role; never infer it from an achieved result."
    ),
    "Tapered Insulation": "The type or brand of tapered insulation product requested.",
    "Decking": (
        "The type of roof decking material described for the applicable roof, "
        "including existing/baseline construction unless replaced or withdrawn. "
        "Retain a literal but ambiguous deck/system description for review; a brand "
        "alone does not establish structural material or timber thickness."
    ),
    "Bauder Contract Number": (
        "The contract or project reference assigned by Bauder Ltd, the roofing-system "
        "manufacturer and supplier. It is usually found in the email subject, but may "
        "also appear in the email body or an attachment, and commonly has the format "
        "B followed by six digits (for example, B123456). Extract only a reference "
        "explicitly identified as Bauder's contract or project number. Do not assume "
        "that Bauder is the customer or requester, and do not infer a number merely "
        "because Bauder products are specified. Return null when no such reference "
        "is present."
    ),
    "Bauder Roof Num": (
        "A roof number explicitly identified as Bauder's roof number in the email "
        "subject or body. Preserve leading zeroes and letters. Do not substitute a "
        "contract number, drawing reference, or infer a roof number. Usually absent; "
        "return null when not explicitly specified."
    ),
    "Membrane": "The type of waterproofing membrane material requested for the roofing solution.",
    "VCL": "The Air and Vapour Control Layer (VCL or AVCL) component requested for the roof insulation.",
    "Incoming Information": "Always blank; do not extract or translate this field.",
}

SpecificationField = Literal[tuple(FIELD_DEFINITIONS)]


def missing(value) -> bool:
    return value is None or not str(value).strip() or bool(re.match(
        r"^(?:not\s+(?:provided|found|available)|none|null|n/?a)(?:$|\s*\()",
        str(value).strip(), re.IGNORECASE,
    ))


def canonical_label(label: str) -> str:
    return label.replace("U-Value", "U Value")


REFERENCE_FIELDS = frozenset({"Drawing Reference", "Revision"})


U_VALUE_FIELDS = frozenset({"Target U Value", "Target Min U Value"})


def normalize_unit_spacing(value):
    """'0.15W/m²K' and '0.15 W/m²K' state the same U-value; other text is unchanged.

    One canonical space keeps a bare number such as 0.15 a whole word.
    """
    return re.sub(r"(?<=\d)\s*(?=W\s*/)", " ", value, flags=re.IGNORECASE) if isinstance(value, str) else value


def tp_reference_revision(reference: str | None, *, confirmed_crm: bool = False) -> str | None:
    """Compatibility API for the shared parser, retaining the complete suffix.

    All two-letter alphabetic prefixes are structurally valid. Bare numbers and
    D.S remain evidence gated through confirmed_crm.
    """
    return reference_revision(reference, confirmed_legacy=confirmed_crm)


def scale_ratio(value: str | None) -> tuple[str, str] | None:
    """Ordered terms of a value that is exactly one scale ratio (1:50, 1/50, 1 to 50).

    Notation is not a fact: these forms state the same scale. Term order still
    matters (1:50 is not 50:1), and any surrounding text is not a bare ratio.
    """
    match = re.fullmatch(r"\s*(\d+)\s*(?::|/|\bto\b)\s*(\d+)\s*", str(value or ""), re.IGNORECASE)
    return (match[1], match[2]) if match else None


class SpecificationEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: SpecificationField = Field(description="Exact CAD field label from the supplied shared definitions.")
    value: str = Field(min_length=1, max_length=2048, description="Raw fact, preserving identifiers and units.")
    source_id: str = Field(description="Exact SOURCE ID from the supplied source inventory.")
    location: str = Field(description="Page/table, worksheet and cells, or email header/body/forwarded-message location.")
    snippet: str = Field(min_length=1, max_length=4000, description="Verbatim supporting excerpt from that source's extracted text.")
    scope: str | None = Field(description="Explicit roof or drawing identifier; null for a project-wide fact. Never invent a scope.")
    issuer: str | None = Field(description="Issuer of a drawing/reference, if explicit. Bauder is not TaperedPlus.")
    role: Literal["requested", "achieved", "lookup", "baseline", "withdrawn", "other"] = Field(
        description="requested = applicable request/specification; achieved = calculated result; lookup = unselected option; baseline = existing scheme being changed or compared; withdrawn = explicitly retracted statement."
    )
    request_role: Literal["direct_request", "forwarded_request", "document"] = Field(
        default="document", description="direct_request identifies the outer request to TaperedPlus or a form explicitly identifying its direct requester; forwarded_request is an earlier message in that chain."
    )
    message_date: str | None = Field(
        default=None, description="Verbatim sent-date/time from the corresponding email/forwarded-message header, including year. Null for an undated document; never use an upload timestamp."
    )
    supersedes: list[str] = Field(default_factory=list, description="Older raw values explicitly replaced by this fact in the same scope; do not infer chronology from asset IDs.")
    rationale: str = Field(max_length=2000, description="Why this fact applies, including forwarded-chain/request timing and scope.")
    reference_parts: list[str] = Field(default_factory=list, max_length=2,
        description="Only for Drawing Reference or Revision: [literal drawing number, literal revision letter] from the same title block. Snippet must quote that block verbatim. Drawing Reference is number + ' - ' + letter; Revision is its entire suffix after the underscore. Otherwise empty.")


class SpecificationRequestNote(BaseModel):
    """Verbatim constraints outside the 18 scalar CAD fields, never executable instructions."""
    model_config = ConfigDict(extra="forbid")
    source_id: str
    snippet: str = Field(min_length=1, max_length=2000)
    scope: str | None = None
    category: Literal["constraint", "option", "exclusion", "source_link"]
