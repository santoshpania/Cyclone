"""Demo slice end to end: ICP → discovery (mocked Places) → scoring → coverage → plan → export.
Includes the mandatory cost guard tests for Places (CLAUDE.md)."""

from __future__ import annotations

import io
import json
import re
from typing import Any

import httpx
import psycopg
import pytest
import respx
from openpyxl import load_workbook

from app.adapters.geocoding import set_geocoders
from app.adapters.google_places import set_places_client
from app.adapters.google_places.client import FieldMaskError, PlacesClient
from app.adapters.google_places.field_masks import Tier
from app.adapters.llm import set_llm_client
from app.adapters.llm.fake import FakeLLM
from app.domain.grid import BBox
from app.profile.planner import PROMPT_NAME as PLANNER_PROMPT
from app.services.pitches import PROMPT_NAME as PITCH_PROMPT
from app.settings import get_settings
from tests.conftest import ApiUser
from tests.integration.test_imports_api import FakeGeocoder

BASE = "https://places.googleapis.com/v1"
CENTER = (25.1120, 55.2000)  # Al Barsha

SPEC: dict[str, Any] = {
    "icp_summary": "Independent shops that buy widgets",
    "segments": [{"id": "shops", "label": "Widget shops", "places_queries": [{"text_query": "widget shop"}]}],
    "signals": [
        {
            "id": "busy",
            "label": "100+ reviews",
            "extractor": "numeric_threshold",
            "feature": "review_count",
            "gte": 100,
            "weight": 60,
        },
        {
            "id": "web",
            "label": "Has a website",
            "extractor": "field_present",
            "feature": "website",
            "weight": 40,
        },
    ],
    "disqualifiers": [
        {"extractor": "field_equals", "feature": "business_status", "values": ["CLOSED_PERMANENTLY"]}
    ],
    "pitch": {"languages": ["en", "ar"], "guidance": "Lead with next-day delivery."},
}


class FakePlaces:
    """Deterministic fake of Places (New): 4 places per searched rectangle; a 'saturating' query
    returns 60 results for large (res-8) rectangles so the caller must subdivide."""

    def __init__(self) -> None:
        self.search_calls = 0
        self.detail_calls = 0
        self.masks: list[str] = []

    def search(self, request: httpx.Request) -> httpx.Response:
        self.search_calls += 1
        self.masks.append(request.headers.get("X-Goog-FieldMask", ""))
        body = json.loads(request.content)
        rect = body["locationRestriction"]["rectangle"]
        lat = (rect["low"]["latitude"] + rect["high"]["latitude"]) / 2
        lng = (rect["low"]["longitude"] + rect["high"]["longitude"]) / 2
        span = rect["high"]["latitude"] - rect["low"]["latitude"]
        if body["textQuery"] == "saturating query" and span > 0.005:
            page = int(body.get("pageToken", "0"))
            ids = [f"P_{lat:.5f}_{lng:.5f}_{page * 20 + i}" for i in range(20)]
            out: dict[str, Any] = {"places": [{"id": i} for i in ids]}
            if page < 2:
                out["nextPageToken"] = str(page + 1)
            return httpx.Response(200, json=out)
        return httpx.Response(200, json={"places": [{"id": f"P_{lat:.5f}_{lng:.5f}_{i}"} for i in range(4)]})

    def details(self, request: httpx.Request) -> httpx.Response:
        self.detail_calls += 1
        self.masks.append(request.headers.get("X-Goog-FieldMask", ""))
        pid = request.url.path.rsplit("/", 1)[1]
        _, lat, lng, i = pid.split("_")
        n = int(i)
        payload = {
            "id": pid,
            "displayName": {"text": f"Widget Store {pid[-12:]}"},
            "formattedAddress": "Al Barsha, Dubai",
            "location": {"latitude": float(lat) + n * 1e-4, "longitude": float(lng) + n * 1e-4},
            "types": ["store"],
            "businessStatus": "CLOSED_PERMANENTLY" if n == 3 else "OPERATIONAL",
            "userRatingCount": 150 if n % 2 == 0 else 20,
        }
        if n != 1:
            payload["websiteUri"] = f"https://store{n}-{abs(hash(pid)) % 1000}.example.ae"
        return httpx.Response(200, json=payload)


@pytest.fixture
def places() -> Any:
    fake = FakePlaces()
    with respx.mock(assert_all_called=False) as mock:
        mock.post(f"{BASE}/places:searchText").mock(side_effect=fake.search)
        mock.get(url__regex=re.escape(BASE) + r"/places/[^/:]+$").mock(side_effect=fake.details)
        set_places_client(PlacesClient(BASE, "test-key", httpx.AsyncClient()))
        yield fake
    set_places_client(None)


