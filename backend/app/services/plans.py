"""Coverage plans: pick qualified leads → balanced rep territories → per-day routes → nav links
→ (optional) pitches. Everything except pitches is deterministic."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import tenant_session
from app.domain.routing import Stop, TravelModel, balance_territories, imbalance, nav_links, plan_days


class PlanParams(BaseModel):
    reps: list[str] = Field(min_length=1, max_length=20)
    days: int = Field(ge=1, le=10)
    work_minutes: int = Field(default=480, ge=60, le=720)
    service_minutes: int = Field(default=30, ge=5, le=240)
    min_score: int = Field(default=50, ge=0, le=100)
    include_lapsed: bool = True
    start_date: date | None = None
    day_start: time = time(9, 0)
    office: tuple[float, float] | None = None  # (lat, lng); default: centre of the selected leads
    max_stops: int = Field(default=400, ge=1, le=2000)
    generate_pitches: bool = True


async def create_plan(
    session: AsyncSession, workspace_id: UUID, profile_id: UUID, name: str, params: PlanParams, user_id: UUID
) -> UUID:
    plan_id = uuid4()
    await session.execute(
        text("""
        INSERT INTO coverage_plans (id, workspace_id, profile_id, name, params, status, created_by)
        VALUES (:id, :w, :p, :n, CAST(:params AS jsonb), 'queued', :u)
    """),
        {
            "id": plan_id,
            "w": workspace_id,
            "p": profile_id,
            "n": name,
            "params": params.model_dump_json(),
            "u": user_id,
        },
    )
    return plan_id


async def _select_leads(session: AsyncSession, p: PlanParams) -> list[Any]:
    statuses = ["prospect", "lapsed_customer"] if p.include_lapsed else ["prospect"]
    return list(
        (
            await session.execute(
                text("""
        SELECT a.id, ST_Y(a.geom) AS lat, ST_X(a.geom) AS lng, a.icp_score, a.status
        FROM accounts a
        WHERE a.geom IS NOT NULL AND a.status = ANY(CAST(:st AS text[]))
          AND (a.status = 'lapsed_customer' OR coalesce(a.icp_score, 0) >= :min)
        ORDER BY (a.status = 'lapsed_customer') DESC, a.icp_score DESC NULLS LAST, a.id
        LIMIT :lim
    """),
                {"st": statuses, "min": p.min_score, "lim": p.max_stops},
            )
        ).all()
    )


async def run_plan(workspace_id: UUID, plan_id: UUID) -> dict[str, Any]:
    async with tenant_session(workspace_id) as s:
        row = (
            await s.execute(
                text("SELECT params, status FROM coverage_plans WHERE id = :id FOR UPDATE"), {"id": plan_id}
            )
        ).one()
        p = PlanParams.model_validate(row.params)
        await s.execute(text("UPDATE coverage_plans SET status = 'solving' WHERE id = :id"), {"id": plan_id})
        leads = await _select_leads(s, p)
    try:
        summary = await _solve_and_store(workspace_id, plan_id, p, leads)
    except Exception as exc:
        async with tenant_session(workspace_id) as s:
            await s.execute(
                text("""UPDATE coverage_plans SET status = 'failed',
                summary = CAST(:sm AS jsonb) WHERE id = :id"""),
                {"id": plan_id, "sm": json.dumps({"error": str(exc)[:400]})},
            )
        raise
    if p.generate_pitches:
        from app.services.pitches import generate_for_plan

        summary["pitches"] = await generate_for_plan(workspace_id, plan_id)
        async with tenant_session(workspace_id) as s:
            await s.execute(
                text("UPDATE coverage_plans SET summary = CAST(:sm AS jsonb) WHERE id = :id"),
                {"id": plan_id, "sm": json.dumps(summary)},
            )
    return summary


async def _solve_and_store(
    workspace_id: UUID, plan_id: UUID, p: PlanParams, leads: list[Any]
) -> dict[str, Any]:
    travel = TravelModel()
    stops = [Stop(str(r.id), float(r.lat), float(r.lng), p.service_minutes) for r in leads]
    office = p.office or (
        (sum(s.lat for s in stops) / len(stops), sum(s.lng for s in stops) / len(stops))
        if stops
        else (0.0, 0.0)
    )
    territories = balance_territories(stops, len(p.reps), travel)
    start = p.start_date or (date.today() + timedelta(days=1))
    summary: dict[str, Any] = {"leads_selected": len(stops), "office": list(office), "reps": []}
    async with tenant_session(workspace_id) as s:
        for t in territories:
            rep_plan = plan_days(t.stops, office, p.days, p.work_minutes, travel)
            planned = sum(len(d.stops) for d in rep_plan.days)
            terr_id = uuid4()
            mp = ("MULTIPOINT(" + ",".join(f"{x.lng} {x.lat}" for x in t.stops) + ")") if t.stops else None
            await s.execute(
                text("""
                INSERT INTO plan_territories (id, workspace_id, plan_id, label, geom, stop_count, est_work_minutes)
                VALUES (:id, :w, :p, :l,
                        CASE WHEN CAST(:mp AS text) IS NULL THEN NULL
                             ELSE ST_Multi(ST_Buffer(ST_ConvexHull(ST_GeomFromText(:mp, 4326)), 0.0005)) END,
                        :n, :m)
            """),
                {
                    "id": terr_id,
                    "w": workspace_id,
                    "p": plan_id,
                    "l": p.reps[t.rep_index],
                    "n": planned,
                    "m": sum(d.work_minutes for d in rep_plan.days),
                    "mp": mp,
                },
            )
            for d in rep_plan.days:
                day_id = uuid4()
                await s.execute(
                    text("""
                    INSERT INTO route_days (id, workspace_id, plan_id, territory_id, day_index, planned_date,
                      start_geom, end_geom, distance_m, duration_s, nav_links, solver)
                    VALUES (:id, :w, :p, :t, :d, :date, ST_SetSRID(ST_MakePoint(:olng, :olat), 4326),
                      ST_SetSRID(ST_MakePoint(:olng, :olat), 4326), :dist, :dur, :links, CAST(:solver AS jsonb))
                """),
                    {
                        "id": day_id,
                        "w": workspace_id,
                        "p": plan_id,
                        "t": terr_id,
                        "d": d.day_index,
                        "date": start + timedelta(days=d.day_index),
                        "olat": office[0],
                        "olng": office[1],
                        "dist": sum(d.legs_metres),
                        "dur": d.work_minutes * 60,
                        "links": nav_links(office, d.stops),
                        "solver": json.dumps(
                            {
                                "engine": "or-tools",
                                "matrix": "haversine×1.3 @25 km/h",
                                "travel_minutes": d.travel_minutes,
                            }
                        ),
                    },
                )
                clock = datetime.combine(start, p.day_start)
                for i, st in enumerate(d.stops):
                    clock += timedelta(minutes=d.legs_minutes[i])
                    await s.execute(
                        text("""
                        INSERT INTO route_stops (workspace_id, route_day_id, account_id, stop_order, eta,
                          service_minutes, travel_s_from_prev, distance_m_from_prev)
                        VALUES (:w, :day, :a, :o, :eta, :svc, :ts, :dm)
                    """),
                        {
                            "w": workspace_id,
                            "day": day_id,
                            "a": UUID(st.id),
                            "o": i + 1,
                            "eta": clock.time(),
                            "svc": st.service_minutes,
                            "ts": d.legs_minutes[i] * 60,
                            "dm": d.legs_metres[i],
                        },
                    )
                    clock += timedelta(minutes=st.service_minutes)
            summary["reps"].append(
                {
                    "rep": p.reps[t.rep_index],
                    "assigned": len(t.stops),
                    "planned": planned,
                    "dropped": len(rep_plan.dropped),
                }
            )
        summary["imbalance"] = imbalance(territories, travel)
        summary["planned"] = sum(r["planned"] for r in summary["reps"])
        summary["dropped"] = sum(r["dropped"] for r in summary["reps"])
        await s.execute(
            text("UPDATE coverage_plans SET status = 'ready', summary = CAST(:sm AS jsonb) WHERE id = :id"),
            {"id": plan_id, "sm": json.dumps(summary)},
        )
    return summary
