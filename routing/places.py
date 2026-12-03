import logging
from typing import Any, Dict, List, Optional
import requests
from django.conf import settings

logger = logging.getLogger(__name__)

PLACES_AUTOCOMPLETE_URL = "https://places.googleapis.com/v1/places:autocomplete"
PLACES_DETAIL_URL_TEMPLATE = "https://places.googleapis.com/v1/places/{place_id}"
GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"

PLACE_DETAILS_FIELD_MASK = (
    "id,displayName,formattedAddress,location,addressComponents"
)
REQUEST_TIMEOUT_SECONDS = 10


class LocationConfigError(Exception):
    """Raised when Google Maps API configuration is missing."""


class LocationServiceError(Exception):
    """Raised when an upstream Google Maps / Places request fails."""

    def __init__(self, message: str, status_code: Optional[int] = None):
        super().__init__(message)
        self.status_code = status_code


def _get_api_key() -> str:
    api_key = getattr(settings, "GOOGLE_MAPS_API_KEY", "") or ""
    if not api_key:
        raise LocationConfigError("GOOGLE_MAPS_API_KEY is not configured.")
    return api_key


_ADDRESS_TYPE_MAP = {
    "street_number": "street_number",
    "route": "route",
    "sublocality_level_1": "sublocality",
    "locality": "city",
    "administrative_area_level_2": "lga",
    "administrative_area_level_1": "state",
    "country": "country",
    "postal_code": "postal_code",
}


def _parse_address_components(
    components: Optional[List[Dict[str, Any]]],
    long_key: str,
    short_key: str,
) -> Dict[str, Any]:
    """Normalize Google address components into a flat lookup."""
    parsed: Dict[str, Any] = {}
    if not components:
        return parsed

    for comp in components:
        types = comp.get("types") or []
        long_val = comp.get(long_key)
        short_val = comp.get(short_key)
        for g_type, key in _ADDRESS_TYPE_MAP.items():
            if g_type in types and key not in parsed:
                parsed[key] = long_val
                if g_type == "country" and short_val:
                    parsed["country_code"] = short_val
    return parsed


def autocomplete_places(
    input_text: str,
    session_token: Optional[str] = None,
    region_codes: Optional[List[str]] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    radius_meters: float = 50000.0,
) -> Dict[str, Any]:
    """
    Call Google Places API (New) autocomplete endpoint.
    Preserves session_token for session-based billing.
    """
    api_key = _get_api_key()

    payload: Dict[str, Any] = {"input": input_text}
    if session_token:
        payload["sessionToken"] = session_token
    if region_codes:
        payload["includedRegionCodes"] = [code.upper() for code in region_codes]
    if latitude is not None and longitude is not None:
        payload["locationBias"] = {
            "circle": {
                "center": {"latitude": latitude, "longitude": longitude},
                "radius": radius_meters,
            }
        }

    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
    }

    try:
        resp = requests.post(
            PLACES_AUTOCOMPLETE_URL,
            json=payload,
            headers=headers,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning("[location] Places autocomplete failed: %s", exc)
        raise LocationServiceError(
            "Failed to fetch place suggestions from Google.",
            status_code=status_code,
        ) from exc

    predictions: List[Dict[str, Any]] = []
    for suggestion in data.get("suggestions", []):
        place_pred = suggestion.get("placePrediction")
        if not place_pred:
            continue
        structured = place_pred.get("structuredFormat") or {}
        predictions.append(
            {
                "place_id": place_pred.get("placeId", ""),
                "description": (place_pred.get("text") or {}).get("text", ""),
                "main_text": (structured.get("mainText") or {}).get("text", ""),
                "secondary_text": (structured.get("secondaryText") or {}).get(
                    "text", ""
                ),
            }
        )

    return {
        "predictions": predictions,
        "session_token": session_token or "",
    }


def _place_details_v1(
    place_id: str, session_token: Optional[str] = None
) -> Dict[str, Any]:
    """Resolve a place_id via Google Places API (New) Place Details."""
    api_key = _get_api_key()
    url = PLACES_DETAIL_URL_TEMPLATE.format(place_id=place_id)
    headers = {
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": PLACE_DETAILS_FIELD_MASK,
    }
    params = {}
    if session_token:
        params["sessionToken"] = session_token

    try:
        resp = requests.get(
            url,
            headers=headers,
            params=params,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning("[location] Place details failed for %s: %s", place_id, exc)
        raise LocationServiceError(
            "Failed to resolve place details from Google.",
            status_code=status_code,
        ) from exc

    location = data.get("location") or {}
    lat = location.get("latitude")
    lng = location.get("longitude")
    if lat is None or lng is None:
        raise LocationServiceError(
            "Google Place Details response did not include coordinates.",
            status_code=404,
        )

    return {
        "place_id": data.get("id") or place_id,
        "formatted_address": data.get("formattedAddress", ""),
        "latitude": lat,
        "longitude": lng,
        "name": (data.get("displayName") or {}).get("text", ""),
        "address_components": _parse_address_components(
            data.get("addressComponents"), "longText", "shortText"
        ),
    }


def _geocode_request(params: Dict[str, Any]) -> Dict[str, Any]:
    """Shared helper for Google Geocoding API (forward address & reverse)."""
    api_key = _get_api_key()
    query_params = {**params, "key": api_key}

    try:
        resp = requests.get(
            GEOCODE_URL,
            params=query_params,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        logger.warning("[location] Google Geocoding API failed: %s", exc)
        raise LocationServiceError(
            "Failed to geocode location with Google.",
            status_code=status_code,
        ) from exc

    status_str = data.get("status", "")
    results = data.get("results") or []
    if status_str == "ZERO_RESULTS" or not results:
        raise LocationServiceError(
            "No matching location found.",
            status_code=404,
        )
    if status_str != "OK":
        raise LocationServiceError(
            data.get("error_message") or f"Google Geocoding error: {status_str}",
            status_code=502,
        )

    first = results[0]
    loc = (first.get("geometry") or {}).get("location") or {}
    return {
        "place_id": first.get("place_id", ""),
        "formatted_address": first.get("formatted_address", ""),
        "latitude": loc.get("lat"),
        "longitude": loc.get("lng"),
        "name": "",
        "address_components": _parse_address_components(
            first.get("address_components"), "long_name", "short_name"
        ),
    }


def geocode_place(
    place_id: Optional[str] = None,
    address: Optional[str] = None,
    session_token: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Resolve either a Places API (New) place_id (with optional session_token)
    or a free-text address into coordinates and normalized address data.
    """
    if place_id:
        return _place_details_v1(place_id=place_id, session_token=session_token)
    if address:
        return _geocode_request({"address": address})
    raise ValueError("Either place_id or address must be provided.")


def reverse_geocode(latitude: float, longitude: float) -> Dict[str, Any]:
    """Convert (latitude, longitude) coordinates into a human-readable address."""
    return _geocode_request({"latlng": f"{latitude},{longitude}"})
