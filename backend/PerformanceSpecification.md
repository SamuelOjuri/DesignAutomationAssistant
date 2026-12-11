# Project Performance Specification Details

13 November 2026: the [active-group publication workflow](SpecificationActivePublication.md)
extends continuous processing and review to configured active groups, where each
PDF publication requires an explicit reviewer request. Landing Zone retains
automatic publication. Apply migration `0022_specification_publication` and deploy
matching services; this supersedes the earlier scope/deployment notes below.

Phase 4 of Specification Review connects email-first recommendations, durable
reviewer decisions and separately labelled PDF provenance to the publisher. See
[source policy and PDF](SpecificationReviewSourcePolicy.md) for the current policy,
which supersedes the older CRM-first notes below. Phase 3 supplies generalized
references, cited intent and read-only candidate preparation. See
[references and intent](SpecificationReviewReferencesAndIntent.md) for the current
`output-v20` / evidence-v3 contract. Earlier dated diagnostic notes below describe
their historical runtime policies. Phase 5 adds the independent Landing Zone
lifecycle described below. Phase 6 adds the direct, authenticated
[review API](SpecificationReviewAPI.md), including version 1 access for any
authenticated Monday CRM user with item access. Phase 7 implements the separate
[embedded reviewer workspace](SpecificationReviewFrontend.md). Live Item View
registration and allowlisted deployed checks remain Phase 8.

The current acceleration release adds per-source transcription reuse, conservative
native PDF text, shared Gemini admission and provisional read-only review fields.
Apply `0021_processing_acceleration`, deploy matching API/workers and rebuild the
frontend. See [processing acceleration deployment](ProcessingAccelerationDeployment.md)
for exact settings, two design workers, verification and expiry maintenance.
The native-PDF flag is part of the full extraction fingerprint; cache enablement
and TTL are operational settings that do not force re-extraction. Source-reading,
field-extraction and title-extraction durations are recorded in `processingTimings`
for comparison with queue, matching and PDF-publication milestones.

The additional PDF is published to **Project Holding Page** (`1882196103`),
**AI Data** (`file_mkza7y37`). It contains selectable text with the exact 18 CAD
labels in the requested order. Resolved dropdowns contain exact permitted strings;
resolved U-values contain two decimal places (decimal HALF_UP rounding). Genuinely
absent values display **Not Provided**. Verified conflicting values and unresolved
translations publish **Review required** details beside the affected field, including
the raw product or competing values and roof scopes. These fields keep null CAD
values in `translation_json.values`; their PDF text is stored in
`translation_json.fieldReviews`. Unverified evidence, incomplete source reads and
invalid model responses still retain the last successful PDF and retry. The only
exception is a never-published item's final automatic attempt, which withholds
unverified evidence for review instead of failing (see *Final-attempt withholding*).
**Incoming Information** defaults to blank and permits reviewer input. Bauder Roof Num
is optional and extracted only when explicitly stated in email content.

