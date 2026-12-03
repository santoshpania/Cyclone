"""Write zone_coverage snapshots for every grid cell in the workspace (per profile)."""

from __future__ import annotations

from collections import defaultdict
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import grid
from app.domain.coverage import CellCounts, CoverageSettings, classify


async def recompute_coverage(session: AsyncSession, workspace_id: UUID, profile_id: UUID) -> int:
    settings = (
        await session.execute(text("SELECT settings FROM workspaces WHERE id = :w"), {"w": workspace_id})
    ).scalar_one()
    cfg = CoverageSettings.from_workspace(settings or {})
    cells = {
        int(r.h3_index): r.id
        for r in (
            await session.execute(
                text("SELECT id, h3_index FROM spatial_zones WHERE kind = 'grid_cell' AND h3_res = :r"),
                {"r": grid.BASE_RES},
            )
        ).all()
    }
    if not cells:
        return 0
    searched = {
        grid.to_int(c)
        for (c,) in (
            await session.execute(
                text("""
        SELECT DISTINCT jsonb_array_elements_text(stats->'estimate'->'cell_ids') FROM discovery_runs
        WHERE status IN ('succeeded', 'running')
    """)
            )
        ).all()
    }
    counts: dict[int, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    sources: dict[int, set[str]] = defaultdict(set)
    rows = (
        await session.execute(
            text("""
        SELECT a.status, a.icp_score, ST_Y(a.geom) AS lat, ST_X(a.geom) AS lng,
               (SELECT array_agg(DISTINCT s.source) FROM source_records s WHERE s.account_id = a.id) AS srcs
        FROM accounts a WHERE a.geom IS NOT NULL AND a.status IN ('customer', 'lapsed_customer', 'prospect')
    """)
        )
    ).all()
    for r in rows:
        h = grid.to_int(grid.cell_of(r.lat, r.lng))
        if h not in cells:
            continue
        sources[h].update(r.srcs or [])
        c = counts[h]
        if r.status == "customer":
            c["active"] += 1
        elif r.status == "lapsed_customer":
            c["lapsed"] += 1
        elif (r.icp_score or 0) >= cfg.min_score:
            c["prospects"] += 1
            c["weighted"] += float(r.icp_score or 0)
    await session.execute(text("DELETE FROM zone_coverage WHERE profile_id = :p"), {"p": profile_id})
    for h, zone_id in cells.items():
        c = counts.get(h, {})
        cc = CellCounts(
            int(c.get("active", 0)),
            int(c.get("lapsed", 0)),
            int(c.get("prospects", 0)),
            float(c.get("weighted", 0.0)),
            h in searched,
            tuple(sorted(sources.get(h, set()))),
        )
        res = classify(cc, cfg)
        await session.execute(
            text("""
            INSERT INTO zone_coverage (zone_id, profile_id, workspace_id, active_customers, lapsed_customers,
              icp_prospects, weighted_prospect_score, penetration, coverage_class, data_confidence, sources_present)
            VALUES (:z, :p, :w, :a, :l, :q, :ws, :pen, :cls, :conf, :src)
        """),
            {
                "z": zone_id,
                "p": profile_id,
                "w": workspace_id,
                "a": cc.active,
                "l": cc.lapsed,
                "q": cc.qualified_prospects,
                "ws": cc.weighted_prospect_score,
                "pen": res.penetration,
                "cls": res.coverage_class,
                "conf": res.data_confidence,
                "src": list(cc.sources),
            },
        )
    return len(cells)
