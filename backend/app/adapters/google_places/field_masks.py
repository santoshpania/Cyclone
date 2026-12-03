"""The ONLY place Places field masks are defined (CLAUDE.md cost guardrails). Never use "*".
Tier names map to billing SKUs in config/pricing.yaml; verify the SKU table when editing."""

from __future__ import annotations

from enum import StrEnum


class Tier(StrEnum):
    DISCOVERY_IDS = "DISCOVERY_IDS"  # Text Search, IDs only (lowest-cost tier)
    DETAILS_BASIC = "DETAILS_BASIC"
    DETAILS_CONTACT = "DETAILS_CONTACT"  # phone / website / rating (highest-cost tier we use)


MASKS: dict[Tier, str] = {
    Tier.DISCOVERY_IDS: "places.id,nextPageToken",
    Tier.DETAILS_BASIC: "id,displayName,formattedAddress,location,types,primaryType,businessStatus,googleMapsUri",
    Tier.DETAILS_CONTACT: (
        "id,displayName,formattedAddress,location,types,primaryType,businessStatus,googleMapsUri,"
        "rating,userRatingCount,nationalPhoneNumber,internationalPhoneNumber,websiteUri"
    ),
}

SKU: dict[Tier, str] = {
    Tier.DISCOVERY_IDS: "text_search_ids_only",
    Tier.DETAILS_BASIC: "place_details_basic",
    Tier.DETAILS_CONTACT: "place_details_contact",
}
