"""Profiles (ICP → rules), discovery runs, coverage map data and coverage plans."""

from __future__ import annotations

import json
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.adapters.llm import get_llm_client
from app.api.deps import Ws
from app.db.session import tenant_session
from app.domain import grid
from app.profile.planner import PlannerError, compile_icp
from app.profile.spec import SPEC_SCHEMA_VERSION, DiscoveryProfileSpec
from app.services import discovery as disc
from app.services.coverage import recompute_coverage
from app.services.export import plan_rows, to_csv, to_xlsx
from app.services.plans import PlanParams, create_plan
from app.services.scoring import rescore_workspace
from app.services.usage_meter import BudgetExceeded, UsageMeter
from app.workers.dispatch import dispatch_discovery, dispatch_plan

router = APIRouter(prefix="/workspaces/{workspace_id}", tags=["discovery"])
meta_router = APIRouter(prefix="/meta", tags=["meta"])
_AREAS = Path(__file__).resolve().parent.parent / "catalogs" / "areas_ae.json"


# ── Areas ────────────────────────────────────────────────────────────────────


class AreaOut(BaseModel):
    key: str
    label: str
    lat: float
    lng: float
    radius_km: float


@lru_cache
def _areas() -> dict[str, AreaOut]:
    return {a["key"]: AreaOut(**a) for a in json.loads(_AREAS.read_text())["areas"]}


@meta_router.get("/areas")
async def list_areas() -> list[AreaOut]:
    return list(_areas().values())


# ── Profiles ─────────────────────────────────────────────────────────────────


class ProfileCreate(BaseModel):
    icp_text: str = Field(min_length=10, max_length=3000)
    signals_text: str = Field(default="", max_length=2000)


class ProfileOut(BaseModel):
    id: UUID
    version: int
    status: str
    input: dict[str, Any]
    compiled: DiscoveryProfileSpec | None
    compiler: dict[str, Any] | None
    created_at: datetime


def _profile(r: Any) -> ProfileOut:
    return ProfileOut(
        id=r.id,
        version=r.version,
        status=r.status,
        input=r.input,
        compiler=r.compiler,
        compiled=DiscoveryProfileSpec.model_validate(r.compiled) if r.compiled else None,
        created_at=r.created_at,
    )


async def _get_profile(ws: Ws, pid: UUID) -> Any:
    r = (
        await ws.session.execute(text("SELECT * FROM discovery_profiles WHERE id = :id"), {"id": pid})
    ).one_or_none()
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "profile not found")
    return r


@router.get("/profiles")
async def list_profiles(ws: Ws) -> list[ProfileOut]:
    rows = await ws.session.execute(text("SELECT * FROM discovery_profiles ORDER BY version DESC"))
    return [_profile(r) for r in rows]


@router.post("/profiles", status_code=status.HTTP_201_CREATED)
async def create_profile(ws: Ws, body: ProfileCreate) -> ProfileOut:
    """Compile plain-language ICP into a draft spec with Gemini. The user reviews before activating."""
    ws.require("manager")
    client = get_llm_client()
    if client is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "AI planner is not configured (GEMINI_API_KEY)"
        )
    w = (
        await ws.session.execute(
            text("SELECT company_profile, languages, default_phone_region FROM workspaces WHERE id = :w"),
            {"w": ws.workspace_id},
        )
    ).one()
    try:
        spec, meta = await compile_icp(
            client,
            UsageMeter(ws.session, ws.workspace_id),
            company_profile=w.company_profile,
            icp_text=body.icp_text,
            signals_text=body.signals_text,
            languages=list(w.languages),
            region=w.default_phone_region.strip(),
        )
    except BudgetExceeded as exc:
        raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, str(exc)) from exc
    except PlannerError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"AI planner failed: {exc}") from exc
    version = (
        await ws.session.execute(text("SELECT coalesce(max(version), 0) + 1 FROM discovery_profiles"))
    ).scalar_one()
    pid = uuid4()
    await ws.session.execute(
        text("""
        INSERT INTO discovery_profiles (id, workspace_id, version, status, input, compiled, spec_schema_version,
                                        compiler, created_by)
        VALUES (:id, :w, :v, 'draft', CAST(:i AS jsonb), CAST(:c AS jsonb), :sv, CAST(:m AS jsonb), :u)
    """),
        {
            "id": pid,
            "w": ws.workspace_id,
            "v": version,
            "i": body.model_dump_json(),
            "c": spec.model_dump_json(),
            "sv": SPEC_SCHEMA_VERSION,
            "m": json.dumps(meta),
            "u": ws.user.id,
        },
    )
    return _profile(await _get_profile(ws, pid))


