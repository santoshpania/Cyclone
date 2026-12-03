"""Discovery runs: territory → H3 cells → IDs-only Text Search (cached, metered, saturation-split)
→ Place Details for new IDs only → resolve into accounts → score → coverage.

Cost guardrails (CLAUDE.md): cache lookup before every Text Search; field masks enforced in the
client; every paid call reserved through UsageMeter with a per-run budget; Places content other
than place_id is stored only with a ≤30-day expiry.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import h3
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.google_places import get_places_client
from app.adapters.google_places.client import PlacesClient, PlacesError
from app.adapters.google_places.field_masks import MASKS, SKU, Tier
from app.db.session import tenant_session
from app.domain import grid
from app.domain.normalize import normalize_domain, normalize_name, normalize_phone
from app.profile.spec import DiscoveryProfileSpec, PlacesQuery
from app.services.coverage import recompute_coverage
from app.services.resolution import AccountInput, resolve_and_write
from app.services.scoring import rescore_workspace
from app.services.usage_meter import BudgetExceeded, UsageMeter, unit_price
from app.settings import get_settings

EST_RESULTS_PER_SEARCH = 12  # planning assumption for the estimate; actuals are reported after the run
EST_NEW_SHARE = 0.6


def query_fingerprint(q: PlacesQuery, *, language: str, region: str) -> str:
    raw = "|".join(
        [q.text_query.strip().lower(), q.included_type or "", language, region, MASKS[Tier.DISCOVERY_IDS]]
    )
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass
class RunStats:
    cells: int = 0
    searches_planned: int = 0
    api_requests: int = 0
    cache_hits: int = 0
    saturated_splits: int = 0
    place_ids_found: int = 0
    details_fetched: int = 0
    reused_records: int = 0
    accounts_created: int = 0
    matched_existing: int = 0
    reviews_created: int = 0
    stopped_by_budget: bool = False
    dropped_types: int = 0
    errors: int = 0


# ── Territory & estimate ─────────────────────────────────────────────────────


async def create_run(
    session: AsyncSession,
    workspace_id: UUID,
    profile_id: UUID,
    spec: DiscoveryProfileSpec,
    *,
    label: str,
    lat: float,
    lng: float,
    radius_km: float,
    created_by: UUID,
) -> UUID:
    """Create the target zone + its H3 cells and a run awaiting confirmation, with an estimate."""
    cells = grid.cells_for_circle(lat, lng, radius_km)
    target_id = uuid4()
    poly = grid.circle_polygon(lat, lng, radius_km)
    wkt = "MULTIPOLYGON(((" + ",".join(f"{p[1]} {p[0]}" for p in [*poly, poly[0]]) + ")))"
    await session.execute(
        text("""
        INSERT INTO spatial_zones (id, workspace_id, kind, name, origin, geom, area_km2)
        VALUES (:id, :w, 'target_area', :name, 'generated', ST_GeomFromText(:wkt, 4326), :area)
    """),
        {
            "id": target_id,
            "w": workspace_id,
            "name": label,
            "wkt": wkt,
            "area": round(3.14159 * radius_km**2, 2),
        },
    )
    for c in cells:
        await session.execute(
            text("""
            INSERT INTO spatial_zones (workspace_id, kind, parent_id, origin, h3_index, h3_res, geom)
            VALUES (:w, 'grid_cell', :p, 'generated', :h, :r, ST_GeomFromText(:wkt, 4326))
            ON CONFLICT (workspace_id, h3_index) WHERE h3_index IS NOT NULL DO NOTHING
        """),
            {
                "w": workspace_id,
                "p": target_id,
                "h": grid.to_int(c),
                "r": grid.BASE_RES,
                "wkt": grid.cell_wkt(c),
            },
        )
    est = await estimate(session, spec, cells)
    budget = get_settings().discovery_run_budget_usd
    run_id = uuid4()
    await session.execute(
        text("""
        INSERT INTO discovery_runs (id, workspace_id, profile_id, zone_id, sources, status, budget_usd, est_cost_usd,
                                    stats, created_by)
        VALUES (:id, :w, :p, :z, '{google_places}', 'awaiting_confirmation', :b, :e, CAST(:st AS jsonb), :u)
    """),
        {
            "id": run_id,
            "w": workspace_id,
            "p": profile_id,
            "z": target_id,
            "b": budget,
            "e": min(Decimal(str(budget)), est["est_cost_usd"]),
            "st": json.dumps(
                {
                    "estimate": {
                        **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in est.items()},
                        "area": label,
                        "center": [lat, lng],
                        "radius_km": radius_km,
                        "cell_ids": cells,
                    }
                }
            ),
            "u": created_by,
        },
    )
    return run_id


async def estimate(session: AsyncSession, spec: DiscoveryProfileSpec, cells: list[str]) -> dict[str, Any]:
    queries = spec.all_queries()
    s = get_settings()
    fps = [query_fingerprint(q, language="en", region="AE") for q in queries]
    cached = (
        await session.execute(
            text("""
        SELECT count(*) FROM provider_query_cache
        WHERE provider = 'google_places_text' AND expires_at > now()
          AND query_fingerprint = ANY(CAST(:fps AS text[])) AND h3_index = ANY(CAST(:cells AS bigint[]))
    """),
            {"fps": fps, "cells": [grid.to_int(c) for c in cells]},
        )
    ).scalar_one()
    searches = len(cells) * len(queries)
    misses = max(0, searches - int(cached))
    details = round(misses * EST_RESULTS_PER_SEARCH * EST_NEW_SHARE)
    cost = (
        unit_price("google_places", SKU[Tier.DETAILS_CONTACT]) * details
        + unit_price("google_places", SKU[Tier.DISCOVERY_IDS]) * misses
    )
    return {
        "cells": len(cells),
        "queries": len(queries),
        "searches": searches,
        "cached_searches": int(cached),
        "est_details": details,
        "est_cost_usd": cost.quantize(Decimal("0.01")),
        "budget_usd": s.discovery_run_budget_usd,
    }


# ── Run ──────────────────────────────────────────────────────────────────────


async def _cached(session: AsyncSession, fp: str, cell: str) -> tuple[list[str], bool] | None:
    row = (
        await session.execute(
            text("""
        SELECT result_keys, saturated FROM provider_query_cache
        WHERE provider = 'google_places_text' AND query_fingerprint = :fp AND h3_index = :h AND expires_at > now()
    """),
            {"fp": fp, "h": grid.to_int(cell)},
        )
    ).one_or_none()
    return (list(row.result_keys), bool(row.saturated)) if row else None


async def _store_cache(
    session: AsyncSession, fp: str, cell: str, ids: list[str], saturated: bool, ttl_days: int
) -> None:
    await session.execute(
        text("""
        INSERT INTO provider_query_cache (provider, query_fingerprint, h3_index, h3_res, result_keys, result_count,
                                          saturated, fetched_at, expires_at)
        VALUES ('google_places_text', :fp, :h, :r, :ids, :n, :sat, now(), now() + make_interval(days => :ttl))
        ON CONFLICT (provider, query_fingerprint, h3_index) DO UPDATE SET
          result_keys = EXCLUDED.result_keys, result_count = EXCLUDED.result_count, saturated = EXCLUDED.saturated,
          fetched_at = EXCLUDED.fetched_at, expires_at = EXCLUDED.expires_at
    """),
        {
            "fp": fp,
            "h": grid.to_int(cell),
            "r": h3.get_resolution(cell),
            "ids": ids,
            "n": len(ids),
            "sat": saturated,
            "ttl": ttl_days,
        },
    )


async def search_cell(
    session: AsyncSession,
    client: PlacesClient,
    meter: UsageMeter,
    q: PlacesQuery,
    cell: str,
    stats: RunStats,
    *,
    ttl_days: int,
) -> set[str]:
    """IDs for one query in one cell. Cache first; a saturated cell is split into its children."""
    fp = query_fingerprint(q, language="en", region="AE")
    hit = await _cached(session, fp, cell)
    if hit is not None:
        stats.cache_hits += 1
        ids, saturated = hit
    else:
        await meter.reserve("google_places", SKU[Tier.DISCOVERY_IDS], 1)  # before any HTTP
        try:
            res = await client.text_search_ids(
                q.text_query, grid.cell_bbox(cell), included_type=q.included_type
            )
        except PlacesError as exc:
            if exc.status == 400 and q.included_type:  # unknown type: retry without it (spec keeps a warning)
                stats.dropped_types += 1
                q = PlacesQuery(text_query=q.text_query, included_type=None)
                res = await client.text_search_ids(q.text_query, grid.cell_bbox(cell), included_type=None)
            else:
                raise
        stats.api_requests += res.requests
        ids, saturated = res.place_ids, res.saturated
        await _store_cache(session, fp, cell, ids, saturated, ttl_days)
    found = set(ids)
    if saturated and h3.get_resolution(cell) < grid.MAX_RES:
        stats.saturated_splits += 1
        for child in grid.children(cell):
            found |= await search_cell(session, client, meter, q, child, stats, ttl_days=ttl_days)
    return found


def account_from_place(p: dict[str, Any], *, region: str, expires_at: datetime) -> AccountInput:
    name = (p.get("displayName") or {}).get("text") or "(unnamed)"
    loc = p.get("location") or {}
    phone = normalize_phone(p.get("internationalPhoneNumber") or p.get("nationalPhoneNumber"), region)
    return AccountInput(
        display_name=name,
        name_norm=normalize_name(name) or name.lower(),
        status="prospect",
        address=p.get("formattedAddress"),
        lat=loc.get("latitude"),
        lng=loc.get("longitude"),
        geocode={
            "provider": "google_places",
            "precision": "rooftop",
            "confidence": 1.0,
            "storable_until": expires_at.isoformat(),
        },
        phone_e164=phone,
        website_domain=normalize_domain(p.get("websiteUri")),
        google_place_id=p["id"],
        attributes={},
        provenance_source="google_places",
        provenance_expires_at=expires_at.isoformat(),
    )


async def run_discovery(workspace_id: UUID, run_id: UUID) -> RunStats:
    s = get_settings()
    stats = RunStats()
    async with tenant_session(workspace_id) as session:
        run = (
            await session.execute(
                text("""
            SELECT r.status, r.budget_usd, r.zone_id, r.profile_id, p.compiled, w.default_phone_region
            FROM discovery_runs r JOIN discovery_profiles p ON p.id = r.profile_id
            JOIN workspaces w ON w.id = r.workspace_id WHERE r.id = :id FOR UPDATE OF r
        """),
                {"id": run_id},
            )
        ).one()
        if run.status not in ("awaiting_confirmation", "failed"):
            raise ValueError(f"run is {run.status}")
        run_stats = (
            await session.execute(text("SELECT stats FROM discovery_runs WHERE id = :id"), {"id": run_id})
        ).scalar_one() or {}
        # The run's own cell list: grid cells are shared per workspace, so a repeat run over the
        # same area must not depend on which zone first created them.
        cells = sorted(run_stats.get("estimate", {}).get("cell_ids", []))
        await session.execute(
            text("UPDATE discovery_runs SET status = 'running', started_at = now() WHERE id = :id"),
            {"id": run_id},
        )
    spec = DiscoveryProfileSpec.model_validate(run.compiled)
    region = str(run.default_phone_region).strip()
    budget = Decimal(str(run.budget_usd))
    client = get_places_client()
    stats.cells = len(cells)
    queries = spec.all_queries()
    stats.searches_planned = len(cells) * len(queries)
    try:
        all_ids: set[str] = set()
        for cell in cells:  # one transaction per cell: progress survives a crash, cache rows persist
            async with tenant_session(workspace_id) as session:
                meter = UsageMeter(session, workspace_id, discovery_run_id=run_id, run_budget_usd=budget)
                for q in queries:
                    all_ids |= await search_cell(
                        session, client, meter, q, cell, stats, ttl_days=s.places_cache_ttl_days
                    )
        stats.place_ids_found = len(all_ids)
        await _hydrate(workspace_id, run_id, sorted(all_ids), client, budget, region, stats)
    except BudgetExceeded:
        stats.stopped_by_budget = True
    except Exception as exc:
        stats.errors += 1
        await _finish(workspace_id, run_id, "failed", stats, error=str(exc)[:400])
        raise
    async with tenant_session(workspace_id) as session:
        await rescore_workspace(session, workspace_id, run.profile_id)
        await recompute_coverage(session, workspace_id, run.profile_id)
    await _finish(workspace_id, run_id, "succeeded", stats)
    return stats


async def _hydrate(
    workspace_id: UUID,
    run_id: UUID,
    ids: list[str],
    client: PlacesClient,
    budget: Decimal,
    region: str,
    stats: RunStats,
) -> None:
    """Place Details only for IDs without a fresh source record (dedup before paying)."""
    async with tenant_session(workspace_id) as session:
        fresh = {
            r
            for (r,) in (
                await session.execute(
                    text("""
            SELECT source_key FROM source_records WHERE source = 'google_places' AND expires_at > now()
              AND source_key = ANY(CAST(:ids AS text[]))
        """),
                    {"ids": ids},
                )
            ).all()
        }
    stats.reused_records = len(fresh)
    todo = [i for i in ids if i not in fresh]
    for start in range(0, len(todo), 25):
        async with tenant_session(workspace_id) as session:
            meter = UsageMeter(session, workspace_id, discovery_run_id=run_id, run_budget_usd=budget)
            for pid in todo[start : start + 25]:
                await meter.reserve("google_places", SKU[Tier.DETAILS_CONTACT], 1)  # raises before HTTP
                try:
                    payload = await client.details(pid, Tier.DETAILS_CONTACT)
                except PlacesError as exc:
                    if exc.status == 404:
                        continue
                    raise
                stats.details_fetched += 1
                now = datetime.now(UTC)
                expires = now + timedelta(days=30)
                loc = payload.get("location") or {}
                sid = (
                    await session.execute(
                        text("""
                    INSERT INTO source_records (workspace_id, source, source_key, discovery_run_id, payload, geom,
                                                fetched_at, expires_at)
                    VALUES (:w, 'google_places', :k, :r, CAST(:p AS jsonb),
                            CASE WHEN CAST(:lat AS float8) IS NULL THEN NULL
                                 ELSE ST_SetSRID(ST_MakePoint(CAST(:lng AS float8), CAST(:lat AS float8)), 4326) END,
                            :now, :exp)
                    ON CONFLICT (workspace_id, source, source_key) DO UPDATE SET payload = EXCLUDED.payload,
                      geom = EXCLUDED.geom, fetched_at = EXCLUDED.fetched_at, expires_at = EXCLUDED.expires_at,
                      discovery_run_id = EXCLUDED.discovery_run_id
                    RETURNING id
                """),
                        {
                            "w": workspace_id,
                            "k": pid,
                            "r": run_id,
                            "p": json.dumps(payload, ensure_ascii=False),
                            "lat": loc.get("latitude"),
                            "lng": loc.get("longitude"),
                            "now": now,
                            "exp": expires,
                        },
                    )
                ).scalar_one()
                outcome = await resolve_and_write(
                    session,
                    workspace_id,
                    UUID(str(sid)),
                    account_from_place(payload, region=region, expires_at=expires),
                )
                stats.accounts_created += outcome.created
                stats.matched_existing += not outcome.created
                stats.reviews_created += len(outcome.decision.reviews)


async def _finish(
    workspace_id: UUID, run_id: UUID, status: str, stats: RunStats, error: str | None = None
) -> None:
    async with tenant_session(workspace_id) as session:
        spent = (
            await session.execute(
                text(
                    "SELECT coalesce(sum(est_cost_usd), 0) FROM api_usage_ledger WHERE discovery_run_id = :r"
                ),
                {"r": run_id},
            )
        ).scalar_one()
        await session.execute(
            text("""
            UPDATE discovery_runs SET status = :st, finished_at = now(), actual_cost_usd = :c,
              stats = coalesce(stats, '{}'::jsonb) || CAST(:s AS jsonb)
            WHERE id = :id
        """),
            {
                "st": status,
                "c": spent,
                "id": run_id,
                "s": json.dumps({"result": asdict(stats), **({"error": error} if error else {})}),
            },
        )
