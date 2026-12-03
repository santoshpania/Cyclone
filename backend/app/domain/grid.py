"""H3 grid helpers (CLAUDE.md rule 5: H3 computed in Python, stored as bigint). Pure."""

from __future__ import annotations

import math
from dataclasses import dataclass

import h3

BASE_RES = 8  # ~0.74 km² cells: a few minutes' walk across, good granularity for coverage
MAX_RES = 10  # deepest subdivision for saturated Text Search cells
EARTH_KM = 6371.0088


@dataclass(frozen=True)
class BBox:
    south: float
    west: float
    north: float
    east: float


def circle_polygon(lat: float, lng: float, radius_km: float, n: int = 48) -> list[tuple[float, float]]:
    """(lat, lng) ring approximating a circle (good enough below ~50 km)."""
    pts = []
    for i in range(n):
        a = 2 * math.pi * i / n
        dlat = (radius_km / EARTH_KM) * math.cos(a)
        dlng = (radius_km / EARTH_KM) * math.sin(a) / math.cos(math.radians(lat))
        pts.append((lat + math.degrees(dlat), lng + math.degrees(dlng)))
    return pts


def cells_for_circle(lat: float, lng: float, radius_km: float, res: int = BASE_RES) -> list[str]:
    cells = h3.h3shape_to_cells(h3.LatLngPoly(circle_polygon(lat, lng, radius_km)), res)
    if not cells:  # tiny circle: at least the centre cell
        cells = [h3.latlng_to_cell(lat, lng, res)]
    return sorted(cells)


def cell_bbox(cell: str) -> BBox:
    ring = h3.cell_to_boundary(cell)
    lats = [p[0] for p in ring]
    lngs = [p[1] for p in ring]
    return BBox(min(lats), min(lngs), max(lats), max(lngs))


def cell_ring_lnglat(cell: str) -> list[tuple[float, float]]:
    """Closed (lng, lat) ring for WKT/GeoJSON."""
    ring = [(lng, lat) for lat, lng in h3.cell_to_boundary(cell)]
    return [*ring, ring[0]]


def cell_wkt(cell: str) -> str:
    return "MULTIPOLYGON(((" + ",".join(f"{x} {y}" for x, y in cell_ring_lnglat(cell)) + ")))"


def children(cell: str) -> list[str]:
    return sorted(h3.cell_to_children(cell, h3.get_resolution(cell) + 1))


def to_int(cell: str) -> int:
    return int(h3.str_to_int(cell))


def from_int(value: int) -> str:
    return str(h3.int_to_str(value))


def cell_of(lat: float, lng: float, res: int = BASE_RES) -> str:
    return str(h3.latlng_to_cell(lat, lng, res))


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    (lat1, lng1), (lat2, lng2) = a, b
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_KM * math.asin(math.sqrt(h))
