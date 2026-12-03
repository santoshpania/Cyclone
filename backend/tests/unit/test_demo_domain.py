import random
from urllib.parse import parse_qs, urlparse

import h3
import pytest
from pydantic import ValidationError

from app.domain import grid
from app.domain.coverage import CellCounts, CoverageSettings, classify
from app.domain.routing import Stop, TravelModel, balance_territories, imbalance, nav_links, plan_days
from app.domain.scoring import features_from_places, score
from app.profile.spec import DiscoveryProfileSpec, Feature

SPEC = DiscoveryProfileSpec.model_validate(
    {
        "icp_summary": "test",
        "segments": [{"id": "s1", "label": "Seg", "places_queries": [{"text_query": "widget shop"}]}],
        "signals": [
            {
                "id": "busy",
                "label": "Many reviews",
                "extractor": "numeric_threshold",
                "feature": "review_count",
                "gte": 100,
                "weight": 30,
            },
            {
                "id": "web",
                "label": "Has website",
                "extractor": "field_present",
                "feature": "website",
                "weight": 10,
            },
            {
                "id": "kw",
                "label": "Name says group",
                "extractor": "keyword_present",
                "feature": "name",
                "keywords": ["group"],
                "weight": 10,
            },
        ],
        "disqualifiers": [
            {"extractor": "field_equals", "feature": "business_status", "values": ["CLOSED_PERMANENTLY"]}
        ],
    }
)


def test_spec_normalises_weights_and_validates_extractor_fields() -> None:
    assert [s.weight for s in SPEC.signals] == [60.0, 20.0, 20.0]
    with pytest.raises(ValidationError, match="cannot use feature"):
        DiscoveryProfileSpec.model_validate(
            {
                **SPEC.model_dump(),
                "signals": [
                    {
                        "id": "x",
                        "label": "x",
                        "extractor": "numeric_threshold",
                        "feature": "name",
                        "gte": 1,
                        "weight": 1,
                    }
                ],
            }
        )
    with pytest.raises(ValidationError, match="needs keywords"):
        DiscoveryProfileSpec.model_validate(
            {
                **SPEC.model_dump(),
                "signals": [
                    {"id": "x", "label": "x", "extractor": "keyword_present", "feature": "name", "weight": 1}
                ],
            }
        )


def test_scoring_unknown_is_not_false() -> None:
    full = features_from_places(
        {
            "displayName": {"text": "Acme Group"},
            "userRatingCount": 250,
            "websiteUri": "https://acme.test",
            "businessStatus": "OPERATIONAL",
        }
    )
    r = score(SPEC, full)
    assert (r.score, r.confidence, r.disqualified) == (100, 1.0, False)
    assert set(r.matched_signal_ids) == {"busy", "web", "kw"}
    # No review count at all: that signal is unknown — score drops, confidence drops, not a "miss" penalty.
    partial = features_from_places({"displayName": {"text": "Acme Group"}, "websiteUri": "https://acme.test"})
    r2 = score(SPEC, partial)
    assert r2.score == 40 and r2.confidence == 0.4
    assert r2.breakdown["signals"]["busy"]["result"] is None
    # Known miss counts in confidence but earns nothing.
    miss = features_from_places({"displayName": {"text": "Acme"}, "userRatingCount": 5})
    r3 = score(SPEC, miss)
    assert r3.score == 0 and r3.confidence == 1.0


def test_disqualifier_zeroes_score() -> None:
    f = features_from_places({"displayName": {"text": "Acme Group"}, "businessStatus": "CLOSED_PERMANENTLY"})
    r = score(SPEC, f)
    assert r.disqualified and r.score == 0 and r.breakdown["disqualified_by"] == ["business_status"]
    assert Feature.business_status in f