@router.put("/profiles/{profile_id}")
async def update_profile(ws: Ws, profile_id: UUID, body: DiscoveryProfileSpec) -> ProfileOut:
    """Edit a draft. Active profiles are immutable (DB trigger); create a new version instead."""
    ws.require("manager")
    p = await _get_profile(ws, profile_id)
    if p.status != "draft":
        raise HTTPException(status.HTTP_409_CONFLICT, "only drafts can be edited; create a new version")
    await ws.session.execute(
        text("UPDATE discovery_profiles SET compiled = CAST(:c AS jsonb) WHERE id = :id"),
        {"c": body.model_dump_json(), "id": profile_id},
    )
    return _profile(await _get_profile(ws, profile_id))


@router.post("/profiles/{profile_id}/activate")
async def activate_profile(ws: Ws, profile_id: UUID) -> ProfileOut:
    ws.require("manager")
    p = await _get_profile(ws, profile_id)
    if p.status == "active":
        return _profile(p)
    if p.status != "draft" or p.compiled is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "only a compiled draft can be activated")
    await ws.session.execute(
        text("UPDATE discovery_profiles SET status = 'archived' WHERE status = 'active'")
    )
    await ws.session.execute(
        text("UPDATE discovery_profiles SET status = 'active', activated_at = now() WHERE id = :id"),
        {"id": profile_id},
    )
    # Re-score existing evidence under the new rules (no API calls).
    await rescore_workspace(ws.session, ws.workspace_id, profile_id)
    await recompute_coverage(ws.session, ws.workspace_id, profile_id)
    return _profile(await _get_profile(ws, profile_id))


async def _active_profile(ws: Ws) -> Any:
    r = (
        await ws.session.execute(text("SELECT id, compiled FROM discovery_profiles WHERE status = 'active'"))
    ).one_or_none()
    if r is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "activate an ICP profile first")
    return r


# ── Discovery runs ───────────────────────────────────────────────────────────


class RunCreate(BaseModel):
    area_key: str | None = None
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    radius_km: float | None = Field(default=None, gt=0.2, le=15)
    label: str | None = Field(default=None, max_length=80)


class RunOut(BaseModel):
    id: UUID
    status: str
    budget_usd: float
    est_cost_usd: float | None
    actual_cost_usd: float | None
    stats: dict[str, Any] | None
    created_at: datetime
    finished_at: datetime | None


def _run(r: Any) -> RunOut:
    return RunOut(
        id=r.id,
        status=r.status,
        budget_usd=float(r.budget_usd),
        est_cost_usd=float(r.est_cost_usd) if r.est_cost_usd is not None else None,
        actual_cost_usd=float(r.actual_cost_usd) if r.actual_cost_usd is not None else None,
        stats=r.stats,
        created_at=r.created_at,
        finished_at=r.finished_at,
    )


@router.post("/discovery-runs", status_code=status.HTTP_201_CREATED)
async def create_discovery_run(ws: Ws, body: RunCreate) -> RunOut:
    """Plan a run and price it. Nothing is spent until the run is confirmed."""
    ws.require("manager")
    prof = await _active_profile(ws)
    if body.area_key:
        area = _areas().get(body.area_key)
        if area is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "unknown area")
        lat, lng, radius, label = area.lat, area.lng, area.radius_km, area.label
    elif body.lat is not None and body.lng is not None and body.radius_km:
        lat, lng, radius, label = body.lat, body.lng, body.radius_km, body.label or "Custom area"
    else:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "give area_key, or lat + lng + radius_km")
    run_id = await disc.create_run(
        ws.session,
        ws.workspace_id,
        prof.id,
        DiscoveryProfileSpec.model_validate(prof.compiled),
        label=label,
        lat=lat,
        lng=lng,
        radius_km=radius,
        created_by=ws.user.id,
    )
    return await get_discovery_run(ws, run_id)


