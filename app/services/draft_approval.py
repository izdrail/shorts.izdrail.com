"""Durable, private approval evidence for an exact managed news draft."""
from __future__ import annotations

import json
from typing import Any

from app.services.media.editorial import needs_image


def review_snapshot(plan) -> str:
    return json.dumps({scene.id: {
        'asset_sha256': scene.reviewed_asset_sha256,
        'review_context': scene.reviewed_visual_context,
        'decision': scene.visual_review,
    } for scene in plan.scenes if needs_image(scene.layout)}, sort_keys=True, separators=(',', ':'))


def matches(db, pid: str, revision: str, plan) -> bool:
    evidence = db.integration_draft_approval(pid)
    return bool(evidence and plan and evidence['draft_revision'] == revision and evidence['approved_by']
                and evidence['invalidated_at'] is None and evidence['approved_at'] > 0 and evidence['review_snapshot'] == review_snapshot(plan))


def approve(db, pid: str, revision: str, administrator: str, plan: Any) -> None:
    db.approve_integration_draft(pid, revision, administrator, review_snapshot(plan))