def test_grid_cells_cover_circle_and_round_trip() -> None:
    cells = grid.cells_for_circle(25.14, 55.235, 1.0)
    assert 3 <= len(cells) <= 12
    assert all(h3.get_resolution(c) == grid.BASE_RES for c in cells)
    assert grid.from_int(grid.to_int(cells[0])) == cells[0]
    assert grid.to_int(cells[0]) < 2**63  # fits in Postgres bigint
    bb = grid.cell_bbox(cells[0])
    assert bb.south < bb.north and bb.west < bb.east
    assert len(grid.children(cells[0])) == 7
    assert grid.cell_wkt(cells[0]).startswith("MULTIPOLYGON(((")


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        (CellCounts(5, 0, 2, 120.0, True, ("csv_import", "google_places")), "well_covered"),
        (CellCounts(0, 0, 8, 500.0, True, ("google_places",)), "virgin"),
        (CellCounts(1, 0, 4, 200.0, True, ("csv_import", "google_places")), "under_covered"),
        (CellCounts(0, 0, 1, 60.0, False, ("csv_import",)), "insufficient_data"),  # never searched
        (CellCounts(0, 0, 0, 0.0, True, ("google_places",)), "insufficient_data"),  # nothing to judge
    ],
)
def test_coverage_classification(counts: CellCounts, expected: str) -> None:
    assert classify(counts, CoverageSettings()).coverage_class == expected


def test_coverage_settings_from_workspace_ignores_unknown_keys() -> None:
    s = CoverageSettings.from_workspace({"coverage": {"high": 0.6, "bogus": 1}})
    assert s.high == 0.6 and s.low == 0.10


def _stops(n: int, seed: int = 7) -> list[Stop]:
    rnd = random.Random(seed)
    return [Stop(f"s{i:03d}", 25.10 + rnd.random() * 0.08, 55.18 + rnd.random() * 0.10, 30) for i in range(n)]


def test_territories_are_balanced_and_deterministic() -> None:
    travel = TravelModel()
    stops = _stops(120)
    a = balance_territories(stops, 3, travel)
    b = balance_territories(list(reversed(stops)), 3, travel)
    assert [[s.id for s in t.stops] for t in a] == [[s.id for s in t.stops] for t in b]
    assert sum(len(t.stops) for t in a) == 120
    assert imbalance(a, travel) <= 0.15


def test_day_routes_respect_time_budget_and_report_dropped() -> None:
    travel = TravelModel()
    stops = _stops(40)
    office = (25.14, 55.23)
    plan = plan_days(stops, office, days=3, work_minutes=240, travel=travel, solution_limit=50)
    served = [s for d in plan.days for s in d.stops]
    assert len(served) + len(plan.dropped) == 40
    assert len({s.id for s in served}) == len(served)
    assert all(d.work_minutes <= 240 for d in plan.days)
    assert plan.dropped  # 40 × 30 min can't fit in 3 × 4 h
    again = plan_days(stops, office, days=3, work_minutes=240, travel=travel, solution_limit=50)
    assert [[s.id for s in d.stops] for d in again.days] == [[s.id for s in d.stops] for d in plan.days]


def test_days_are_balanced_when_capacity_allows() -> None:
    plan = plan_days(
        _stops(18), (25.14, 55.23), days=3, work_minutes=420, travel=TravelModel(), solution_limit=100
    )
    sizes = [len(d.stops) for d in plan.days]
    assert not plan.dropped and sum(sizes) == 18
    assert min(sizes) > 0 and max(sizes) - min(sizes) <= 3, sizes


def test_nav_links_chunk_waypoints_and_chain() -> None:
    stops = _stops(20)
    links = nav_links((25.14, 55.23), stops, max_waypoints=8)
    assert len(links) == 3  # 22 points → legs of ≤ 10 points
    prev_dest = None
    for url in links:
        q = parse_qs(urlparse(url).query)
        wps = q.get("waypoints", [""])[0]
        assert len([w for w in wps.split("|") if w]) <= 8
        if prev_dest:
            assert q["origin"][0] == prev_dest
        prev_dest = q["destination"][0]
    assert prev_dest == "25.140000,55.230000"  # back at the office
    assert nav_links((0, 0), []) == []