@router.get("/discovery-runs")
async def list_discovery_runs(ws: Ws) -> list[RunOut]:
    return [
        _run(r)
        for r in await ws.session.execute(
            text("SELECT * FROM discovery_runs ORDER BY created_at DESC LIMIT 50")
        )
    ]


@router.get("/discovery-runs/{run_id}")
async def get_discovery_run(ws: Ws, run_id: UUID) -> RunOut:
    r = (
        await ws.session.execute(text("SELECT * FROM discovery_runs WHERE id = :id"), {"id": run_id})
    ).one_or_none()
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")
    return _run(r)


@router.post("/discovery-runs/{run_id}/confirm", status_code=status.HTTP_202_ACCEPTED)
async def confirm_discovery_run(ws: Ws, run_id: UUID, background: BackgroundTasks) -> RunOut:
    ws.require("manager")
    r = await get_discovery_run(ws, run_id)
    if r.status not in ("awaiting_confirmation", "failed"):
        raise HTTPException(status.HTTP_409_CONFLICT, f"run is {r.status}")
    background.add_task(dispatch_discovery, ws.workspace_id, run_id)
    return r


# ── Map ──────────────────────────────────────────────────────────────────────


class MapPoint(BaseModel):
    id: UUID
    name: str
    status: str
    lat: float
    lng: float
    score: int | None
    why: list[str]


class MapCell(BaseModel):
    h3: str
    coverage_class: str
    penetration: float | None
    active_customers: int
    lapsed_customers: int
    icp_prospects: int
    data_confidence: float


class MapOut(BaseModel):
    points: list[MapPoint]
    cells: list[MapCell]
    profile_id: UUID | None


@router.get("/map")
async def map_data(ws: Ws, limit: Annotated[int, Query(le=5000)] = 5000) -> MapOut:
    rows = await ws.session.execute(
        text("""
        SELECT id, display_name, status, ST_Y(geom) AS lat, ST_X(geom) AS lng, icp_score, score_breakdown
        FROM accounts WHERE geom IS NOT NULL AND status IN ('customer', 'lapsed_customer', 'prospect')
        ORDER BY icp_score DESC NULLS LAST LIMIT :l
    """),
        {"l": limit},
    )
    points = []
    for r in rows:
        sig = (r.score_breakdown or {}).get("signals", {})
        points.append(
            MapPoint(
                id=r.id,
                name=r.display_name,
                status=r.status,
                lat=r.lat,
                lng=r.lng,
                score=r.icp_score,
                why=[v["label"] for v in sig.values() if v.get("result") is True],
            )
        )
    prof = (
        await ws.session.execute(text("SELECT id FROM discovery_profiles WHERE status = 'active'"))
    ).scalar_one_or_none()
    cells: list[MapCell] = []
    if prof:
        for c in await ws.session.execute(
            text("""
            SELECT z.h3_index, c.* FROM zone_coverage c JOIN spatial_zones z ON z.id = c.zone_id WHERE c.profile_id = :p
        """),
            {"p": prof},
        ):
            cells.append(
                MapCell(
                    h3=grid.from_int(int(c.h3_index)),
                    coverage_class=c.coverage_class,
                    penetration=float(c.penetration) if c.penetration is not None else None,
                    active_customers=c.active_customers,
                    lapsed_customers=c.lapsed_customers,
                    icp_prospects=c.icp_prospects,
                    data_confidence=float(c.data_confidence),
                )
            )
    return MapOut(points=points, cells=cells, profile_id=prof)


# ── Plans ────────────────────────────────────────────────────────────────────


class PlanCreate(BaseModel):
    name: str = Field(default="Coverage plan", max_length=120)
    params: PlanParams


class PlanStop(BaseModel):
    order: int
    eta: str | None
    account_id: UUID
    name: str
    status: str
    score: int | None
    lat: float
    lng: float
    phone: str | None
    pitch_en: str | None
    pitch_ar: str | None


class PlanDay(BaseModel):
    day_index: int
    date: str | None
    nav_links: list[str]
    distance_km: float
    work_minutes: int
    stops: list[PlanStop]


class PlanTerritory(BaseModel):
    rep: str
    stop_count: int
    days: list[PlanDay]


class PlanOut(BaseModel):
    id: UUID
    name: str
    status: str
    params: dict[str, Any]
    summary: dict[str, Any] | None
    territories: list[PlanTerritory]
    created_at: datetime


