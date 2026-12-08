"""Republish current specification PDFs in the current PDF layout, once per layout change.

Active groups publish only explicitly requested revisions. After a ``LAYOUT_VERSION``
change, this operator command works toward, for each item, the one revision that
re-renders its published PDF's exact content in the new layout. The first run queues
that render; once the worker has prepared the draft (usually within a minute), the
next run requests its publication, as a reviewer's Update Published PDF would. The
worker then uploads it and carries any completion approval forward. Items whose
content has changed since publication are left for reviewers. Repeat until every
item reports "current" or a reviewer-owned outcome.

Run from the repository root in the deployment environment:

    python -m backend.app.services.specification_layout_refresh --dry-run
    python -m backend.app.services.specification_layout_refresh [--item-id ID ...]
"""

import argparse
from collections import Counter
import json
import os

from ..config import settings
from ..db import SessionLocal
from ..models import PerformanceSpecification, PerformanceSpecificationArtifact
from .performance_specification import publication_revision
from .specification_policy import specification_processing_enabled, specification_publication_allowed
from .specification_review import request_layout_republication

# The worker cannot publish for these until their own workflow resolves.
SKIPPED_STATUSES = frozenset({"read_only", "needs_review", "source_waiting"})


def refresh_published_layouts(db, *, operator_id, item_ids=None, dry_run=False):
    board_id = str(settings.design_processing_board_id)
    query = db.query(
        PerformanceSpecification.item_id, PerformanceSpecification.current_revision,
        PerformanceSpecification.review_json,
    ).filter(PerformanceSpecification.board_id == board_id, PerformanceSpecification.current_revision.isnot(None))
    if item_ids:
        query = query.filter(PerformanceSpecification.item_id.in_([str(item_id) for item_id in item_ids]))
    rows = query.order_by(PerformanceSpecification.item_id).all()
    db.commit()
    results = []
    for item_id, published_revision, review_json in rows:
        outcome, layout_revision = _refresh(db, board_id, item_id, published_revision,
                                            (review_json or {}).get("status"), operator_id, dry_run)
        results.append({"itemId": item_id, "outcome": outcome, "publishedRevision": published_revision,
                        "layoutRevision": layout_revision})
    return results


def _refresh(db, board_id, item_id, published_revision, status, operator_id, dry_run):
    if status in SKIPPED_STATUSES:
        return status, None
    if not specification_publication_allowed(item_id):
        return "publication_disabled", None
    published = db.get(PerformanceSpecificationArtifact, (board_id, item_id, published_revision))
    review_metadata = (published.source_json or {}).get("review") if published is not None else None
    layout_revision = publication_revision(review_metadata, published.model_version) if review_metadata else None
    db.commit()
    if layout_revision is None:
        return "needs_reviewer", None
    if layout_revision == published_revision:
        return "current", layout_revision
    return request_layout_republication(
        db, board_id=board_id, item_id=item_id, published_revision=published_revision,
        layout_revision=layout_revision, operator_id=operator_id, dry_run=dry_run,
    ), layout_revision


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="Report outcomes without requesting publication")
    parser.add_argument("--item-id", action="append", dest="item_ids", help="Limit to an item; repeatable")
    parser.add_argument("--operator-id", default=os.environ.get("USERNAME") or os.environ.get("USER") or "unknown")
    args = parser.parse_args()
    if not specification_processing_enabled():
        print(json.dumps({"status": "disabled", "results": []}))
        return 1
    with SessionLocal() as db:
        results = refresh_published_layouts(db, operator_id=args.operator_id, item_ids=args.item_ids,
                                            dry_run=args.dry_run)
    print(json.dumps({"operatorId": args.operator_id, "dryRun": args.dry_run,
                      "outcomes": dict(Counter(result["outcome"] for result in results)),
                      "results": results}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
