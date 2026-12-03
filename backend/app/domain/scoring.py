"""Deterministic ICP scoring (CLAUDE.md rule 8). Unknown is not false: a signal with no evidence
contributes nothing and lowers confidence instead of counting as a miss."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app.profile.spec import DiscoveryProfileSpec, Disqualifier, Extractor, Feature, Signal


@dataclass
class ScoreResult:
    score: int
    confidence: float
    disqualified: bool
    breakdown: dict[str, Any] = field(default_factory=dict)

    @property
    def matched_signal_ids(self) -> list[str]:
        return [k for k, v in self.breakdown.get("signals", {}).items() if v["result"] is True]


def features_from_places(payload: dict[str, Any]) -> dict[Feature, Any]:
    """Map a Places Details payload onto scoring features. Missing → absent (unknown)."""
    out: dict[Feature, Any] = {}
    if "rating" in payload:
        out[Feature.rating] = float(payload["rating"])
    if "userRatingCount" in payload:
        out[Feature.review_count] = float(payload["userRatingCount"])
    if payload.get("businessStatus"):
        out[Feature.business_status] = str(payload["businessStatus"])
    if payload.get("types"):
        out[Feature.types] = [str(t) for t in payload["types"]]
    if payload.get("primaryType"):
        out[Feature.primary_type] = str(payload["primaryType"])
    name = (payload.get("displayName") or {}).get("text")
    if name:
        out[Feature.name] = str(name)
    out[Feature.website] = bool(payload.get("websiteUri"))
    out[Feature.phone] = bool(payload.get("internationalPhoneNumber") or payload.get("nationalPhoneNumber"))
    return out


def _as_texts(v: Any) -> list[str]:
    return [str(x).lower() for x in v] if isinstance(v, list) else [str(v).lower()]


def _evaluate(
    extractor: Extractor,
    feature: Feature,
    features: dict[Feature, Any],
    *,
    gte: float | None = None,
    lte: float | None = None,
    values: list[str] | None = None,
    keywords: list[str] | None = None,
) -> bool | None:
    if feature not in features:
        return None
    v = features[feature]
    match extractor:
        case Extractor.numeric_threshold:
            ok = True
            if gte is not None:
                ok = ok and float(v) >= gte
            if lte is not None:
                ok = ok and float(v) <= lte
            return ok
        case Extractor.field_equals | Extractor.field_in:
            wanted = {x.lower() for x in values or []}
            return bool(wanted & set(_as_texts(v)))
        case Extractor.keyword_present:
            hay = " ".join(_as_texts(v)).replace("_", " ")
            return any(k.lower().replace("_", " ") in hay for k in keywords or [])
        case Extractor.field_present:
            return bool(v)
    raise AssertionError(extractor)


def evaluate_signal(s: Signal, features: dict[Feature, Any]) -> bool | None:
    return _evaluate(
        s.extractor, s.feature, features, gte=s.gte, lte=s.lte, values=s.values, keywords=s.keywords
    )


def evaluate_disqualifier(d: Disqualifier, features: dict[Feature, Any]) -> bool:
    return _evaluate(d.extractor, d.feature, features, values=d.values, keywords=d.keywords) is True


def score(spec: DiscoveryProfileSpec, features: dict[Feature, Any]) -> ScoreResult:
    hit = [d.feature.value for d in spec.disqualifiers if evaluate_disqualifier(d, features)]
    signals: dict[str, dict[str, Any]] = {}
    total = known = earned = 0.0
    for s in spec.signals:
        r = evaluate_signal(s, features)
        signals[s.id] = {"label": s.label, "weight": s.weight, "result": r}
        total += s.weight
        if r is not None:
            known += s.weight
            if r:
                earned += s.weight
    if hit:
        return ScoreResult(0, 1.0, True, {"signals": signals, "disqualified_by": hit})
    if total == 0:  # no signals configured: every match of the search is equally good
        return ScoreResult(50, 0.0, False, {"signals": signals})
    return ScoreResult(round(100 * earned / total), round(known / total, 2), False, {"signals": signals})
