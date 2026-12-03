"""Territory balancing and multi-day route planning (CLAUDE.md rule 8: deterministic). Pure.

1. `balance_territories`: seeded k-means, then move stops from overloaded to underloaded reps
   until workloads are within tolerance.
2. `plan_days`: per rep, an OR-Tools VRP where each "vehicle" is one working day starting and
   ending at the office, with a time budget per day; stops that don't fit are dropped (reported).
Travel time = haversine × circuity factor at an average urban speed (no paid matrix API).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from urllib.parse import quote

from ortools.constraint_solver import pywrapcp, routing_enums_pb2

from app.domain.grid import haversine_km

LatLng = tuple[float, float]


@dataclass(frozen=True)
class Stop:
    id: str
    lat: float
    lng: float
    service_minutes: int


@dataclass(frozen=True)
class TravelModel:
    circuity: float = 1.3
    speed_kmh: float = 25.0

    def minutes(self, a: LatLng, b: LatLng) -> int:
        return math.ceil(haversine_km(a, b) * self.circuity / self.speed_kmh * 60)

    def metres(self, a: LatLng, b: LatLng) -> int:
        return round(haversine_km(a, b) * self.circuity * 1000)


@dataclass
class Territory:
    rep_index: int
    stops: list[Stop]

    def centroid(self) -> LatLng:
        if not self.stops:
            return (0.0, 0.0)
        return (
            sum(s.lat for s in self.stops) / len(self.stops),
            sum(s.lng for s in self.stops) / len(self.stops),
        )


def _workload(stops: list[Stop], centroid: LatLng, travel: TravelModel) -> float:
    """Service time + rough travel estimate (each stop ~ one hop from the cluster centre)."""
    return sum(s.service_minutes + travel.minutes((s.lat, s.lng), centroid) for s in stops)


def balance_territories(
    stops: list[Stop], reps: int, travel: TravelModel, *, tolerance: float = 0.15, iterations: int = 30
) -> list[Territory]:
    if reps <= 0:
        raise ValueError("reps must be positive")
    pts = sorted(stops, key=lambda s: s.id)  # deterministic input order
    if not pts:
        return [Territory(i, []) for i in range(reps)]
    # Farthest-point initialisation from the westernmost stop (deterministic).
    centres: list[LatLng] = [min(((s.lat, s.lng) for s in pts), key=lambda p: (p[1], p[0]))]
    while len(centres) < min(reps, len(pts)):
        far = max(pts, key=lambda s: min(haversine_km((s.lat, s.lng), c) for c in centres))
        centres.append((far.lat, far.lng))
    while len(centres) < reps:
        centres.append(centres[-1])
    assign = [0] * len(pts)
    for _ in range(iterations):
        new = [min(range(reps), key=lambda k: (haversine_km((s.lat, s.lng), centres[k]), k)) for s in pts]
        if new == assign and _ > 0:
            break
        assign = new
        for k in range(reps):
            members = [pts[i] for i in range(len(pts)) if assign[i] == k]
            if members:
                centres[k] = (
                    sum(m.lat for m in members) / len(members),
                    sum(m.lng for m in members) / len(members),
                )
    groups = [[pts[i] for i in range(len(pts)) if assign[i] == k] for k in range(reps)]
    # Rebalance: move the stop nearest to the lightest cluster out of the heaviest one.
    for _ in range(len(pts) * 2):
        loads = [_workload(g, centres[k], travel) for k, g in enumerate(groups)]
        mean = sum(loads) / reps
        hi, lo = max(range(reps), key=lambda k: loads[k]), min(range(reps), key=lambda k: loads[k])
        if mean == 0 or (loads[hi] - loads[lo]) / mean <= tolerance or not groups[hi]:
            break
        mover = min(groups[hi], key=lambda s: (haversine_km((s.lat, s.lng), centres[lo]), s.id))
        groups[hi].remove(mover)
        groups[lo].append(mover)
    return [Territory(k, sorted(g, key=lambda s: s.id)) for k, g in enumerate(groups)]


def imbalance(territories: list[Territory], travel: TravelModel) -> float:
    loads = [_workload(t.stops, t.centroid(), travel) for t in territories]
    mean = sum(loads) / len(loads) if loads else 0
    return round((max(loads) - min(loads)) / mean, 3) if mean else 0.0


@dataclass
class DayRoute:
    day_index: int
    stops: list[Stop]
    legs_minutes: list[int]  # travel minutes before each stop, then the return to office
    legs_metres: list[int]

    @property
    def travel_minutes(self) -> int:
        return sum(self.legs_minutes)

    @property
    def work_minutes(self) -> int:
        return self.travel_minutes + sum(s.service_minutes for s in self.stops)


@dataclass
class RepPlan:
    days: list[DayRoute]
    dropped: list[Stop] = field(default_factory=list)


def plan_days(
    stops: list[Stop],
    office: LatLng,
    days: int,
    work_minutes: int,
    travel: TravelModel,
    *,
    solution_limit: int = 200,
) -> RepPlan:
    if not stops:
        return RepPlan([DayRoute(d, [], [], []) for d in range(days)])
    points = [office, *((s.lat, s.lng) for s in stops)]
    n = len(points)
    minutes = [[travel.minutes(points[i], points[j]) for j in range(n)] for i in range(n)]
    service = [0, *(s.service_minutes for s in stops)]
    manager = pywrapcp.RoutingIndexManager(n, days, 0)
    routing = pywrapcp.RoutingModel(manager)

    def time_cb(i: int, j: int) -> int:
        a, b = manager.IndexToNode(i), manager.IndexToNode(j)
        return int(minutes[a][b] + service[a])

    cb = routing.RegisterTransitCallback(time_cb)
    routing.SetArcCostEvaluatorOfAllVehicles(cb)
    routing.AddDimension(cb, 0, work_minutes, True, "time")
    # Penalise the longest day so work spreads across days instead of packing a few and leaving
    # others empty (pure travel minimisation would happily do that).
    routing.GetDimensionOrDie("time").SetGlobalSpanCostCoefficient(100)
    penalty = 100_000  # dropping a stop is allowed but expensive
    for node in range(1, n):
        routing.AddDisjunction([manager.NodeToIndex(node)], penalty)
    params = pywrapcp.DefaultRoutingSearchParameters()
    params.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    params.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    params.solution_limit = solution_limit  # bounded by solutions, not wall-clock → reproducible
    params.time_limit.seconds = 20  # safety net only
    solution = routing.SolveWithParameters(params)
    if solution is None:
        return RepPlan([DayRoute(d, [], [], []) for d in range(days)], dropped=list(stops))
    visited: set[int] = set()
    out: list[DayRoute] = []
    for d in range(days):
        idx = routing.Start(d)
        prev = 0
        day_stops: list[Stop] = []
        legs_m: list[int] = []
        legs_d: list[int] = []
        idx = solution.Value(routing.NextVar(idx))
        while not routing.IsEnd(idx):
            node = manager.IndexToNode(idx)
            visited.add(node)
            day_stops.append(stops[node - 1])
            legs_m.append(minutes[prev][node])
            legs_d.append(travel.metres(points[prev], points[node]))
            prev = node
            idx = solution.Value(routing.NextVar(idx))
        if day_stops:
            legs_m.append(minutes[prev][0])
            legs_d.append(travel.metres(points[prev], points[0]))
        out.append(DayRoute(d, day_stops, legs_m, legs_d))
    dropped = [stops[i - 1] for i in range(1, n) if i not in visited]
    return RepPlan(out, dropped)


def nav_links(office: LatLng, stops: list[Stop], *, max_waypoints: int = 8) -> list[str]:
    """Google Maps directions URLs for a day, split so no link exceeds `max_waypoints`
    (mobile clients accept only a few). Each link starts where the previous one ended."""
    if not stops:
        return []
    pts = [office, *((s.lat, s.lng) for s in stops), office]
    links = []
    step = max_waypoints + 1
    i = 0
    while i < len(pts) - 1:
        chunk = pts[i : i + step + 1]
        origin, dest, mids = chunk[0], chunk[-1], chunk[1:-1]
        url = (
            f"https://www.google.com/maps/dir/?api=1&travelmode=driving"
            f"&origin={origin[0]:.6f},{origin[1]:.6f}&destination={dest[0]:.6f},{dest[1]:.6f}"
        )
        if mids:
            url += "&waypoints=" + quote("|".join(f"{p[0]:.6f},{p[1]:.6f}" for p in mids), safe=",")
        links.append(url)
        i += step
    return links
