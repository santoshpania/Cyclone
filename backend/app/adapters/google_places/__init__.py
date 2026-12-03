from __future__ import annotations

from app.adapters.google_places.client import PlacesClient
from app.settings import get_settings

_override: PlacesClient | None = None


def set_places_client(client: PlacesClient | None) -> None:
    """Test hook."""
    global _override
    _override = client


def get_places_client() -> PlacesClient:
    if _override is not None:
        return _override
    s = get_settings()
    key = s.google_places_api_key.get_secret_value() if s.google_places_api_key else None
    return PlacesClient(s.places_base_url, key)
