"""Apply the pure scorer to every account that has fresh Google evidence."""

from __future__ import annotations

import json
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.scoring import features_from_places, score
from app.profile.spec import DiscoveryProfileSpec


async def load_spec(session: AsyncSession, profile_id: UUID) -> DiscoveryProfileSpec:
    raw = (
        await session.execute(
            text("SELECT compiled FROM discovery_profiles WHERE id = :id"), {"id": profile_id}
        )
    ).scalar_one()
    return DiscoveryProfileSpec.model_validate(raw)


async def rescore_workspace(session: AsyncSession, workspace_id: UUID, profile_id: UUID) -> int:
    """Re-score from stored evidence (no API calls). Disqualified prospects get status 'disqualified'."""
    spec = await load_spec(session, profile_id)
    rows = (
        await session.execute(
            text("""
        SELECT DISTINCT ON (s.account_id) s.account_id, s.payload, a.status
        FROM source_records s JOIN accounts a ON a.id = s.account_id
        WHERE s.source = 'google_places' AND s.expires_at > now() AND a.status <> 'merged'
        ORDER BY s.account_id, s.fetched_at DESC
    """)
        )
    ).all()
    for r in rows:
        res = score(spec, features_from_places(r.payload))
        new_status = r.status
        if res.disqualified and r.status == "prospect":
            new_status = "disqualified"
        elif not res.disqualified and r.status == "disqualified":
            new_status = "prospect"
        await session.execute(
            text("""
            UPDATE accounts SET icp_score = :s, icp_confidence = :c, score_breakdown = CAST(:b AS jsonb),
              scored_profile_id = :p, scored_at = now(), status = :st, updated_at = now()
            WHERE id = :id
        """),
            {
                "s": res.score,
                "c": res.confidence,
                "b": json.dumps(res.breakdown),
                "p": profile_id,
                "st": new_status,
                "id": r.account_id,
            },
        )
    return len(rows)