**PDF layout** ([performance_specification_pdf.py](app/services/performance_specification_pdf.py)).
The header shows the document title, the project (Drawing Title, else the holding item)
and a summary of resolved Company, Contact and Date Received values, the item and the
review version, above a navy rule. Later pages repeat the project in a running header. A status banner
summarises unresolved fields, source notes and CAD mapping issues (green **No unresolved
fields** otherwise). Fields keep `FIELD_NAMES` order under the headings Drawing, Request
details, Client, Thermal performance and Roof build-up, with bold labels, muted **Not
Provided**/**Not yet assigned** values and **Review required** fields as amber cards.
Request notes are numbered neutral cards built from `translation_json.requestNoteDetails`
(scope, snippet, category, filename, observedAt): a bold scope lead-in unless the snippet
already starts with it, and a category/source/UTC-time citation line. `requestNotes`
strings remain for compatibility; artifacts without details render them verbatim. The
footer shows **Page X of Y**. Text uses the bundled Source Sans 3 (SIL OFL 1.1, licence in
[fonts/source-sans-3](app/services/fonts/source-sans-3)), which covers Latin-1 and Latin
Extended-A names that Vera could not. For CAD import, every field stays one `Label: value`
line followed by its own `Source:` line, all text shares one inset column (pypdf prefixes a
space to a line starting further right than the line before it), and no other line,
including the band, may begin with `<field label>:`. Output is byte-stable for identical
inputs (`invariant=1` on the document template).

**Layout refresh.** The publication revision digests review metadata, model version and
`LAYOUT_VERSION`. Changing `LAYOUT_VERSION` republishes each eligible item once at its next
recheck (`PERFORMANCE_SPECIFICATION_RECHECK_SECONDS`, default one hour); the translation
cache still hits, so no model calls are made. Landing Zone items upload automatically;
active-group items prepare a draft for **Update Published PDF**, keeping the current
publication. To republish active-group items without reviewer clicks, run the audited
operator command from the repository root in the deployment environment:

```bash
python -m backend.app.services.specification_layout_refresh --dry-run
python -m backend.app.services.specification_layout_refresh   # queues layout re-renders
python -m backend.app.services.specification_layout_refresh   # ~1 minute later: requests publication
```

It acts only on the revision that re-renders each published PDF's exact content (same
review metadata and model version) in the current layout: `render_queued`, then
`requested` (an operator `publish` review event), then `current`. `--item-id` limits it
to listed items. Drafts with changed content report `content_changed` and stay with
reviewers; `busy` means the worker is processing the item, so rerun later.
Parked `needs_review` items and Completed Folder items are not refreshed.
A re-render whose review metadata and model version match the approved artifact keeps its
completion: a draft leaves the approval on the still-current PDF, and publishing it creates
a new approval row for the new revision with the original reviewer and time, recorded as an
`approval_carried_forward` review event. Any content change still invalidates completion.
Do not bump `SPECIFICATION_VERSION` for layout-only changes; it also invalidates the
translation cache. A pending publication request for the previous revision is revoked by
the refresh, so the reviewer requests the new draft instead.

The specification uses the configured design extraction model in a separate,
schema-constrained LLM translation call. There is no deterministic material-alias
translator. Backend checks reject unsupported enum strings, invented text/IDs,
missing-value inventions and changed numeric facts. The model receives shared field
definitions, the source texts, alternative roof/drawing candidates and CRM provenance.
One targeted recovery pass revisits known unresolved values. A remaining null for a
populated field publishes its raw value and translation warning in a field review
note. The raw value, translation, warnings and field notes remain in
`performance_specifications.review_json` with status `published_with_review`
(`rendered_with_review` in shadow mode). A brand such as BauderROCK does not establish
a particular CAD product variant without evidence; the PDF explains that unresolved
mapping. The model's response schema remains strict; application code adds the review
notes after validation. Resolving the fields clears the notes on the next refresh.

Gemini requests use the shared `gemini_response_schema` helper, which omits array
`minItems`/`maxItems` constraints from the wire schema to avoid provider decoding
complexity errors. Local Pydantic validation still enforces all evidence, assessed-field
and warning limits; enum choices and field definitions remain in the API schema.
Synthetic live checks reproduced HTTP 400 with the original evidence schema and
succeeded after removing its array bounds. The same helper is used for CAD translation.

If Gemini still returns HTTP 400 for a structured extraction/translation request,
the worker makes one compatibility attempt in JSON mode with the schema included
in the task. Every returned value still passes the original Pydantic schema and
semantic/evidence checks. Malformed JSON and invented values cannot pass publication
through this path; unresolved known fields publish review details. The compatibility attempt is
not used for PDF/image requests, authentication, throttling or server errors.

The design worker prints `design_extraction_runtime` at startup with its deployed
commit, worker ID, PID, pipeline revision, source capabilities, Python/SDK/Pydantic
versions, model and wire-schema fingerprint. Each failed job also logs its worker
ID, PID, commit and pipeline revision, so failures from different workers or deploys
can be distinguished. API failures
retain stage, status, mode, input size and runtime information across the extraction
process boundary; failed attachment manifests retain the same safe metadata. These
diagnostics do not contain source text, signed URLs, credentials or provider bodies.

After deploying matching workers, run this in the Render design-worker shell:

```bash
python -m backend.scripts.check_design_processing_gemini --live
```

This checks the actual service environment using synthetic text only, without
reading email, attachments or CRM records. Expected output includes `array_bounds: 0`
and `status: ok`, `response_validated: true`. Add `--json-mode` to test the recovery
transport directly. Without `--live`, it prints runtime metadata without an API call.
If the test succeeds but a real job fails, its stage and prompt/input sizes identify
the next request to investigate rather than attributing every HTTP 400 to the schema.

To check the deployed source readers independently of Gemini, run:

```bash
python -m backend.scripts.check_design_processing_sources
```

This uses only synthetic DWG, ZIP, XLSX, native/encrypted-PDF and unsupported-format bytes
with no database or network calls. Expected output includes `status: ok`,
`pipeline_revision: output-v20`, `max_source_mib: 40`,
`unsupported_format_status: skipped:unsupported_format`, and all eight checks with
`passed: true`. Seven reader checks verify that DWG, encrypted PDFs and unsupported
formats are skipped, readable ZIP members proceed, long spreadsheet cells retain
their final technical values, and a supported text file with invalid encoding
remains a failed source. Native text-only PDF title values must be read without
calling a model. Runtime fields report native PDF/cache enablement, cache TTL and
shared-budget mode/limits; they do not exercise the database. The eighth check verifies that a ZIP uploaded beside
an `.eml` in the Email column is selected as a supplementary source, and that adding
or changing it changes the extraction input revision. A `.dwg`
failure reported as `failed:ValueError` is inconsistent with the current DWG skip
path. Check the runtime fields on that failing job and ensure all design-worker
services run the matching release; a nearby startup message alone does not identify
which process produced an earlier/in-flight failure.

## Scope and existing outputs

Specification processing is restricted to `DESIGN_PROCESSING_BOARD_ID`, with
`DESIGN_PROCESSING_LANDING_GROUP_ID` and `AUTO_SYNC_ACTIVE_GROUP_IDS` eligible.
Landing Zone publishes automatically; active groups require an exact saved-draft
request for each publication. The item must have live Monday state `active`.
`AUTO_SYNC_COMPLETED_GROUP_ID` always excludes the item, including when it conflicts
with the Landing Zone setting. `specification_policy.py` supplies this common scope
to queueing and source checks. Current scope is read before translation, after
translation, before/after publication and before cleanup.

Entering Completed Folder, an unconfigured group or archive/delete cancels queued
work and fences running work. Moving into an active group preserves processing
and changes automatic publication to private draft preparation. The attached PDF,
saved decisions and audit history remain. A human moves the item; the publisher
never moves it back. Re-entry requires fresh scope/source checks. In-flight
external requests cannot be recalled, so a change during upload may briefly leave
a tracked, superseded PDF until the next eligible refresh replaces it.

Landing Zone remains excluded from document auto-sync. Cancelling its metadata
refresh does not cancel specification work. Explicit live lifecycle/scope checks
and confirmed-deletion retirement own specification cancellation. A Task row,
active auto-sync state and completed chat ingestion are not prerequisites.

The existing design-processing workflow, its Landing Zone admission, AI Data CSV,
preview PDF and matched-project PDF are preserved. The new publisher uses its own
tables and never deletes files outside its own artifact ledger. Its own PDFs are
excluded from source ingestion to avoid treating generated data as new evidence.

## Source resolution

Verified email facts take precedence, with scoped amendment CRM fallback. The
amendment Company recommendation comes from the project's Account; a differing
email Company remains visible. New Enquiries do not inherit project technical
values. Holding Accounts/date do not override email facts. Reviewer values and
intentional blanks take precedence for all 18 fields. Optional unreadable CRM
recommendations remain visible without blocking a superseding human decision.
Required live item/extraction checks still retain the previous PDF on failure.

### Company Account matching

The email Company is matched to a CRM Account on the Accounts board (`1654217230`)
with the rules ported from SalesBoardAutomation (`account-matching-v5`,
`requester-identity-v3`) in `backend/app/services/crm_accounts.py`. The requester is
the sender of the selected client request (see below), not an internal forwarder.
Its registrable domain uses the bundled `tldextract` public-suffix snapshot; generic
mailbox domains such as `gmail.com` are not business evidence.

1. A unique Account whose **Email Domain** (`text_mm6bymv5`) equals the sender domain
   wins, unless the company name exactly identifies a different Account.
2. Several Accounts sharing that domain need a unique exact company name, or one
   active Contact (`1654217228`, `contact_email`) linked to exactly one of them.
3. An approved requester domain alias for an Account also needs the sender's
   signature website (`W:`/`Web:`/`Website:`) to agree with that Account's domain.
4. An exact normalized name (case, punctuation, `&`/`and` and trailing
   Ltd/Limited/PLC/LLP/LLC/Inc ignored) is used only without a business domain.

Archived Accounts and Accounts flagged **Duplicate** (`dropdown_mm6cxq2p` label 1) are
never recommended; similar or ambiguous names never choose an Account. A New Enquiry
or uncertain request recommends the matched Account (`Source: Monday CRM`) and keeps
the email Company as evidence. An Amendment keeps the selected project's Account
first and uses the matched Account when the project has none; a different matched
Account is a `company_disagreement`. An unmatched requester keeps the email Company.
A transient outage must not change the source identity, which would clear approval
and republish: a process keeps serving its last good index (retrying after a minute),
and a failed lookup reuses the previous outcome for the same extraction. Otherwise an
unavailable lookup keeps the email Company with a visible
`crm_recommendation_unavailable` issue. `crmReads` records the match reason and
candidate Account/Contact IDs, and the matched Account becomes a source dependency.

The Accounts index (three Monday pages, about 5 s) is shared through the
backend-private `crm_directory_snapshots` table (migration
`0023_crm_directory_snapshots`), keyed by API URL/version and a token digest. A
process keeps it in memory for 30 minutes (previously five; hourly specification
rechecks kept a five-minute copy refreshing about 860 Monday requests a day), so a
new or renamed Account can take up to 30 minutes to reach recommendations. After
that, it serves the stored or
expired copy and refreshes once in the background. A short refresh lease lets one
process read Monday, outside any database transaction, while the others keep
serving the copy, so reviews only wait on a cold start with no stored copy. The API
(when reviews are enabled) and the specification worker load it in the background at
startup. If the table is unavailable, matching falls back to per-process caching.
Contacts are read only for a shared-domain tie-break, with a Monday `contains_text`
filter on the sender's address (under 1 s instead of a 1,716-item scan); only exact
addresses match, including duplicate Contacts. Contact email addresses are never
stored. Aliases match SalesBoardAutomation's
defaults and are configurable as JSON:
`PERFORMANCE_SPECIFICATION_REQUESTER_DOMAIN_ALIASES` (sender host to business domain)
and `PERFORMANCE_SPECIFICATION_ACCOUNT_DOMAIN_ALIASES` (Account ID to extra requester
domains). For item `3363488494`, sender domain `axterltd.co.uk` is shared by
**Axter Limited** and **Axter Limited (DAAS)**; the email Company `Axter Ltd` now
recommends **Axter Limited** instead of "Select a project with a readable Account
recommendation". Apply `0023_crm_directory_snapshots` before or with the API and
specification worker; no extraction rerun is needed. A reviewer opening an
existing review sees the recommendation; changed source fingerprints require saved
decisions to be reconfirmed.

`specification_semantics.py` supplies the same business meanings to extraction and
CAD translation. Drawing Reference means the **TaperedPlus-issued** reference; a
manufacturer's drawing/reference is not automatically a TP reference. Revision is
the **entire suffix after the underscore** (for example `26.01 - B`). It is derived
after the final reference is selected. A compatible letter-only CRM revision is
retained as provenance; an incompatible letter/suffix requires review. Company and
Contact describe the direct requester. Requested U-values remain distinct from
achieved calculations and unselected template options.

Contact uses the current email requester first. Amendment fallback uses the
selected drawing's `mirror_11__1` column (or its configured drawing mapping).
Project columns titled **Contact** are not automatically selected: they can roll
up contacts from several drawings and return unsupported nested mirrors. A project
Contact source requires an explicit `PERFORMANCE_SPECIFICATION_COLUMN_MAP` mapping,
for example `{"project":{"Contact":"request_contact"}}`, to a suitable requester
column. Explicit mappings still undergo source validation. Unreadable suggestions
are shown as review issues; a reviewer can supply an authoritative value.

For an explicitly reviewed item correction, a source manifest can also retain a
`reviewed_crm` snapshot alongside the original email evidence. Store its CRM IDs,
column values, content hash and `reviewedAt` separately from `observedAt`: a CRM
review time is not a client request date. Such evidence remains subject to the
same excerpt, scope and conflict checks. A differing requester in that snapshot
can publish both Contact alternatives for review, with their source names, while
leaving the CAD Contact value null. This is a dated review snapshot, not an implicit
project link or a live CRM override. Preserve the original extraction in the item
correction audit; subsequent input/pipeline changes require fresh evidence.

Each extraction retains a source manifest and field candidates with source identity,
content hash, page/table or worksheet/cell location, supporting excerpt, issuer,
roof/drawing scope and selection rationale. Excerpts are checked against source
text. Different roof values are not flattened into one specification: a confirmed
matching roof/drawing selects its candidates; otherwise verified conflicts publish
their alternatives in the field's review note.
A value common to all represented roofs can be used without selecting one roof.
Excerpt verification ignores paired Markdown bold/code markers added by PDF text
extraction, and inline email image placeholders (`[cid:…]`, `[Image: cid:…]`), while
retaining contiguous text, punctuation and token boundaries.
It does not join excerpts across ellipses. A verified recovery candidate repairs a
rejected excerpt only for the same field, value, source, scope, issuer, request role
and date. Rejected candidates remain in provenance as `rejectedCandidates`, with
`repaired`, `redundant` or `unverified` status; different unverified claims still require review.
An attachment (including an archive member) may cite its own parent email's exact
outer Date header when its inherited timestamp matches that parent's timestamp.
Inline images can instead use the literal Date/Sent header of their unique containing
message, verified through Content-ID and message boundaries. Reused or unmatched
Content-IDs cannot establish a drawing's date. Repeated signatures can identify the
selected client when every occurrence belongs to that same sender; a Company logo
the requester's own signature embeds may also recur in a colleague's signature at
the requester's external email domain. An unrelated
message or a date mentioned only in prose cannot establish attachment chronology.
Undated documents retain their carrying email time as `sourceObservedAt`, independently
of the candidate's fact time; a later email carrying an older image cannot silently
supersede a dated fact.

Company, Contact and Date Received share one selected client-request context: the
latest external sender addressing a configured TaperedPlus domain. A later internal
follow-up does not replace that client or enquiry date. When only an internal forward
is supplied, a verified client header within it may establish the context. Simultaneous
different client senders or unreadable candidate dates require review. Internal-only
correspondence supplies no client date or identity; a client named only inside it
requires reviewer confirmation. Unknown legacy headers retain existing checks.
Reviewed CRM snapshots remain audit evidence under the email-first source policy.

The reader supports plain text and HTML-only email bodies, PDF/image attachments,
DOCX, text/CSV/TSV/JSON/XML/HTML and XLS/XLSX/**XLSM**. Workbook readers use cached
values and never execute macros or formulas. The design reader excludes hidden
worksheets and identifies visible selected values by worksheet/cell, so lookup
catalogues do not become selected specifications. Genuinely uncached formulas,
other extraction limits and unreadable supported sources hold extraction for
retry/review rather than imply absent fields. Failed per-source manifests are retained in the design
job's `result_json.sourceExtractionFailure`. PDFs are read individually to preserve
attachment identity. Both native text and Gemini process the first 100 pages at
most. The review workspace and specification PDF identify any omitted pages.
Referenced raster drawings in DOCX files use the normal image reader and retain
their parent document in the source manifest. The extraction model also makes
one targeted second pass for missing or unverified fields before accepting the
extraction.

Design extraction retains long spreadsheet cells in full, splitting them across
1,000-character chunks with repeated worksheet/cell references and continuation
labels. The search ingestion reader keeps its existing 400-character cell excerpt
limit. The design reader still enforces the workbook file, decompression, row,
column, cell and document limits, plus the overall 500,000-character context limit.
Uncached formulas and actual extraction limits still block incomplete evidence;
their safe reason is now retained in the job's error and source manifest.

The design reader extracts the first 40 visible worksheet tabs in workbook order,
while search ingestion keeps its strict 20-sheet limit. Hidden tabs do not consume
the design allowance. Additional tabs are omitted with an INFO log and an explicit
extraction-scope note in the source text; the source manifest records
`spreadsheetExtraction` with the limit and truncation flag. This authorized sheet
cutoff does not raise `workbook_incomplete`; the other limits above remain enforced.
Contract pricing documents commonly have one worksheet per trade package; the row, cell,
chunk and context limits above still bound their total size. Item `3342464181`
(job `80c7df2f`) failed all three attempts on a 33-worksheet (27 visible) pricing
schedule of about 5,600 rows. Read with the design allowance, its visible sheets
yield 236,000 characters without a notice. A blocking workbook error now names its
own remedy: recalculating uncached formulas, or supplying a smaller export or
splitting the workbook for a size limit.

XLSX/XLSM formula cells with an explicit cached empty string are valid blanks;
absent caches remain errors and cached numeric zero is preserved. These parser
fixes need no schema migration or pipeline-version change. Deploy the updated design
worker and matching services, then use item-scoped reconciliation with
`--retry-failed` for unchanged inputs whose earlier permanent workbook errors are
retained. Normal notifications do not automatically retry those failures.

A design job now fails on its first attempt when every incomplete source was
rejected on its own unchanged bytes: oversize non-archive sources, unreadable PDFs/archives,
PDFs beyond the PDF reader's safety limits (`pdf_parser_limit`), incomplete workbooks,
and empty, encrypted or expansion/member/depth-limited ZIPs
(`PERMANENT_SOURCE_ERROR_CODES`). Retrying cannot change these until a replacement
file creates new input. Reconciliation treats such a failed job as exhausted for its
input identity. Provider/transcription failures, `no_readable_text` and
transcribed-text limits keep the bounded retry, including when they accompany a
permanent rejection. On 12 November, a 491 MiB WeTransfer ZIP (item `3353889887`,
jobs `65d14c7f`/`ecc45db0`) and a 128-byte MacBinary header attached in place of a
PDF (item `3305268547`, job `e3e10183`) each repeated the same rejection on all
three attempts. Oversized ZIPs now follow the manual source-review path below.

Text limits on text read directly from the source bytes are permanent too:
`plain_text_limit` when one TXT/CSV/TSV/JSON/XML/HTML, workbook or Word-body source
exceeds 500,000 characters, and `archive_plain_text_limit` when such text alone
exceeds a ZIP's shared text budget. `source_text_limit` and `archive_text_limit`
remain for budgets reached with PDF/image transcriptions, whose length can differ on
retry. On 7 December, jobs `1cc9fdee` (item `3416564109`) and `a476415e` (item
`3418486779`) spent all three attempts on the same TaperedView height-grid text limits.

DWG drawings are intentionally skipped, including inside ZIP archives. Their
identity/hash and `skipped:dwg` status remain in the source manifest; they are not
sent to the model and cannot supply field evidence. The remaining readable sources
can proceed to extraction and publication.

TaperedView per-scan measurement exports inside a `Scan_<n>` folder
(`height_grid_<n>mm.csv`, `fall_survey.json` and `fall_survey_points.csv`) are
likewise read only for their audit hash and recorded as `skipped:survey_data`. These
dense height grids, contours and fall points (0.4-1.7 million characters each for the
items above) are not sent to the model and do not consume the ZIP text budget; they
record the measured existing fall, not the requested tapered fall. The project
summary, `project.json`, annotations and previews are still read, and the same
filenames outside a scan folder are read normally.

ZIP attachments and configured source ZIPs within the 40 MiB limit are expanded
in memory. Each read member retains its own source ID, archive-qualified filename,
content hash and parent
source ID. Nested archives share a budget of 100 MiB expanded bytes, 200 entries
(including directories) and three archive levels. Every archive and readable member must
also fit the 40 MiB source limit, and extracted text remains subject to the
500,000-character context limit. No archive paths are extracted to disk; a
downloaded ZIP above 40 MiB may be read from its downloaded file, and a nested ZIP is
streamed to a private temporary file, as described below.
Containers
are recorded as `expanded:archive`; only readable members can supply evidence.
Unsupported document formats are audited as `skipped:unsupported_format`, including
ZIP members; they supply no field evidence and allow readable sources to proceed.
Unsupported archive OBJ/MTL mesh/material members have a separate metadata-only
path: they remain compressed and receive `review:unsupported_archive_member`.
Their records retain the verified containing-archive hash, member index, declared
size and directory CRC, with no claimed member content hash or verified member
size. They cannot supply geometry or field evidence, and their unexpanded bytes
do not consume the 100 MiB actual expansion-work budget. Other unsupported formats
keep the existing hashed, expansion-bounded handling. Encryption, entry-count,
nesting and supported-document limits remain enforced.
Corrupt, encrypted or empty archives and supported non-archive members that fail
to read still hold extraction for retry/review. The design workbook reader also
accepts 40 MiB inputs; the independent search ingestion workbook reader retains
its 20 MiB input limit.

The ZIP processing limit remains **40 MiB**, measured on the bytes the reader
actually processes. Compressed OBJ/MTL members, which are recorded from the central
directory and never expanded, do not count toward it. A downloaded supplementary ZIP
above 40 MiB is hashed in bounded chunks and verified against its download identity;
when its remaining bytes fit, it is read from its downloaded file (never loaded whole
into memory or extracted to disk) under the unchanged member, expansion, depth and
text limits. Otherwise it is not opened beyond its central directory or sent to the
model; its original filename, byte count and hash are retained with status
`review:oversized_archive`. A ZIP above 40 MiB inside an email is still judged on its
whole size and referred for manual review before any member is read. Readable emails
and other sources continue through analysis.
The worker logs this policy outcome at INFO rather than failing/retrying extraction
solely because the ZIP is oversized. Other archive limits remain unchanged.
Item `3381414648` (job `823f5115`) supplied only a 49.55 MiB TaperedView ZIP, of
which 41.9 MiB was compressed OBJ mesh and about 7.7 MiB was five preview images,
JSON annotations and a project summary. It is now expanded: 12 members are read
and 10 mesh/material members are referred for review.

When no source in the inventory was read (every source was skipped or referred for
review), analysis now stops before any model request with `No readable source`, and
the job fails on its first attempt as a permanent source failure. Previously that
item's empty inventory reached the model and failed all three attempts with
`Source manifest is empty or contains duplicate identities`. Only new input can
change the outcome.

A ZIP nested in another archive is judged on its own processed bytes, so compressed
OBJ/MTL members inside it no longer count toward the 40 MiB limit, and its container
bytes are not counted in the parent's. When reached, it is streamed in 1 MiB chunks
to a private temporary file (never its archive path), hashed and read like a
downloaded ZIP; its processed bytes join the shared 100 MiB expansion budget. If they
exceed 40 MiB, only that nested ZIP is recorded as `review:oversized_archive` and the
parent's other members are still read. Nested containers share a 512 MiB unpacking
allowance per archive; an archive whose nested ZIPs would exceed it is referred as
`review:oversized_archive` (code `nested_archive_limit`) before its members are read.
Item `3412696683` (job `4fd96d99`)
supplied only a 185.1 MiB ZIP of four nested TaperedView ZIPs (35-65 MiB each, mostly
OBJ mesh). The whole ZIP was referred unread, and the job failed with `No readable
source`. It is now expanded: about 21 MiB of previews, JSON and summaries are read,
and 26 mesh/material members are referred for review.

Specification Review and the PDF explicitly recommend downloading/reviewing the
original ZIP, recording necessary specification corrections or supplying smaller
files, and state that its contents were not used. The existing publication policy
can publish a PDF with this source-review warning; final completion requires an
audited disposition against the current source. Field edits alone cannot clear it.
No schema migration or pipeline-version change is required. After deploying matching
services, explicitly retry exhausted items such as `3353889887` with item-scoped
reconciliation and `--retry-failed`; their stored earlier failure is not automatically
reclassified by deployment.

A ZIP in the Email column (or an already configured source-file column) can also
provide extraction inputs when no `.eml`/`.msg` was supplied. Ordinary empty items
still wait for inputs, and files outside those admitted columns do not expand
scope. ZIP replacement or later email arrival changes the input revision and
retains the normal live-source fences. Name/group/rollout gates are unchanged.

A PDF in the Email column, such as a TaperedView `_Report.pdf`, is also read as a
supplementary source and is part of the input revision, but a PDF alone does not
make an item ready. The intake automation uploads a PDF printout of each email under
the email's own name (`20261207-160629-<hash>.eml` and `.pdf`); a PDF whose name
matches an `.eml`/`.msg` in the column is ignored so the email is not read twice.
Generated AI Data, Matched Projects and specification PDFs are never inputs. Items
`3416564109` and `3418486779` kept their survey report beside the ZIP; it states the
U-value, gradient, product and strip/overlay choice, but was previously ignored.

These source changes need no schema migration or pipeline-version change. On
8 December, only those two of the 17 eligible items had an Email-column PDF that is
not an email printout, so no other item's input revision changes. After deploying
matching design/API/reconciliation/specification services, their next reconciliation
requeues them under the new revision. Item `3412696683` has unchanged input; retry it
explicitly:

```powershell
python -m backend.app.services.design_processing_reconciliation --item-id 3412696683 --retry-failed
```

Files-only extraction adds an application-authored `review:missing_client_email`
source issue. Technical recommendations may come from readable files, but Company,
Contact, Date Received and Hour Received are not inferred from a drawing issuer,
survey contact, visit/export timestamp or file upload time. The request type stays
uncertain until reviewer classification. The generic review panel and PDF warn
that no client email was provided and ask the reviewer to confirm request context,
record corrections and address the source issue before completion.

For item `3354188478`, the supplied TaperedView ZIP is 25.27 MiB and contains about
1.64 MiB of supported JSON/TXT/preview data plus an unsupported 149.46 MiB OBJ mesh
and an MTL file. The supported files can now be read without expanding that mesh
or raising the current ZIP/expansion limits. Both missing-email and unread-mesh
issues remain visible. Deploy matching design/API/reconciliation/specification
services, then run item-scoped design reconciliation to wake its waiting job;
this change needs no migration or pipeline-version bump and does not bulk-backfill
unregistered history. A full model extraction/publication must still succeed in
the deployed environment.

Application-owned failure messages survive the process boundary in worker logs,
`last_error` and `result_json.sourceExtractionFailure` without exposing arbitrary
parser/provider exception text.

Deploy matching API, design/reconciliation and specification workers to recognize
the new statuses. Pipeline revision `output-v12` makes the normal reconciliation
flow re-extract eligible items, including jobs previously blocked by encrypted
PDFs, DWG or ZIP attachments or long spreadsheet cells. No environment-variable or database migration change is needed for
this update. For a job still marked failed after deployment, use the operator command:

```bash
python -m backend.app.services.design_processing_operations retry-failed-job --job-id <failed-job-uuid>
```

Animated images (including GIF, APNG and animated WebP) are intentionally excluded.
They are recorded with their original identity/hash and `skipped:animated_image` in
the source manifest, are not sent to the model, and do not block extraction or PDF
publication. Static images continue to be processed. Skipped images cannot supply
field evidence; genuine failures in other sources still require retry/review. Deploy
the matching extraction and specification workers so both recognize this skip status.

Encrypted PDFs are also intentionally excluded, including email attachments,
configured supplementary sources and PDFs inside nested ZIP archives. `pypdf`
checks encryption before any PDF bytes are sent to Gemini, including owner-only
protection with an empty opening password. Skipped PDFs retain their filename,
source identity, content hash and `skipped:encrypted_pdf` status in the manifest,
with no extracted text. They cannot supply field evidence and do not block the
remaining readable sources or publication. Malformed PDFs still require
retry/review. Pipeline revision `output-v12` enables reprocessing of affected
eligible items. Install the updated requirements and deploy matching API,
design/reconciliation and specification workers; no database migration is needed.

The holding item's confirmed TP Ref selects the project. Multiple linked projects
still fail the refresh. Verified conflicting technical values publish their roof
scopes and alternatives for review. Drawing
selection prefers an exact requested reference; a unique active replacement in the
same numbered drawing series can supply a newer letter revision. An unrelated roof
or ambiguous series requires review. With no requested reference, a sole active
drawing can be selected. Candidate project-match scores do not select a project.

A verified baseline TP/AX drawing reference may identify the existing drawing being
amended when no requested reference is present. It passes the same source, excerpt,
value, issuer and date checks as requested evidence. Distinct baseline references
remain blocking even if their dates differ. This lookup does not promote historical
materials, calculated U-values or revision fields into requested specifications;
the selected drawing's current CRM fields retain the established precedence rules.
The baseline citations are retained under `source_json.drawingSelection`.

When a linked project has several drawings but the request has neither a requested
TP reference nor a verified baseline identity, the publisher now produces a PDF
with **Drawing Reference: Review required**. It uses verified email/attachment and
holding-item values plus the linked project's title, and skips project specification
rollups and all drawing-specific fields. Drawing Reference and Revision remain null
when absent; manufacturer references such as `RLTF-002` are not treated as TP refs.
`drawingSelection.status = unassigned` records the candidate drawing identities and
`drawingItemId` stays null. A populated holding Drawing Reference participates in
selection before drawing fields are read, so confirmation can resolve the review
on a later refresh. A conflicting or unverified requested/baseline TP identity,
an unmatched specified drawing among existing drawings (except a non-TP/AX
two-letter prefix, which publishes for review as described below), multiple linked
projects, or an incomplete source read still blocks replacement.

The October 31 two-email replay resolved `3312713363` through its verified baseline
`TP18675_26.01 - C`. For `3315502554`, the email-only review path retained the Atrium
request's `0.13` / `0.35` U-values and requester instead of importing another drawing's
CRM specification. These are local source-resolution checks, not production uploads.
Deploy the updated specification publisher; its existing retry schedule picks up
these items. This change uses the retained `output-v15` evidence and requires no
database migration, extraction rerun or environment-variable change.

Holding Date Received and Accounts supply current enquiry date and Company. The
linked project's `text3__1` supplies its current title. These mappings assume Accounts
represents the company that should appear on the CAD drawing. Legacy drawing mirror
IDs are supported for Company, Contact, Surveyor, U-values, product, deck and revision.
Exact matching column titles cover other specification fields. Unconfigured missing
columns allow email fallback; explicitly configured missing columns fail the read.
Mirror reads retain typed values and linked item identities rather than splitting
comma-separated display strings. People fields/mirrors resolve person/team IDs to
names through Monday's Users/Teams API and retain both identities and names. The
token needs the corresponding read permissions; unavailable identities fail the read.

For different board schemas, configure explicit IDs using JSON, for example:

```dotenv
PERFORMANCE_SPECIFICATION_COLUMN_MAP={"holding":{"Scale":"text_actual_scale"},"project":{"Membrane":"text_actual_membrane"},"drawing":{"VCL":"mirror_actual_vcl"}}
```

Keys are exact PDF field labels; valid scopes are `holding`, `project`, `drawing`.
Incoming Information is ignored even if mapped. Confirm live schema/token access
against the deployed `MONDAY_API_VERSION` before enabling broad publication.

Embedded email attachments and separate ZIPs uploaded beside `.eml`/`.msg` files in
the holding item's Email column are included automatically. No additional setting is
needed for those ZIPs. A supported email remains required; ZIP-only items are not
ready for design processing. Other standalone Email-column file types remain ignored.
The ZIPs participate in the extraction revision and existing archive limits/exclusions
still apply.

To include files from other holding-item source columns, configure their actual
file-column IDs on **all** matching
API/design/reconciliation/publisher services:

```dotenv
DESIGN_PROCESSING_SOURCE_FILE_COLUMN_IDS=["file_actual_source_documents"]
```

The default is `[]`. These files participate in the extraction revision, so adding,
removing or replacing one triggers fresh extraction. Subscribe those columns to the
existing holding-board column-change webhook. Email/AI Data/matched-output column
IDs are rejected here; generated export filenames are also excluded. This setting
does not automatically include attachments on linked boards.

Deploy the matching API, design worker, reconciliation and specification-worker
release for same-column ZIP intake. The current pipeline is `output-v20`, which
retains the 40 MiB source/archive limit and unsupported-format skips while adding
transcription reuse, native text and early read-only review previews.
Included ZIP metadata changes affected items' input revisions; the pipeline
revision requires fresh extraction of otherwise eligible items. For existing
eligible items, inspect item-scoped reconciliation with `--dry-run` before running
normal reconciliation to queue the current input. Normal reconciliation can also
produce the existing design outputs according to its configured mode.

## Deployment

Specification rollout now has independent controls. `PERFORMANCE_SPECIFICATION_MODE`
is `off` by default, even if the existing master flag is true and design processing
is already enabled. It never inherits `DESIGN_PROCESSING_MODE` or the design
allowlist. `PERFORMANCE_SPECIFICATION_ALLOWLIST_ITEM_IDS` accepts CSV or JSON-array
positive Monday item IDs, defaults to `[]`, and must be nonempty in specification
`allowlist` mode. The master `PERFORMANCE_SPECIFICATION_ENABLED=true` is required
for rendering even in shadow, publication and approval. The separate
`PERFORMANCE_SPECIFICATION_REVIEW_ENABLED` flag controls reviewer mutations;
permitted saves can remain pending while the master processing flag is false.
Use the [step-by-step deployed guide](SpecificationReviewFrontend.md#deployed-setup-and-rollout)
for configuration and Item View setup. Existing design outputs and `AUTO_SYNC_*`
ingestion retain their own policies.

1. Stop/drain API and worker versions that will be replaced. Apply migration
   through `0021_processing_acceleration` with
   `python -m alembic -c backend/alembic.ini upgrade head`.
2. Deploy matching API, ingestion/metadata/design workers and the new publisher.
   Start with `PERFORMANCE_SPECIFICATION_MODE=off` and review mutations disabled.
   Explicitly select the new mode during staged verification; an upgrade never
   enables it from existing design settings. For private verification use
   `PERFORMANCE_SPECIFICATION_ENABLED=true`, `PERFORMANCE_SPECIFICATION_MODE=shadow`
   and `PERFORMANCE_SPECIFICATION_REVIEW_ENABLED=true`. Keep existing extraction
   and reconciliation services running; `DESIGN_PROCESSING_MODE=enabled` may
   remain unchanged for CSV, preview and matched-report output. Restart the review
   API, publisher and specification-enqueue/reconciliation processes with matching
   specification settings. The publisher runs as another service:
   `python -m backend.app.services.performance_specification`.
3. Extraction identity is now `output-v20` (`output-v9` introduced source evidence;
   `output-v10` added DWG skips and bounded ZIP extraction; `output-v11` preserves
   long spreadsheet cells; `output-v12` skips encrypted PDFs; `output-v13` validates
   recovery against source text and retains request constraints; `output-v14` repairs
   request-note citations and verifies revisions from separate title-block cells;
   `output-v15` adds bounded drawing detail views and audited date/issuer/scope repairs;
   `output-v16` adds literal image regions, client-request context and applicable
   existing-deck evidence; `output-v18` adds the intent/reference/candidate sidecars
   and evidence-v3 contract; `output-v19` admits 40 MiB source/archive inputs and
   audits unsupported formats as intentional skips; `output-v20` adds native text,
   per-source transcription caching and earlier review visibility). The CAD publication contract is now
   `performance-specification-v5`. The canonical CSV row count and 18 specification
   labels remain unchanged; Reason for Change explicitly identifies an AI
   recommendation, separate from the human-owned Monday classification. Run
   activation-bounded design reconciliation or explicit item-scoped backfill to
   refresh eligible Landing Zone items. Old extraction records without the versioned source/evidence
   contract wait for this refresh. Changing only the publisher flag does not refresh
   historical extraction evidence.
4. Review shadow artifacts and translation warnings in the private artifact bucket
   and `performance_specification_artifacts`, plus `performance_specifications.review_json`.
   Review statuses distinguish blocking `conflict`/`source_failure` from successful
   `published_with_review`/`rendered_with_review` outputs and non-failing
   `source_waiting` (current extraction pending; no retry escalation). A fully resolved refresh
   clears processing diagnostics; durable reviewer decisions and approval history
   are retained. Then use `PERFORMANCE_SPECIFICATION_MODE=allowlist` and a nonempty
   `PERFORMANCE_SPECIFICATION_ALLOWLIST_ITEM_IDS` to validate a few items before
   changing the specification mode to `enabled`. Specification `allowlist`
   restricts specification queueing/claims, CAD translation, private rendering,
   reviewer edits, publication and approval. It does not restrict the independent
   design CSV/preview/matched-report workflow. Queued work outside the list remains
   pending and is filtered before claims. Owned work removed from the allowlist is
   fenced at checkpoints; already-sent external requests may finish.
5. Subscribe holding input/lifecycle changes and source project/drawing changes
   to the existing authenticated Monday webhook endpoint. Audit and provision
   drawing subscriptions on the **main/parent project board**, using `create_subitem`,
   `change_subitem_column_value`, `change_subitem_name`, `move_subitem`,
   `subitem_archived` and `subitem_deleted`. Ordinary project, Account, Contact and
   mirror-source records use their own board's name/column/archive/delete/restore
   events. Use [the subscription templates](scripts/specification_source_webhooks.graphql)
   and [Monday's webhook reference](https://developer.monday.com/api-reference/reference/webhooks).
   Monday has no `subitem_restored` event; periodic source checks cover restored
   drawings. The specification dependency index includes detected and
   candidate project/drawing identities even without a holding TP Ref relation;
   explicit reviewer selection narrows it and removes obsolete links. Dependencies
   are recorded during source resolution, including review-required outcomes;
   periodic checks repair missed events. Generated AI Data and Matched Projects
   column events are ignored. Holding Accounts and Date Received edits do not
   override email/reviewer values or change the PDF's semantic identity.

The durable-extraction checkpoint queues specification work before unrelated legacy
file publication, including specification shadow/recovery paths. An ignored later
scalar write does not generate another translation or PDF. Set
`PERFORMANCE_SPECIFICATION_MODE=off` to stop specification work and make review
read-only, or disable `PERFORMANCE_SPECIFICATION_ENABLED` to pause processing
while otherwise permitted reviewer saves remain pending. Both retain decisions
and existing files. Restart affected services with matching policy values. Do not
restart an older active-group publisher against the new contract. Phases 6 and 7
provide the reviewer API and interface; live Item View registration and allowlisted
deployed checks remain Phase 8.

No credentials are stored in queue records. The publisher uses
`MONDAY_INGESTION_ACCESS_TOKEN`, configured Gemini credentials, and private
`DESIGN_PROCESSING_ARTIFACT_BUCKET` storage. It requires no CAD integration or public
artifact URLs. Enabling this setting does not provision webhooks or start a process.

For a specification-only Render allowlist test of holding item `3320074395`, deploy
the same updated commit to the API, design-processing worker, reconciliation service
and specification worker. Configure the specification settings consistently, while
allowing existing design outputs to continue independently:

```dotenv
DESIGN_PROCESSING_MODE=enabled
DESIGN_PROCESSING_WORKER_ENABLED=true
PERFORMANCE_SPECIFICATION_ENABLED=true
PERFORMANCE_SPECIFICATION_MODE=allowlist
PERFORMANCE_SPECIFICATION_ALLOWLIST_ITEM_IDS=3320074395
PERFORMANCE_SPECIFICATION_REVIEW_ENABLED=true
```

The independent-control change needs no database migration or extraction-version
bump; the full review feature still requires migration `0019_specification_review`.
Ensure old worker instances have stopped; a worker on older code still uses its
old claim policy. The new specification mode defaults to `off` until explicitly
configured. Other ingestion/search services keep their existing scope.

In the deployed design-worker shell, run:

```bash
python -m backend.scripts.check_design_processing_gemini --live
python -m backend.app.services.design_processing_reconciliation --item-id 3320074395
```

Leave the design and specification workers running. The first command is a synthetic
provider check; the second queues or coalesces the item's extraction. When extraction
is current, the specification workflow runs automatically. To request an immediate
specification check after extraction finishes:

```bash
python -m backend.app.services.performance_specification --once --item-id 3320074395
```

Check the target's design job and `performance_specifications.last_error/review_json`.
The specification backlog still includes held unlisted work; in specification
allowlist mode only listed items are eligible to be claimed. Changing
`PERFORMANCE_SPECIFICATION_MODE` to `enabled` makes otherwise eligible pending
specification work claimable again. The design backlog follows its independent
mode. Historical uploaded files are preserved during the test.

The earlier evidence-matching and inline-review update introduced the
`performance-specification-v3` publication version, which created a new PDF
revision instead of reusing an older PDF that omitted unresolved field details.
Read-only replay of item `3320074395`'s stored extraction and recorded CRM precedence
cleared the scale, page size, title, contract-number and insulation evidence errors.
Decking publishes a review note listing `Timber (18mm)` and `Concrete` with their
roof scopes. `BauderROCK` is verified as the raw requested product; if translation
cannot establish an exact permitted CAD product, its field publishes the raw value
and unresolved mapping details. Confirming the target/current CRM values removes
these review notes. The new PDF can be published while these decisions are pending.
Check `review_json.status` and the artifact's `model_version`: a `published` older
artifact joined through `current_revision` can also be a retained earlier PDF if
an incomplete source read or invalid response blocks the latest refresh.

The publisher polls its database every five seconds. Requests coalesce using the
existing debounce setting; idle completed records are rechecked every
`PERFORMANCE_SPECIFICATION_RECHECK_SECONDS` (default 3600). Periodic discovery uses
registered design items and durable scope observations, with bounded, fair due
checks and a live scope read before work. It creates missing records, revives
eligible cancelled records and repairs obsolete publication/source policy. Repeated
reconciliation does not increment generations or delay already scheduled work.
Settled and excluded items retain their recheck delays.

Discovery does not admit unregistered historical items or create missing extraction.
The design reconciliation activation boundary and explicit item-scoped backfill
still govern admission. Specification mode `off` prevents processing and makes the
review read-only; `shadow` permits private rendering when the master processing
flag is true, and edits when review is enabled, but no Monday publication/approval;
`allowlist` restricts processing, edits and publication/approval to listed items;
`enabled` admits all otherwise eligible items. Keep these specification settings
consistent on all affected services. For older Landing
Zone items without current extraction, run item-scoped design reconciliation first.
To request a specification check for an existing registered item:

```powershell
venv/Scripts/python.exe -m backend.app.services.performance_specification --once --item-id 1234567890
```

Use [the read-only diagnostic query](scripts/diagnose_performance_specifications.sql)
to inspect items currently visible in the Monday board's groups. From the
repository root, generate a fresh query with the Monday ingestion credential.

```powershell
venv/Scripts/python.exe -m backend.scripts.export_specification_live_items --sql | Set-Clipboard
```

Paste the generated query into your SQL editor. The snapshot determines membership
and group totals, including for items with no Task or design registration. The
query excludes the Completed Folder. PostgreSQL supplies the stored extraction,
review and artifact data for the remaining items.
Set `scope_settings` from the deployed board/group settings and supply the
full expected pipeline identity when checking upgrades. Set `processing_identity`
to the fingerprint returned by `monday_item_availability.processing_identity()` in
the deployed worker environment for worker-specific Monday observations. A blank
selector (`NULL`) uses the latest stored observation across identities. The query
reports extraction and artifact freshness, queue state, prepared drafts, published
artifacts and approval history. Approval still requires live scope, authorization
and exact artifact checks.

## Recovery and CAD discovery

Source values, provenance, extraction identity and model/prompt/template version form
the specification revision. Polling timestamps and unrelated CRM edits do not change
it. Unchanged inputs reuse the persisted translation and verified PDF bytes.
Each v2/v3/v4/v5 artifact stores its immutable `source_json`, including field provenance and
source texts; later refreshes cannot overwrite that revision's evidence. The current
record's `source_json` remains the last successful source snapshot. Pre-v2 artifact
snapshots are null because their historic inputs cannot be reconstructed reliably.
Generation/lease checks fence superseded workers. Temporary source/model/storage
failures retry with capped backoff and preserve the last successful document.

Files use `Project_Performance_Specification_Details_<item_id>_<revision>.pdf`.
Configure CAD discovery to match this prefix/title, since AI Data also contains the
older preview PDF. Publication appends the verified replacement, records its asset
identity, then removes prior ledger-owned specifications. Lost upload responses are
recovered by deterministic name/size adoption; duplicate matches stop for review.
Publication is not an atomic Monday transaction. Reconciliation rechecks live scope
and inputs, and superseded uploads remain tracked for replacement cleanup.

The three new tables are independent of snapshot retention, like the existing
design-processing artifacts; completed projects retain their published documents.
Disable `PERFORMANCE_SPECIFICATION_ENABLED` to stop new processing. Do not downgrade
the database until all matching application/worker processes have stopped.

## Verification

The current release requires fresh `output-v17` extraction and uses
`performance-specification-v4` PDFs. Deploy matching API, design, reconciliation and
specification workers, then run the normal reconciliation for the allowlisted items.
No additional database migration is needed. The publisher compares the **full**
configured pipeline identity, including model/thinking settings; matching stored
desired/analyzed identities alone cannot authorize reuse of an older extraction.
Retained PDFs remain available until a verified replacement succeeds.

### November 1 source-email and retry corrections (`output-v17`)

The email reader preserves a separate, hashed HTML text alternative alongside the
plain body. Literal HTML Content-IDs associate signature images when Outlook/Apple
plain text contains only an image filename or object placeholder. HTML gateway
footers outside the outer Word email container belong to its sender, rather than
the last forwarded correspondent. Apple reply headers also delimit messages.
Company/Contact may use a verified earlier signature from the same sender; another
sender's signature remains excluded. The selected client enquiry date is unchanged,
and older signatures cannot date technical drawing/material facts. Excluded
identity candidates retain their reason in provenance.
An unsupported company citation to a website address can move to one literal logo
region only when its Content-ID proves it belongs to that same signature. Repeated
uses by that sender are allowed; branding associated with another sender is not.
The claimed company name is preserved exactly, never derived from the domain.

Contact can reorder an exact, single `From: "Surname, Given name" <address>` header
without inventing name parts. A complete literal drawing reference remains valid
when a response redundantly splits it at the underscore. Deterministic date repair
restores a uniquely verified equivalent literal Date/Sent header. If the model cites
another actual header in the same email, a technical excerpt can be rebound only
when it occurs in one distinct message and is absent from the cited message; the
literal containing header supplies both date and direct/forwarded role, with a
before/after audit. Invented dates and repeated quotations still block. Long request
notes can be split at whitespace only after the entire original contiguous excerpt
verifies; all words survive, each citation remains bounded, and unverified or
over-limit responses still block publication. No material aliases are inferred.

Actual NUL characters in extracted source text become spaces before prompting and
verification, preserving token boundaries and original file hashes. Literal
`\\u0000` text is unchanged. Model-introduced NULs are rejected before persistence.
Legacy stored payloads should be replaced by fresh extraction, not bulk-edited with
SQL string replacement. Empty/failed text and size-limit errors carry safe source
codes such as `no_readable_text` and `source_text_limit`.

CAD values are single-line fields. Before translation and validation, line breaks
and other whitespace runs in every resolved text value collapse to single spaces,
not only Company/Contact; for example, a two-line title-block project name for item
`3318408522` previously failed with `CAD translation contains control characters
in Drawing Title`. Words, case and punctuation must still match exactly, and a
translated value containing a control character is still rejected. The source
snapshot keeps the literal evidence, so specification revisions and already
published PDFs are unchanged; only the specification publisher needs redeploying.

Scale evidence still verifies literally: a lone `1:50` citing `scale: 1/50 @ A1` is
rejected. When the same claim (source, scope, issuer, role and date) also has a
verified literal candidate stating the same ordered ratio, a reformatted `1:50`,
`1/50` or `1 to 50` sibling is marked `repaired` instead of blocking extraction;
recovery may likewise replace it with that literal and record the audit entry.
`50:1`, `1:500` and values with extra text such as `1:50 @ A1` remain distinct.
This resolved item `3318413027` (job `5af08583`) offline from its stored failure
payload. It is a verifier change only, so `output-v17` is unchanged and no
re-extraction is forced; deploy the design worker and specification publisher.

Drawing references read typographic dashes (U+2010–U+2015 and U+2212, such as
Outlook's en dash in `TP18954_26.03 – A`) as `-` when parsing, comparing and
matching CRM drawings. The supporting excerpt must still match its source exactly,
and the number and letter cannot change. The resolved Drawing Reference/Revision
use the standard `-` for CAD export, while provenance keeps the literal value.
This resolved item `3317798940` (job `feffdc95`) offline from its stored payload.

A literal D.S or bare drawing reference without verified TaperedPlus issuer
evidence (for example, labelled `AXTER`) no longer fails extraction, because only
Monday CRM can confirm it. It resolves with the non-blocking issue `Drawing
Reference requires Monday CRM confirmation as a TaperedPlus drawing`, and its
candidate is marked `crmConfirmation: required`. The publisher accepts it only
when it matches a CRM drawing; otherwise it requires review (`Requested
drawing/roof is missing or ambiguous` or `Reference is not a verified TaperedPlus
drawing`). An unevidenced `TaperedPlus` issuer claim, a value absent from its
excerpt, or a non-reference value is still rejected. This resolved item
`3319900903` (job `e30fd92c`) offline.

A two-letter reference typed with `-` in place of the `_` before its version
(`TP18245-26.10 – B` for `TP18245_26.10 - B`) follows the same Monday CRM
confirmation path instead of being rejected as not TaperedPlus-issued. The shared
parser still never accepts that form, so the candidate is marked
`crmConfirmation: required` and resolves with the non-blocking unconfirmed-reference
issue. Its resolved value uses the canonical `_` form (provenance keeps the literal),
so an exact CRM drawing match confirms it automatically; otherwise the reviewer
selects the drawing. Both spellings count as one value, not a conflict. A `TP` prefix
supports its own TaperedPlus issuer claim; another prefix with an unevidenced
TaperedPlus claim, a value absent from its excerpt, or a reference without a dotted
version is still rejected. Item `3406443915` (job `b604bbec`) failed all three
attempts on this spelling; a read-only replay of its stored payload now resolves
with no blocking issues. This changes the verifier only; `output-v22` is unchanged.

Target U Value and Target Min U Value ignore spacing between the number and its
`W/…` unit (`0.15 W/m²K` = `0.15W/m²K`) when verifying a value against its excerpt
and comparing candidates, so both forms do not create a value conflict. The
number and unit text must still match. This resolved item `3319691617` (job
`9f990ae5`) offline. Replaying all 1,104 stored extractions and recent failure
payloads changed only these two failures, so existing published PDFs are unchanged.

Specification templates mark unresolved text with `***…***`, and the verifier still
rejects a value that drops those markers. During extraction, a deterministic repair
restores them only when the value's words, in order, form one unique contiguous
passage of its own verified excerpt with balanced markers; changed, reordered or
ambiguous values are left for the verifier to reject. Each repair is audited as
`Verified literal template-marker repair`. For item `3316985606` (job `84ec79b2`),
`Polyester reinforced ***PVC/ FPO*** single ply membrane` is restored and Membrane
publishes as a reviewable conflict with the email's `single ply`. Stored
extractions are not re-resolved by this repair, so published PDFs are unchanged.

A rejected candidate is `redundant`, rather than blocking extraction, only when its
literal excerpt verified and just its value or request date did not, the value's
words occur in that excerpt in order, and a verified **undated** candidate states
the same field, value, scope, issuer and role. The undated candidate already keeps
that scope out of date-based selection, so the duplicate cannot add a value,
supersede another or reorder the scope. Different values, scopes or issuers and
unverified excerpts still block; a dated twin is covered by the next paragraph. For item
`3312851487` (job `18700b4f`), each roof plan's `University of Kent, Darwin College`
/ `Registry Roof` title verified undated, but its copy dated by the forwarded 27
October 14:38 message and the later outlet plans' comma-joined title-block lines did
not. In an offline replica of those stored candidates, Drawing Title now resolves as
the reviewable Darwin College/Registry Roof conflict; the live retry still depends
on its new model response. When such a conflict masks an unverified candidate, the
failure also logs `unverified_candidates` with fixed verifier reasons only, never
values or excerpts.

A candidate rejected only because its request timestamp could not be verified is
also `redundant` when a verified candidate states the same field, value, scope,
issuer and role, **and** every verified candidate for that field states that one
value. Its excerpt, scope and value already verified, and with a single value its
claimed date or direct/forwarded role cannot add, supersede or reorder anything;
the verified candidate's date remains the one selected. If the field has another
verified value (another roof's or a later request's), the copy still blocks,
because its real date could change which value is current. Since 11 December a
value on another roof no longer blocks it (see below). Responses commonly
repeat a forwarded fact with the carrying email's date and `direct_request` role.
For item `3352626143` (job `4b0b514d`), Membrane `VM Zinc membrane`, VCL `Aludex
Max` and Decking `18mm` each verified at the forwarded 11 November 16:09 message,
and their copies at the carrying 12 November 09:51 email failed all three
attempts; item `3345815639` (job `9e9bcffb`) failed the same way on Tapered
Insulation. A read-only replay of the 69 current-version stored extractions
changed none of them; among 37 recent failure payloads it cleared only these
same-value copies and the underscore citations below.

Excerpt and value matching treats `_` as a word separator, so a subject such as
`FW: B265674_Bermuda Road Retirement Living` supports `B265674` and `Bermuda Road
Retirement Living` as whole tokens. Truncated tokens (`B26567`, `265674`) still
fail. Drawing Reference and Revision citations keep `_` as part of the identifier,
because it joins a TP number to its revision (`TP18954_26.02 - A`): an excerpt or
value starting after that underscore still fails. Item `3345436089` failed three
jobs (`0c498572`, `ae9b0976`, `8bc1710e`) because no Drawing Title or Bauder
Contract Number citation could ever verify.

Before schema validation, an evidence citation whose `value` or `snippet` is empty
or whitespace is dropped and audited as `Dropped blank evidence citation`. It
claims no checkable fact, so a populated scalar left uncited enters targeted
recovery and the normal evidence gates instead of failing the whole extraction
with `string_too_short` (item `3345436089`, job `8bc1710e`, first attempt).

These three changes affect only the verifier and the pre-validation step, so
`output-v20` is unchanged and no re-extraction is forced. Already failed jobs keep
their exhausted attempt budget; after deployment, confirm each job is still the
current input and use the documented operator retry.

A U-value restated with a unit is also `redundant` when a verified bare value cites
the same source, excerpt, scope, roles and date, states the identical number, and
the unit occurs in that excerpt. In `U-Value*: 0.22 W/m²K (0.18 Target)` the unit
is printed beside 0.22, so `0.18 W/m²K` is not literal, but it adds nothing to the
verified `0.18`. The issuer is not compared, because it is verified only for
Drawing References. A different number, unit, roof, date or excerpt still blocks,
as does a unit-bearing value without a verified bare sibling. Item `3319900903`
(job `e30fd92c`) failed all three attempts on this duplicate (`AXTER LTD`, `ROOFS 2
& 3`); its Target U Value now resolves to `0.18`.

A candidate rejected only because its value is absent from its excerpt is also
`redundant` when a verified candidate cites the same source and excerpt with the
same scope, issuer, roles and message date, and both values have the same words in
the same order once case and word-separating punctuation (commas, full stops,
colons, quotation marks, brackets and dashes) are ignored. The verified literal
value is the one selected. Punctuation inside a number (`1,500`, `1.5`, `1:80`),
apostrophes (`Cant`/`Can't`), symbols such as `%`, `/` and `&`, and Drawing
Reference, Revision and U-value fields keep their existing literal rules. For item
`3383299718` (job `6c7626a8`), Drawing Title `Premier inn littlehampton` verified
from `Subject: RE: Premier inn littlehampton`, but a copy restating it as `Premier
Inn, Littlehampton` failed all three attempts. A read-only replay of that stored
payload now resolves with no issues. This changes the verifier only; `output-v22`
is unchanged.

A populated scalar with no `requested` citation can never be published. It is now
withdrawn whenever a verified non-request candidate (achieved, baseline, withdrawn
or lookup) states the same value and no applicable candidate states it, reading
reference dashes and U-value unit spacing as presentation, even when the recovery
response restates the scalar. Each withdrawal is audited as `Verified fact is not a
current request`. For item `3305468770` (job `246c1170`), both responses filled
Drawing Reference `FA18910_26.01 - A` and Revision `26.01 - A` from two baseline
citations of an attachment's `PROJECT DETAILS` block, so recovery could never clear
them. Both scalars are now withdrawn and the reference remains baseline identity.

Described existing Decking (a `baseline` Decking citation) supports the Decking
scalar only when it is an applicable candidate. An existing deck that verification
excludes, for example as `Attached email evidence is not part of its adopted current
request`, is now a verified non-request fact like any other, so a scalar stating it
is withdrawn and audited as `Verified fact is not a current request`. Previously every
baseline Decking citation was exempt from withdrawal, and recovery only fills empty
scalars, so such a value could never be cleared. Item `3408952565` (job `686e38a9`)
failed all three attempts this way on 3 December: Decking `225mm Concrete + Cement
Board 12.5mm` came from an existing `TP17492_25.01 - A` drawing inside an attached
email that the current request did not adopt, even though the recovery response
itself said the value should stay empty. A read-only replay of its stored extraction
now completes with Decking empty and no issues; an amendment can still take Decking
from Monday CRM. This changes extraction recovery only; `output-v22` is unchanged.
Already failed jobs keep their exhausted attempt budget; use the operator retry.

When every outer email was sent from a configured internal domain and no external
client request exists (for example, a salesperson asking sales for a design "for" a
named client), extraction now clears Company, Contact, Date Received and Hour Received
and their citations before verification, as it already did for file-only inputs.
Previously only the later analysis step cleared them, so the verifier first excluded
those citations as outside any selected client request and the populated scalars then
failed every attempt. Items `3359486811` (job `d73a99ee`) and `3362399426` (jobs
`d1c91622`, `fa5c9ec3`) failed this way on 16–17 November. This changes extraction
handling only; the pipeline identity is unchanged.

Spreadsheet extraction formats populated row cells with synthetic coordinate prefixes
(`A3=Contract No.: | B3=B252582`). During extraction, a deterministic repair now
restores omitted cell coordinates when a single-line `|`-separated excerpt matches
one unique contiguous span of populated cells in that same workbook, preserving all
cell text, values and metadata and auditing `Verified literal spreadsheet-cell
citation repair`. Non-spreadsheet sources, duplicate rows, skipped cells and changed
values are never repaired. In addition, recovery for non-`Drawing Reference` fields
may now replace a rejected candidate when the verified recovery citation clears a
non-reference `issuer` to `null` (or quotes literal branding from its verified
excerpt without replacing an already quoted issuer), while leaving all `Drawing
Reference` issuer rules unchanged. Item `3371050313` (job `c71174d0`) failed
recovery on `Bauder Contract Number` because initial extraction cited `Contract No.:
| B252582` with `issuer="Bauder"` and recovery repaired it to `A3=Contract No.: |
B3=B252582` with `issuer=null`, which `merge_recovery` refused to merge. Both
changes affect extraction repair/recovery only, so `output-v22` and already
published PDFs are unchanged.

**Final-attempt withholding.** Unverified evidence still fails an attempt and
retries; six of seven such failures on 1–2 December cleared on retry. On the final
automatic attempt of an item with no published AI Data (`latest_published_input_revision`
is null; attempts are counted at claim), the design worker now withholds instead of
failing the item. Each unresolved field's unverified candidates are removed and its
scalar cleared, so the value is never published; a populated scalar without any
citation is withheld the same way. Unverified request notes are removed likewise.
Both are kept in the extraction as `specificationWithheldEvidence` and
`specificationWithheldRequestNotes`. Resolution reports the field with the reviewable
issue `Unverified evidence was withheld after automatic retries; confirm this field`
(its candidates appear in provenance with status `withheld`), which makes the
specification review required. Each source with withheld notes gets a
`request_note_withheld` source issue that must be acknowledged before approval and
is listed in the PDF. AI Data shows the field as `Not provided` with source `Review
required - unverified evidence withheld`, and the worker logs
`analysis_evidence_withheld` with field labels and a note count only. Re-analyses of
published items keep failing for retry, retaining their last published outputs;
invalid model responses, incomplete source reads and other failures are unchanged.
Deploy the matching API, design worker and specification publisher; no migration,
pipeline revision or environment-variable change is needed.

**11 December verifier corrections.** Three evidence failures exhausted their
attempts on 8–9 December because these items already had published AI Data, so
final-attempt withholding did not apply:

- *Inline image placeholders.* Excerpt matching now treats Outlook's `[cid:…]` and
  the HTML reader's `[Image: cid:…]` as a space, in both the excerpt and the source,
  so a quotation that omits one still verifies. A placeholder never joins two words,
  and changed words still fail. Item `3420799943` (job `6327d6e9`) failed all three
  attempts on unverified request notes; the final one quoted email text around such
  a placeholder.
- *Date-only copies on another roof.* A candidate rejected only for its request
  timestamp is also `redundant` when it has a verified twin, every verified candidate
  on its own roof scope states that value, and the field has no project-wide
  (unscoped) candidate. Dates order values only within one roof and between a
  selected roof and project-wide values, so its real date cannot change any
  selection; values on other roofs remain a reviewable conflict. A project-wide
  value, or another value on the same roof, still blocks. For item `3420694354`
  (jobs `f1d76f61`, `7a9ba4b8`), Tapered Insulation `VIP` (L6) copied with the
  forwarding email's date beside `Bauder PIR G16` on another roof blocked five of six
  attempts, including both final attempts.
- *Client identity from another message.* A Company logo (one Content-ID) that the
  selected requester's own message embeds now also verifies when a colleague at the
  requester's external organisation email domain reuses it; Contact never does, and
  other domains' branding and free mailbox domains (for example `gmail.com`) stay
  excluded. Separately, when a populated Company or Contact is cited
  only by literal evidence that verification excludes as `Evidence does not belong to
  the selected client request`, recovery withdraws the scalar, audited as `Verified
  fact is not a current request` with `exclusionReason`, instead of failing every
  attempt. Technical facts from unadopted attached context still fail for retry.
  Company blocked all three attempts of item `3423712315` (job `0b5d0029`) because
  the client's signature logo also appeared in one colleague's 5 August message.

An offline replay of the four stored failure payloads now resolves each with only
reviewable issues (Company verifies for `3423712315`). Across all 421 stored
current-version item extractions nothing changed; of 39 recent failure payloads only
these four and two more of the same patterns (jobs `4198ffad`, `c54aa618`) now
resolve, and none newly blocks. This changes the verifier and extraction recovery
only; `output-v22` is unchanged and no re-extraction is forced. Deploy the design
worker, specification publisher and API together.

**11 December post-deploy recovery and adoption fixes.** Three first-attempt
evidence failures on 11 December recovered on attempt 2, but could exhaust retries
on previously published items where final-attempt withholding does not apply:

- *Inline-image containing-message repair.* For non-client fields citing an inline
  image (`contentId`) uniquely owned by one message in its parent email,
  `repair_message_dates` now mirrors the email-body repair: when the claimed
  `message_date` matches another literal header in that parent email or reformats
  the owning message's timestamp, or `request_role` mislabels `direct_request` vs
  `forwarded_request`, it restores the owning message's literal `Sent`/`Date` header
  and role (preserving `document` when only the date was wrong) and audits
  `Verified unique containing-message image citation repair`. Reused Content-IDs,
  invented timestamps, dates literal in the image itself, and client-identity fields
  are never repaired. Item `3421452415` (job `e1def50a`) failed attempt 1 on
  Tapered Insulation `BauderROCK` from a uniquely owned forwarded inline PNG.
- *Attached-email adoption phrasing and chaser/resend wrappers.* Attachment adoption
  (`_adopts_attachments`) now recognises `look at`, `check`, `address`, and `action`
  alongside the existing verbs while keeping all negative guards (`ignore`, `do not
  use`, `for information only`, `fyi only`). When the selected outer request
  (`messageIndex == 0`) is a short resend/chaser explicitly forwarding the email
  below (for example `"Just sending the below email to sales..."`) without repeating
  `"attached"`, it may inherit attachment adoption from the immediately quoted
  message (`messageIndex == 1`) only when that message is not internal, matches the
  same thread subject, satisfies chronological order (`attached <= below <= outer`),
  and itself adopts attachments; genuinely unadopted attached emails remain excluded
  and continue failing for retry. Item `3424179703` (jobs `1974a3bc` on 9 December
  and `39e25509` on 11 December) failed attempt 1 both days and dropped all four
  technical review notes from `attached-email-1.eml` because the 9 December email
  asked to `"look at the attached email"` and the 11 December follow-up forwarded
  `"the below email"` to Sales.
- *Parenthetical U-value target role repair.* When `Target U Value` is populated with
  no `requested` or `withdrawn` citation and verified `achieved`/`baseline` evidence
  quotes one unambiguous literal `U-Value: <achieved> <unit> (<target> Target)` line
  whose `<target>` matches the populated scalar (bare or with that line's unit),
  `repair_literal_u_value_citations` appends a `requested` citation for `<target>`
  (leaving the original `achieved`/`baseline` citation intact) once every verifier
  gate—including timestamp and adopted-request checks—accepts it, audited as
  `Verified literal parenthetical U-value target role repair`. Achieved values,
  withdrawn targets, competing targets across roofs, and unadopted attached emails
  are never promoted. Item `3430970139` (job `b8b90c77`) failed attempt 1 when
  `Target U Value` was populated from `U-Value: 0.17 W/m²K (0.18 Target)` with only
  `achieved`/`baseline` citations.

A read-only replay of all 426 stored current-version item extractions and 39 recent
failed-job payloads caused zero regressions; only item `3424179703` changed,
restoring `Target U Value`, `Membrane`, `VCL`, a reviewable `Decking` conflict, and
all four request notes with no unresolved issues. This changes extraction recovery
and request-context adoption only; `output-v22` is unchanged. Deploy the design
worker, specification publisher and API together.

The following prefix-only policy describes the earlier `output-v17` release; it
is superseded by the generalized Phase 3 parser described above.

Drawing references whose two-letter prefix is neither `TP` nor the accepted `AX`
family (for example `FA18910_26.01 - A`) are accepted, but never as verified
TaperedPlus drawings. A literal requested or baseline reference parses like a TP
reference: its suffix supplies the Revision, a matching CRM drawing name is
selected, and a newer letter in the same series may replace it. The Drawing
Reference always carries the publishable review issue `Drawing Reference prefix is
not TP; confirm this drawing reference`, including when CRM confirms the name, so
its CAD value is left blank with the reported reference in the PDF. Issuer claims
cannot confirm or reject such a reference, and its value must still be literal.
Without a unique CRM drawing match (none or several active drawings, and no unique
newer letter in the same series), a requested or baseline review-prefix reference
now publishes rather than blocking: the PDF shows the reported reference with the
issue `Drawing Reference prefix is not TP and matches no single linked drawing.
Confirm the drawing reference; drawing-specific CRM values have not been used`, and
`drawingSelection.status = unmatched_review_prefix` lists the candidate drawings.
Like the unassigned path, it skips project specification rollups and all
drawing-specific fields, keeps the reference's Revision suffix and leaves
`drawingItemId` null. An unmatched TP, AX, D.S or bare reference still blocks.
Item `3320450547` (requested `GA13167_24.02 - F`, read from a truncated filename in a
tablet screenshot, with two active F drawings in CRM) and the baseline
`GA13639_24.01 - D` (`3295510085`) and `FA15081_26.03 - B` (`3324209177`) replayed
read-only as publishable review PDFs. The publisher's retry schedule picks them up
after deployment; no extraction rerun or migration is needed.
Three-letter prefixes, `TP`, `AX`, D.S and bare references are unchanged. These
are verifier and publisher changes only, so `output-v17` is unchanged and no
re-extraction is forced. After deploying the design worker and specification
publisher, retry both exhausted jobs with `retry-failed-job`.

The two valid PNG plans for item `3313351849` returned HTTP-success responses with
no text and `finish_reason=RECITATION` in the approved Gemini replay. The provider
defines this as content flagged for recitation ([Gemini API response reference](https://ai.google.dev/api/generate-content#FinishReason)).
Responses now preserve safe `blocked_response`, `incomplete_response` or
`empty_response` diagnostics, including finish/block reasons. Partial text cannot
be accepted as a complete source. Do not repeat unchanged blocked calls indefinitely,
silently skip the plans, or disable provider safeguards. This item needs a reviewed
source/transcription or a provider-side resolution before its review flag clears.
No automatic OCR fallback is claimed to capture diagram geometry or outlet locations.

A controlled drawing-specific prompt trial on 1 November 2026 made one additional
request for each of those PNGs, using the same `gemini-3.8-flash` model and medium
thinking, no sampling override, no SDK retries and a 120-second request timeout.
Calder still returned `RECITATION` (26.458 seconds, no text). Whifflet returned
`STOP` with 29 text regions (19.470 seconds), but declared `READABILITY: PARTIAL`,
including obscured smoke-shaft specifications and unreadable labels/notes. Neither
result was accepted as a complete source, and the item remains blocked. A second
run used both content/model/prompt-keyed cached outcomes with zero network calls.
This two-image trial does not establish a production success rate or performance
benchmark; no runtime fallback was enabled. The next useful input is the original
drawing PDF or a higher-resolution export with the obscured notes reviewed.

Item `3313351849` (job `fb2c8adb`) then exhausted its analysis attempts on the same
two blocks while its specification kept waiting for a current extraction. A source
whose image or PDF transcription returns `blocked_response` with
`finish_reason=RECITATION` (and no prompt block) is now finalised after that one
request as `review:provider_recitation` instead of `failed:GeminiRequestFailure`.
It keeps its identity, hash and safe error details in the source manifest, has no
text, and cannot verify any evidence. The remaining readable sources extract and
publish normally. This is not a silent skip: the specification is published with
review status `published_with_review`, `review_json.sourceReviews`, and a
"Review required" banner at the top of the PDF naming each unread file. A
subsequent readable transcription of the same source clears the flag. SAFETY and
other blocks, prompt blocks, `MAX_TOKENS` truncation and empty responses still hold
extraction for retry/review. Specification revisions hash only the source snapshot
and model version, so unaffected items do not republish. `output-v17` is unchanged
and no re-extraction is forced. Deploy the design worker and specification
publisher together (an older publisher rejects the new status as incomplete), then
retry the exhausted job with `retry-failed-job --job-id
fb2c8adb-eb04-4136-a0b0-a61b5f06467a`. `diagnose_performance_specifications.sql`
reports the flag as `review_source_reviews`.

The supplied 15 emails cover eight blocked items. Final local validation of both
sets of captured Gemini parameter responses succeeds for `3312713363`, `3313065024`,
`3312835171`, `3317334071`, `3318408522`, `3312851487` and `3302170223`. Conflicting
roof/material/U-value and other alternatives remain reviewable, rather than being
silently selected. Captured-response checks do not guarantee future model output.
The original bytes of both PNGs for `3313351849` were verified as readable PNGs;
the captured provider blocks now reproduce the explicit failure diagnostics.
Replays did not update Monday, the database or published PDFs. Source email bodies
contained no NULs, so the origin of the legacy NUL payload is not proven by these
files. Private emails, attachments and replay outputs are excluded from Git.

Evidence failures now retain private replay data under
`design_processing_jobs.result_json.specificationEvidenceFailure`, including source
inventory, evidence, field/note diagnostics and excluded candidates. Schema failures
retain their response and schema diagnostics there too. Source-read failures remain
under `sourceExtractionFailure`. Worker exception summaries omit source excerpts;
these private payloads are not suitable for public logs or issue reports.

Duplicate notifications preserve unchanged extraction retry deadlines. Exhausted
executions are not recreated by reconciliation/webhooks for the same input, pipeline
and execution kind. Changed inputs or a new pipeline identity permit fresh work.
After addressing a failure, an operator can explicitly retry one item with:

```bash
python -m backend.app.services.design_processing_reconciliation --item-id 3312851487 --retry-failed
```

`--retry-failed` requires `--item-id`; `--dry-run` previews it. Normal reconciliation
after deployment is sufficient for old pipeline identities. Periodic specification
reconciliation leaves already-scheduled refreshes and retry counts alone. Other
notifications preserve failure counts; an explicit immediate request or completed
fresh extraction wakes publication promptly. Successful refreshes clear the count.

Deploy matching API, design, reconciliation and specification workers. No schema
migration is required. Keep the existing admission cutoff and allowlist: the five
previously unregistered items need an eligibility check, not automatic historical
backfill. Verified roof/value conflicts continue to publish review details, while
unverified evidence retains the last successful PDF.

Images now transcribe coherent visible text into bounded `[TEXT REGION n]` blocks,
with visual descriptions separate. Evidence and constraint excerpts use those literal
regions, not descriptive prose. A Company citation can be restored to one uniquely
matching region within the same image without changing the claimed name, scope,
issuer, role or date. Before/after evidence, region ID and source hash are audited;
invented legal suffixes, separate logos and ambiguous matches still block extraction.
The model remains responsible for reading the image accurately.
Company/Contact raw evidence retains visual line breaks. CAD export collapses only
their whitespace to single spaces, preserving words, punctuation, case and legal
suffixes; other text/identifier validation remains exact.

Decking means the material **described** for the applicable roof. Verified baseline
deck construction therefore remains applicable; recovery cannot clear it merely by
returning a null scalar. Achieved U-values, withdrawn facts and unselected options
remain excluded from requested fields. An ambiguous description such as `polyroof deck`
retains its raw wording and baseline provenance, with a null CAD value and a
**Review required** note when no allowed structural material can be established.

Deploy matching API, design/reconciliation and specification workers, stop replaced
workers, and run normal reconciliation for item `3310414364` to request fresh extraction:

```bash
python -m backend.app.services.design_processing_reconciliation --item-id 3310414364
```

No database migration is required. `DESIGN_PROCESSING_INTERNAL_EMAIL_DOMAINS` defaults
to `taperedplus.co.uk`; provide comma-separated additional internal domains only when
needed, consistently across the services. Its normalized value contributes to the
full extraction identity. The new pipeline revision forces fresh transcription;
reusing old descriptive image text cannot validate a previously unsupported logo claim.

The October 31 full live Gemini replay of the two supplied emails for item
`3310414364` completed on `output-v16` with no remaining evidence or request-note
errors after recovery. It selected the external client's 26 October 14:56 request,
retained the literal company branding and the described `polyroof deck`, and verified
the plan's 22 October 16:36 forwarded-message date through its Content-ID. The replay
saved diagnostics locally and did not publish PDFs or modify Monday/database records.
It validates those captured responses; subsequent model responses still require
the same evidence checks.

Extraction now checks evidence against the manifest before completing analysis and
makes one bounded recovery attempt. A unique verified passage can repair an incorrect
attachment ID within the same email. Formatting-only value repairs preserve words,
identifiers and numbers. Repairs retain before/after evidence and content hashes in
`specificationEvidenceRepairs` and the artifact source snapshot. Unresolved citations
fail extraction so its worker retries analysis, rather than leaving the publisher
to retry permanently unusable evidence. A populated scalar can become null only when
recovery verifies that exact fact as achieved, baseline, withdrawn or unselected.

Request-note validation participates in the same single recovery call, even when all
scalar fields have verified values. Diagnostics identify rejected notes by zero-based
index. A corrected note replaces an invalid version only when the corrected excerpt
verifies and preserves the words, numbers, signs, negations, category and scope.
Label-colon formatting may be corrected; URL punctuation is preserved. A wrong
attachment ID can be repaired only by a unique passage within the same email.
Unchanged valid notes are retained, omitted invalid notes still block, and repairs
are recorded with before/after notes and source hashes in `specificationEvidenceRepairs`.

Revision evidence can use a single drawing-number cell and a single labelled revision
cell in one verified contiguous title-block excerpt, including `reference_parts`.
Multiple drawing numbers or revision labels require review; recovery cannot splice
separate passages or change the suffix. Page Size and Scale in an applicable drawing
title block are requested specification facts even if the email does not repeat them.
An unsupported Page Size still blocks extraction: PDF dimensions alone cannot verify
it. Failed field recovery now logs enum-only `evidence_roles` counts to distinguish
missing evidence from candidates classified as `other`, `lookup` or another role,
without logging their raw values or excerpts. A null or missing-value marker can
clear a populated scalar only with the existing verified non-request evidence check.

For the Render failures on items `3320074395`, `3320649967` and `3319921927`, deploy
matching API, design/reconciliation and specification workers with `output-v15`, stop
the replaced workers, and keep the existing allowlist. No database migration or
environment-variable change is needed. Run normal reconciliation after deployment:

```bash
python -m backend.app.services.design_processing_reconciliation --item-id 3320074395
python -m backend.app.services.design_processing_reconciliation --item-id 3320649967
python -m backend.app.services.design_processing_reconciliation --item-id 3319921927
```

The new pipeline identity schedules fresh extraction; do not manually change job
statuses or retry an obsolete execution identity. Confirm `output-v15` in runtime
logs and the full desired/analyzed pipeline identities in the diagnostic SQL.
These fixes cover reproduced recovery defects, not every possible unverified fact
in those jobs. Continued Page Size failures require inspection of the actual
source and its evidence role. Existing PDFs remain until verified replacements
succeed. Openpyxl data-validation-extension warnings and PDF duplicate `/PageMode`
warnings in the supplied logs did not themselves report failed extraction jobs.

The October 31 source replay reproduced recovery merging a corrected literal
forwarded-message date with its invalid reformatted predecessor. Recovery can now
replace that predecessor only for the same fact, source, scope and request role,
with the same local calendar date/time and a unique containing message whose
Date/Sent header exactly supplies the correction. It cannot move a fact to another
message or change an already literal date. ISO year-month-day timestamps retain
their month/day order. All accepted repairs retain before/after evidence and hashes.

A flattened bullet note can be restored to a unique contiguous source passage,
allowing only whitespace, star/bullet prefixes and sentence-ending full stops to
differ. Every word, sign and numeric fact must remain; omitted intervening text,
ellipses, competing matches and URL rewrites cannot pass this repair. The full literal
passage and before/after audit are retained, rather than accepting a shortened note
that loses constraints. A note's unsupported optional scope can be removed only when its full excerpt is
verified in the same source and the old scope is absent there. Verified scopes and
all constraint wording survive. Self-identifying TP/AX references can discard an
unquoted issuer or use literal quoted branding; bare/D.S references still require
verified TP provenance. Redundant `reference_parts` also validate when they reproduce
one complete reference already present verbatim in the excerpt. They cannot change
the reference or combine separate passages. Company names remain literal; recovery
cannot invent legal-name suffixes or replace an unsupported claim with an alias.
Drawing-title recovery may restore a possessive apostrophe in an alphabetic name
when the corrected value is literally supported in the same source. It cannot
change other words, numeric identifiers or negations; verified spelling alternatives
from different sources still remain separate candidates for review.

Large PDF drawings now include four overlapping detail views per large page in the
same Gemini transcription request, capped at 16 detail pages and 20 MiB of derived
PDF bytes. The PDF for the processed page range accompanies the detail views.
Ordinary small pages have no detail views. Views stay in memory, retain the
original source identity, and never supply page-size evidence through their
dimensions. PDF requests use high media
resolution and literal transcription instructions, including no invented labels,
dates or requested/achieved annotations. Explicit ambiguous paper-size labels must
remain evidence for review. Source transcription is still model-based; these changes
improve legibility without guaranteeing that every glyph is correct. Existing source
size/context limits and encrypted-PDF skips still apply. No new dependency is required.

Rotated pages keep their `/Rotate` value in each view: quadrants are named as
displayed but cropped in the page's own coordinates, so the drawing content is never
parsed or rewritten. Item `3377374422` (job `d3e6a8a9`, 23 November) failed all three
attempts because two A0 drawings with `/Rotate 90` and 13-18 MB content streams
(`LON16-TSP-ZZ-01-DR-A-220107.pdf`/`220108.pdf`) exceeded pypdf's 2,000,000-token
per-stream limit when the rotation was moved into their content
(`failed:LimitReachedError`). Any other PDF parser error while building the optional
views now omits them with a `PDF detail views omitted` warning, and the full original
is still transcribed. A parser limit reached while reading the PDF itself fails the
source with the permanent `pdf_parser_limit` code instead of three identical attempts.

When a multi-page PDF transcription exceeds a deadline (provider HTTP 504
`DEADLINE_EXCEEDED`, or a client read timeout after any detail-view fallback), the
original pages are transcribed in contiguous ranges of at most 10 pages (at least
two ranges), without detail views. Each request states its original page numbers,
and the range texts are joined in page order. Only the complete joined text is cached, under its own
`pdf-page-ranges` kind; later reads of the same PDF reuse it before attempting the
whole-document request again. A failed range fails the source as before, and a
single-page PDF is not split. Item `3386619146` (job `67b6abf3`) failed all three
attempts because `House 1.pdf` (48 A4 pages of complex graphics, sent without
detail views) returned HTTP 504 on every whole-document request.

The supplied log's new `output-v14` Company failure, job
`3eee61a8-077c-4e5e-a8a1-ae52d5f1f72f`, belongs to item `3312713363`, not one of the
initial three supplied emails. The subsequently supplied `3312713363.eml` completed
a full live Gemini diagnostic replay on `output-v15`: Company is `WALKERS WATERPROOFING`,
supported by its embedded signature-logo transcription, and Contact is `Jack Walker`.
Both request-constraint excerpts were retained. The file contains one embedded PNG;
the historical drawing/PDF filenames quoted in the email body are not embedded files
and were not read as attachments. No further validator change was needed for this
replay. The failed `output-v14` response was not saved, so its exact earlier mismatched
value/excerpt remains unknown; the successful replay does not reconstruct it.

At the October 31 follow-up database check, that `output-v14` job was cancelled as
superseded and a fresh `output-v15` job (`6817335c-b572-4e4c-8017-84f543eac802`) was
scheduled with zero attempts and no error. Let the worker claim the current job;
do not retry the obsolete execution identity. This was a read-only status check,
not evidence that production publication had completed. Worker commit/pipeline fields
distinguish old in-flight errors from failures produced by the replacement worker.

With the supplied three emails, provider replays and subsequent local replays of
the captured responses verified the `output-v15` fixes. Final captured-response
validation completed for all three while retaining review issues: title/product/deck
alternatives for `3320074395`, ambiguous paper size for `3320649967`, and drawing/roof
U-value alternatives for `3319921927`. These checks did not publish PDFs or modify
Monday/database records. They validate these captured responses, not every future
model response. Private source files and diagnostics remain outside Git.

Accepted AX drawing numbers retain their prefix and actual issuer. Separately quoted
drawing-number/revision cells may form `AX 16670_26.12 - B`; the derived CAD revision
remains `26.12 - B`. Bare and D.S references still require CRM or verified TP provenance.
Colon spacing and escaped literal asterisks no longer produce false mismatches.
Repeated material descriptions are consolidated only when one literally contains
the other in the same source passage, scope and request. This introduces no product
alias translation or automatic selection between conflicting roof specifications.

Inline-image Content-IDs are retained with source IDs, and HTML image positions stay
beside their surrounding scope captions. PDF page dimensions are independently read
and can flag a title-block size for review; they never replace its stated paper size.
An ambiguous `ISO AB` is reviewable, not automatically converted to `ISO A3`.

Fully read CRM material multi-selections publish a null CAD value and the alternatives
as review details. Unreadable required mirrors, conflicting or unmatched specified
drawing identities, and unverified facts still prevent replacement. Requests without
a TP drawing identity can use the unassigned review path described above. Verified dimensional limits, exclusions, allocations,
options and source-link excerpts appear after the 18 CAD fields under **Request
constraints and context**. They remain review excerpts, including source/date context;
external linked files are not downloaded or claimed to have been inspected. Notes
are stored in `source_json.requestNotes` and `translation_json.requestNotes` and cause
`published_with_review`/`rendered_with_review` status even if all scalar fields resolve.

Request-note recovery can replace a spaced prose hyphen/en dash/em dash variation
with one uniquely matching literal passage in the same cited source. The exact
source wording is restored and the before/after quotation and source hash are
audited. Numeric signs/ranges, identifiers, links, words, scope and category cannot
change. Ambiguous passages remain unverified. A repaired note and an identical
correct quotation collapse to one note; unrelated notes are retained. This local
repair runs before model recovery and does not weaken the literal citation checks.

```powershell
venv/Scripts/python.exe -m pytest backend/tests/test_performance_specification.py backend/tests/test_specification_drawing_selection.py backend/tests/test_specification_evidence.py backend/tests/test_specification_sources.py backend/tests/test_specification_publication_hardening.py backend/tests/test_specification_recovery_regressions.py backend/tests/test_specification_semantic_context.py backend/tests/test_pdf_detail_views.py backend/tests/test_source_archives.py backend/tests/test_encrypted_pdf_sources.py -q
```

Coverage includes LLM schema/semantic validation, optional values, exact PDF text
ordering, active-only scope, CRM clears, typed mirrors, revision ambiguity, cached
translation, failed reads, stale generations, expired leases, source changes during
translation/upload, lost upload responses, replacement safety and shadow mode.
PDF text validation uses Poppler `pdftotext` or optional `pypdf`.
Regression coverage also includes published field review details, combined roof
conflicts and unresolved products, cached review notes, review resolution, recovery,
full TP revision suffixes, conflicting roof decks, candidate recovery from a missing
scalar, HTML-only mail, date ordering, XLSM/hidden catalogues, uncached formulas,
source failures, People identity reads and immutable artifact snapshots.
