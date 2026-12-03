"""Coverage classification per grid cell (docs/schema.md "Coverage classification"). Pure."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

CoverageClass = Literal["well_covered", "under_covered", "virgin", "insufficient_data"]


@dataclass(frozen=True)
class CoverageSettings:
    high: float = 0.40
    low: float = 0.10
    min_prospects: int = 3
    min_confidence: float = 0.5
    lapsed_weight: float = 0.5
    min_score: int = 50

    @classmethod
    def from_workspace(cls, settings: dict[str, object]) -> CoverageSettings:
        raw = settings.get("coverage")
        if not isinstance(raw, dict):
            return cls()
        known = {k: raw[k] for k in cls.__dataclass_fields__ if k in raw}
        return cls(**known)


@dataclass(frozen=True)
class CellCounts:
    active: int
    lapsed: int
    qualified_prospects: int
    weighted_prospect_score: float
    searched: bool  # did a discovery run actually search this cell?
    sources: tuple[str, ...]


@dataclass(frozen=True)
class CellCoverage:
    penetration: float | None
    coverage_class: CoverageClass
    data_confidence: float


def classify(c: CellCounts, s: CoverageSettings) -> CellCoverage:
    covered = c.active + s.lapsed_weight * c.lapsed
    universe = covered + c.qualified_prospects
    penetration = round(covered / universe, 3) if universe > 0 else None
    # Confidence: was the cell searched, and is there enough evidence to judge it?
    confidence = 0.0
    if c.searched:
        confidence += 0.5
    confidence += 0.25 * min(1.0, len(c.sources) / 2)
    confidence += 0.25 * min(1.0, universe / 5)
    confidence = round(min(1.0, confidence), 2)
    if confidence < s.min_confidence or penetration is None:
        cls: CoverageClass = "insufficient_data"
    elif penetration >= s.high:
        cls = "well_covered"
    elif penetration < s.low and c.qualified_prospects >= s.min_prospects:
        cls = "virgin"
    else:
        cls = "under_covered"
    return CellCoverage(penetration, cls, confidence)
