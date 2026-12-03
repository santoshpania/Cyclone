"""DiscoveryProfileSpec v1 — demo subset (docs/adr/0003). The LLM fills it, code validates it,
and only code turns it into API calls. Signals use flat, Gemini-friendly fields instead of a
free-form params dict."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

SPEC_SCHEMA_VERSION: Literal[1] = 1
MAX_SEGMENTS = 8
MAX_QUERIES_PER_SEGMENT = 3
MAX_SIGNALS = 12


class Extractor(StrEnum):
    numeric_threshold = "numeric_threshold"
    field_equals = "field_equals"
    field_in = "field_in"
    keyword_present = "keyword_present"
    field_present = "field_present"


class Feature(StrEnum):
    """Features available for every discovered business (from Places Details). Generic, not industry data."""

    rating = "rating"
    review_count = "review_count"
    business_status = "business_status"
    types = "types"
    primary_type = "primary_type"
    name = "name"
    website = "website"
    phone = "phone"


NUMERIC = {Feature.rating, Feature.review_count}
TEXTUAL = {Feature.business_status, Feature.primary_type, Feature.name, Feature.types}
PRESENCE = {Feature.website, Feature.phone}
EXTRACTOR_FEATURES: dict[Extractor, set[Feature]] = {
    Extractor.numeric_threshold: NUMERIC,
    Extractor.field_equals: TEXTUAL,
    Extractor.field_in: TEXTUAL,
    Extractor.keyword_present: {Feature.name, Feature.types, Feature.primary_type},
    Extractor.field_present: PRESENCE,
}


class PlacesQuery(BaseModel):
    text_query: str = Field(min_length=2, max_length=80)
    included_type: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{1,40}$")


class Segment(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9_]{1,32}$")
    label: str = Field(min_length=1, max_length=80)
    places_queries: list[PlacesQuery] = Field(min_length=1, max_length=MAX_QUERIES_PER_SEGMENT)


class Signal(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9_]{1,32}$")
    label: str = Field(min_length=1, max_length=80)
    extractor: Extractor
    feature: Feature
    gte: float | None = None
    lte: float | None = None
    values: list[str] = Field(default_factory=list, max_length=20)
    keywords: list[str] = Field(default_factory=list, max_length=20)
    weight: float = Field(gt=0, le=100)

    @model_validator(mode="after")
    def _params_fit_extractor(self) -> Signal:
        if self.feature not in EXTRACTOR_FEATURES[self.extractor]:
            raise ValueError(f"{self.extractor.value} cannot use feature {self.feature.value}")
        if self.extractor is Extractor.numeric_threshold and self.gte is None and self.lte is None:
            raise ValueError("numeric_threshold needs gte or lte")
        if self.extractor in (Extractor.field_equals, Extractor.field_in) and not self.values:
            raise ValueError(f"{self.extractor.value} needs values")
        if self.extractor is Extractor.keyword_present and not self.keywords:
            raise ValueError("keyword_present needs keywords")
        return self


class Disqualifier(BaseModel):
    extractor: Literal[Extractor.field_equals, Extractor.field_in, Extractor.keyword_present]
    feature: Feature
    values: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)


class PitchSettings(BaseModel):
    languages: list[str] = Field(default_factory=lambda: ["en", "ar"], min_length=1, max_length=4)
    tone: str = Field(default="consultative", max_length=40)
    guidance: str = Field(default="", max_length=600)


class DiscoveryProfileSpec(BaseModel):
    schema_version: Literal[1] = SPEC_SCHEMA_VERSION
    icp_summary: str = Field(min_length=1, max_length=400)
    segments: list[Segment] = Field(min_length=1, max_length=MAX_SEGMENTS)
    signals: list[Signal] = Field(default_factory=list, max_length=MAX_SIGNALS)
    disqualifiers: list[Disqualifier] = Field(default_factory=list, max_length=10)
    pitch: PitchSettings = Field(default_factory=PitchSettings)

    @field_validator("signals")
    @classmethod
    def _normalise_weights(cls, signals: list[Signal]) -> list[Signal]:
        total = sum(s.weight for s in signals)
        if signals and total > 0:
            for s in signals:
                s.weight = round(100 * s.weight / total, 2)
        return signals

    @model_validator(mode="after")
    def _unique_ids(self) -> DiscoveryProfileSpec:
        for kind, ids in (
            ("segment", [s.id for s in self.segments]),
            ("signal", [s.id for s in self.signals]),
        ):
            if len(ids) != len(set(ids)):
                raise ValueError(f"duplicate {kind} ids")
        return self

    def all_queries(self) -> list[PlacesQuery]:
        seen: dict[tuple[str, str | None], PlacesQuery] = {}
        for seg in self.segments:
            for q in seg.places_queries:
                seen.setdefault((q.text_query.strip().lower(), q.included_type), q)
        return list(seen.values())