@router.post("/plans", status_code=status.HTTP_201_CREATED)
async def create_coverage_plan(ws: Ws, body: PlanCreate, background: BackgroundTasks) -> PlanOut:
    ws.require("manager")
    prof = await _active_profile(ws)
    # Committed in its own transaction: the background job must see the row, and it can start
    # before this request's transaction ends.
    async with tenant_session(ws.workspace_id, ws.user.id) as s:
        plan_id = await create_plan(s, ws.workspace_id, prof.id, body.name, body.params, ws.user.id)
    background.add_task(dispatch_plan, ws.workspace_id, plan_id)
    return await get_plan(ws, plan_id)


@router.get("/plans")
async def list_plans(ws: Ws) -> list[PlanOut]:
    rows = (
        await ws.session.execute(text("SELECT id FROM coverage_plans ORDER BY created_at DESC LIMIT 20"))
    ).all()
    return [await get_plan(ws, r.id, include_routes=False) for r in rows]


@router.get("/plans/{plan_id}")
async def get_plan(ws: Ws, plan_id: UUID, include_routes: bool = True) -> PlanOut:
    p = (
        await ws.session.execute(text("SELECT * FROM coverage_plans WHERE id = :id"), {"id": plan_id})
    ).one_or_none()
    if p is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "plan not found")
    territories: list[PlanTerritory] = []
    if include_routes:
        stops = (
            await ws.session.execute(
                text("""
            SELECT t.id AS tid, t.label, t.stop_count, d.id AS did, d.day_index, d.planned_date, d.nav_links,
                   d.distance_m, d.duration_s, rs.stop_order, rs.eta, a.id AS aid, a.display_name, a.status,
                   a.icp_score, ST_Y(a.geom) AS lat, ST_X(a.geom) AS lng, a.phone_e164,
                   (SELECT body FROM account_pitches x WHERE x.account_id = a.id AND x.language = 'en' LIMIT 1) AS pen,
                   (SELECT body FROM account_pitches x WHERE x.account_id = a.id AND x.language = 'ar' LIMIT 1) AS par
            FROM plan_territories t JOIN route_days d ON d.territory_id = t.id
            LEFT JOIN route_stops rs ON rs.route_day_id = d.id LEFT JOIN accounts a ON a.id = rs.account_id
            WHERE t.plan_id = :p ORDER BY t.label, d.day_index, rs.stop_order
        """),
                {"p": plan_id},
            )
        ).all()
        by_t: dict[UUID, PlanTerritory] = {}
        by_d: dict[UUID, PlanDay] = {}
        for r in stops:
            t = by_t.setdefault(r.tid, PlanTerritory(rep=r.label, stop_count=r.stop_count, days=[]))
            if r.did not in by_d:
                by_d[r.did] = PlanDay(
                    day_index=r.day_index,
                    date=r.planned_date.isoformat() if r.planned_date else None,
                    nav_links=list(r.nav_links or []),
                    distance_km=round((r.distance_m or 0) / 1000, 1),
                    work_minutes=round((r.duration_s or 0) / 60),
                    stops=[],
                )
                t.days.append(by_d[r.did])
            if r.aid:
                by_d[r.did].stops.append(
                    PlanStop(
                        order=r.stop_order,
                        eta=r.eta.strftime("%H:%M") if r.eta else None,
                        account_id=r.aid,
                        name=r.display_name,
                        status=r.status,
                        score=r.icp_score,
                        lat=r.lat,
                        lng=r.lng,
                        phone=r.phone_e164,
                        pitch_en=r.pen,
                        pitch_ar=r.par,
                    )
                )
        territories = list(by_t.values())
    return PlanOut(
        id=p.id,
        name=p.name,
        status=p.status,
        params=p.params,
        summary=p.summary,
        territories=territories,
        created_at=p.created_at,
    )


@router.get("/plans/{plan_id}/export", response_class=Response)
async def export_plan(ws: Ws, plan_id: UUID, fmt: Literal["csv", "xlsx"] = "xlsx") -> Response:
    await get_plan(ws, plan_id, include_routes=False)
    rows = await plan_rows(ws.session, plan_id)
    if fmt == "csv":
        return Response(
            to_csv(rows),
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="cyclone-plan-{plan_id}.csv"'},
        )
    return Response(
        to_xlsx(rows),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="cyclone-plan-{plan_id}.xlsx"'},
    )
