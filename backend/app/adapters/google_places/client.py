"""Google Places API (New) client. Network I/O only; callers do caching and metering.

Guard: every request must carry a field mask from field_masks.MASKS, or it raises before any
HTTP happens (mandatory guard test)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from app.adapters.google_places.field_masks import MASKS, Tier
from app.domain.grid import BBox

MAX_PAGES = 3  # Text Search returns at most 60 results = 3 pages of 20
PAGE_SIZE = 20


class FieldMaskError(ValueError):
    pass


class PlacesError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f"Places API {status}: {message}")
        self.status = status
        self.message = message


@dataclass
class TextSearchResult:
    place_ids: list[str]
    saturated: bool  # hit the 60-result cap: the caller must subdivide the cell
    requests: int


class PlacesClient:
    def __init__(self, base_url: str, api_key: str | None, client: httpx.AsyncClient | None = None):
        self._base = base_url.rstrip("/")
        self._key = api_key
        self._client = client or httpx.AsyncClient(timeout=20)

    def _headers(self, tier: Tier | str) -> dict[str, str]:
        if not isinstance(tier, Tier) or tier not in MASKS:
            raise FieldMaskError(f"no field mask tier {tier!r}; masks come only from field_masks.MASKS")
        mask = MASKS[tier]
        if not mask or "*" in mask:
            raise FieldMaskError("wildcard or empty field masks are forbidden")
        h = {"X-Goog-FieldMask": mask, "Content-Type": "application/json"}
        if self._key:  # otherwise the egress proxy injects the key
            h["X-Goog-Api-Key"] = self._key
        return h

    async def _send(self, method: str, url: str, tier: Tier, **kw: Any) -> dict[str, Any]:
        headers = self._headers(tier)  # raises before any HTTP if the mask is missing/invalid
        r = await self._client.request(method, url, headers=headers, **kw)
        if r.status_code != 200:
            try:
                msg = r.json().get("error", {}).get("message", r.text)
            except ValueError:
                msg = r.text
            raise PlacesError(r.status_code, str(msg)[:300])
        data: dict[str, Any] = r.json()
        return data

    async def text_search_ids(
        self,
        text_query: str,
        bbox: BBox,
        *,
        included_type: str | None,
        language: str = "en",
        region: str = "AE",
    ) -> TextSearchResult:
        body: dict[str, Any] = {
            "textQuery": text_query,
            "pageSize": PAGE_SIZE,
            "languageCode": language,
            "regionCode": region,
            "locationRestriction": {
                "rectangle": {
                    "low": {"latitude": bbox.south, "longitude": bbox.west},
                    "high": {"latitude": bbox.north, "longitude": bbox.east},
                }
            },
        }
        if included_type:
            body["includedType"] = included_type
        ids: list[str] = []
        token: str | None = None
        requests = 0
        for _ in range(MAX_PAGES):
            payload = {**body, **({"pageToken": token} if token else {})}
            data = await self._send(
                "POST", f"{self._base}/places:searchText", Tier.DISCOVERY_IDS, json=payload
            )
            requests += 1
            ids.extend(p["id"] for p in data.get("places", []) if p.get("id"))
            token = data.get("nextPageToken")
            if not token:
                break
        ids = list(dict.fromkeys(ids))
        return TextSearchResult(ids, saturated=len(ids) >= MAX_PAGES * PAGE_SIZE, requests=requests)

    async def details(
        self, place_id: str, tier: Tier = Tier.DETAILS_CONTACT, *, language: str = "en"
    ) -> dict[str, Any]:
        if tier is Tier.DISCOVERY_IDS:
            raise FieldMaskError("details need a DETAILS_* tier")
        return await self._send(
            "GET", f"{self._base}/places/{place_id}", tier, params={"languageCode": language}
        )