def pitch_response(prompt: str) -> dict[str, Any]:
    return {
        "pitches": [
            {"language": "en", "body": "Hello — we deliver next day."},
            {"language": "ar", "body": "مرحباً — نوصل في اليوم التالي."},
        ]
    }


async def _ready_workspace(alice: ApiUser, spec: dict[str, Any] = SPEC) -> str:
    set_llm_client(FakeLLM({PLANNER_PROMPT: spec, PITCH_PROMPT: pitch_response}))
    set_geocoders([FakeGeocoder()])
    ws = await alice.create_workspace()
    r = await alice.post(f"/workspaces/{ws}/profiles", json={"icp_text": "Independent widget shops in Dubai"})
    assert r.status_code == 201, r.text
    prof = r.json()
    assert prof["status"] == "draft" and prof["compiled"]["signals"][0]["weight"] == 60.0
    r = await alice.post(f"/workspaces/{ws}/profiles/{prof['id']}/activate")
    assert r.status_code == 200 and r.json()["status"] == "active"
    return ws


async def _discover(alice: ApiUser, ws: str, radius_km: float = 0.6) -> dict[str, Any]:
    r = await alice.post(
        f"/workspaces/{ws}/discovery-runs",
        json={"lat": CENTER[0], "lng": CENTER[1], "radius_km": radius_km, "label": "Test area"},
    )
    assert r.status_code == 201, r.text
    run = r.json()
    assert run["status"] == "awaiting_confirmation"
    assert run["stats"]["estimate"]["cells"] >= 1
    r = await alice.post(f"/workspaces/{ws}/discovery-runs/{run['id']}/confirm")
    assert r.status_code == 202
    return dict((await alice.get(f"/workspaces/{ws}/discovery-runs/{run['id']}")).json())


async def test_discovery_scoring_coverage_and_plan_end_to_end(alice: ApiUser, places: FakePlaces) -> None:
    ws = await _ready_workspace(alice)
    run = await _discover(alice, ws)
    assert run["status"] == "succeeded", run["stats"]
    res = run["stats"]["result"]
    cells = res["cells"]
    assert res["place_ids_found"] == cells * 4
    assert res["details_fetched"] == cells * 4
    assert res["accounts_created"] == cells * 4
    assert places.search_calls == cells  # one query × one page per cell
    assert run["actual_cost_usd"] == pytest.approx(cells * 4 * 0.025)
    assert run["actual_cost_usd"] <= run["budget_usd"]
    # Every request carried a mask from the allowed tiers, never "*".
    assert all(m and "*" not in m for m in places.masks)

    m = (await alice.get(f"/workspaces/{ws}/map")).json()
    by_status: dict[str, int] = {}
    for p in m["points"]:
        by_status[p["status"]] = by_status.get(p["status"], 0) + 1
    assert (
        by_status.get("prospect", 0) == cells * 3
    )  # place #3 is CLOSED_PERMANENTLY → disqualified, not on map
    top = max(m["points"], key=lambda p: p["score"] or 0)
    assert top["score"] == 100 and set(top["why"]) == {"100+ reviews", "Has a website"}
    assert len(m["cells"]) >= cells
    assert {c["coverage_class"] for c in m["cells"]} <= {
        "well_covered",
        "under_covered",
        "virgin",
        "insufficient_data",
    }
    assert any(c["icp_prospects"] > 0 for c in m["cells"])

    r = await alice.post(
        f"/workspaces/{ws}/plans",
        json={
            "name": "Week 1",
            "params": {
                "reps": ["Aisha", "Omar"],
                "days": 2,
                "work_minutes": 240,
                "service_minutes": 20,
                "min_score": 50,
            },
        },
    )
    assert r.status_code == 201, r.text
    plan = (await alice.get(f"/workspaces/{ws}/plans/{r.json()['id']}")).json()
    assert plan["status"] == "ready", plan["summary"]
    assert {t["rep"] for t in plan["territories"]} == {"Aisha", "Omar"}
    stops = [s for t in plan["territories"] for d in t["days"] for s in d["stops"]]
    assert len(stops) == plan["summary"]["planned"] > 0
    assert all(s["score"] >= 50 for s in stops)
    assert all(s["pitch_en"] and s["pitch_ar"] for s in stops)
    day = next(d for t in plan["territories"] for d in t["days"] if d["stops"])
    assert day["nav_links"] and day["nav_links"][0].startswith("https://www.google.com/maps/dir/?api=1")
    assert [s["order"] for s in day["stops"]] == list(range(1, len(day["stops"]) + 1))

    csv = await alice.get(f"/workspaces/{ws}/plans/{plan['id']}/export", params={"fmt": "csv"})
    assert csv.status_code == 200 and csv.content.startswith(b"\xef\xbb\xbf")
    text = csv.content.decode("utf-8-sig")
    assert text.splitlines()[0].startswith("Rep,Day,Date,Stop,ETA,Company")
    assert "Google Maps Platform" in text and "OpenStreetMap" in text
    xlsx = await alice.get(f"/workspaces/{ws}/plans/{plan['id']}/export", params={"fmt": "xlsx"})
    wb = load_workbook(io.BytesIO(xlsx.content))
    assert wb.sheetnames == ["Plan", "Attribution"]
    assert wb["Plan"].max_row == len(stops) + 1


async def test_second_run_is_served_from_cache_with_zero_paid_calls(
    alice: ApiUser, places: FakePlaces
) -> None:
    ws = await _ready_workspace(alice)
    first = await _discover(alice, ws)
    calls = (places.search_calls, places.detail_calls)
    second = await _discover(alice, ws)
    res = second["stats"]["result"]
    assert second["status"] == "succeeded"
    assert (places.search_calls, places.detail_calls) == calls  # no HTTP at all
    assert res["cache_hits"] == first["stats"]["result"]["cells"]
    assert res["details_fetched"] == 0 and res["reused_records"] == res["place_ids_found"]
    assert second["actual_cost_usd"] == 0


async def test_saturated_cell_is_subdivided(alice: ApiUser, places: FakePlaces) -> None:
    spec = {
        **SPEC,
        "segments": [{"id": "s", "label": "S", "places_queries": [{"text_query": "saturating query"}]}],
    }
    ws = await _ready_workspace(alice, spec)
    get_settings().discovery_run_budget_usd = 1000.0
    try:
        run = await _discover(alice, ws, radius_km=0.3)
    finally:
        get_settings().discovery_run_budget_usd = 20.0
    res = run["stats"]["result"]
    assert res["saturated_splits"] >= 1
    assert places.search_calls == res["cells"] * 3 + res["saturated_splits"] * 7  # 3 pages, then 7 children


async def test_run_budget_stops_paid_calls(
    alice: ApiUser, places: FakePlaces, owner_conn: psycopg.Connection[Any]
) -> None:
    ws = await _ready_workspace(alice)
    get_settings().discovery_run_budget_usd = 0.06  # room for 2 details at $0.025
    try:
        run = await _discover(alice, ws)
    finally:
        get_settings().discovery_run_budget_usd = 20.0
    res = run["stats"]["result"]
    assert run["status"] == "succeeded" and res["stopped_by_budget"] is True
    assert places.detail_calls == 2 == res["details_fetched"]
    assert run["actual_cost_usd"] <= 0.06
    spent = owner_conn.execute(
        "SELECT sum(est_cost_usd) FROM api_usage_ledger WHERE workspace_id = %s", (ws,)
    ).fetchone()
    assert spent is not None and float(spent[0]) <= 0.06


async def test_places_request_without_valid_mask_raises_before_http() -> None:
    client = PlacesClient(BASE, "k", httpx.AsyncClient())
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{BASE}/places:searchText")
        detail = mock.get(url__regex=r".*/places/.*")
        with pytest.raises(FieldMaskError):
            await client._send("POST", f"{BASE}/places:searchText", "everything", json={})  # type: ignore[arg-type]
        with pytest.raises(FieldMaskError):
            await client.details("abc", Tier.DISCOVERY_IDS)
        assert not route.called and not detail.called
    ok = await _ok_search(client)
    assert ok == []


async def _ok_search(client: PlacesClient) -> list[str]:
    with respx.mock() as mock:
        route = mock.post(f"{BASE}/places:searchText").mock(return_value=httpx.Response(200, json={}))
        res = await client.text_search_ids("x", BBox(25.0, 55.0, 25.01, 55.01), included_type=None)
        assert route.calls.last.request.headers["X-Goog-FieldMask"] == "places.id,nextPageToken"
        return res.place_ids


async def test_profile_rules_are_immutable_once_active(alice: ApiUser) -> None:
    ws = await _ready_workspace(alice)
    prof = (await alice.get(f"/workspaces/{ws}/profiles")).json()[0]
    r = await alice.put(f"/workspaces/{ws}/profiles/{prof['id']}", json=SPEC)
    assert r.status_code == 409


async def test_plan_requires_active_profile_and_planner_requires_llm(alice: ApiUser) -> None:
    ws = await alice.create_workspace()
    r = await alice.post(f"/workspaces/{ws}/plans", json={"params": {"reps": ["A"], "days": 1}})
    assert r.status_code == 409
    r = await alice.post(f"/workspaces/{ws}/profiles", json={"icp_text": "Independent widget shops"})
    assert r.status_code == 503
    assert (await alice.get("/meta/areas")).json()[0]["key"] == "dubai-al-quoz"
