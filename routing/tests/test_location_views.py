from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import requests
from django.test import SimpleTestCase, override_settings
from django.urls import resolve, reverse
from rest_framework.test import APIRequestFactory, force_authenticate

from routing.views import (
    LocationAutocompleteView,
    LocationGeocodeView,
    LocationReverseGeocodeView,
)


def _auth_user():
    return SimpleNamespace(is_authenticated=True, active_profile="customer")


def _auth_token():
    return {"active_profile": "customer"}


@override_settings(GOOGLE_MAPS_API_KEY="test-google-key")
class CustomerLocationViewsTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()

    def test_url_resolution_with_and_without_trailing_slash(self):
        self.assertEqual(
            reverse("customer-location-autocomplete"),
            "/api/customer/location/autocomplete/",
        )
        self.assertEqual(
            reverse("customer-location-geocode"),
            "/api/customer/location/geocode/",
        )
        self.assertEqual(
            reverse("customer-location-reverse-geocode"),
            "/api/customer/location/reverse-geocode/",
        )
        self.assertEqual(
            resolve("/api/customer/location/autocomplete").func.view_class,
            LocationAutocompleteView,
        )
        self.assertEqual(
            resolve("/api/customer/location/geocode").func.view_class,
            LocationGeocodeView,
        )
        self.assertEqual(
            resolve("/api/customer/location/reverse-geocode").func.view_class,
            LocationReverseGeocodeView,
        )

    def test_unauthenticated_request_is_rejected(self):
        request = self.factory.post(
            "/api/customer/location/autocomplete/",
            {"input": "Victoria Island"},
            format="json",
        )
        response = LocationAutocompleteView.as_view()(request)
        self.assertEqual(response.status_code, 401)

    @patch("routing.places.requests.post")
    def test_autocomplete_uses_places_new_and_session_token(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "suggestions": [
                {
                    "placePrediction": {
                        "placeId": "ChIJ123",
                        "text": {"text": "Victoria Island, Lagos, Nigeria"},
                        "structuredFormat": {
                            "mainText": {"text": "Victoria Island"},
                            "secondaryText": {"text": "Lagos, Nigeria"},
                        },
                    }
                }
            ]
        }
        mock_resp.raise_for_status.return_value = None
        mock_post.return_value = mock_resp

        request = self.factory.post(
            "/api/customer/location/autocomplete/",
            {
                "input": "Victoria Island",
                "session_token": "sess-abc-123",
                "region_codes": ["ng"],
            },
            format="json",
        )
        force_authenticate(request, user=_auth_user(), token=_auth_token())
        response = LocationAutocompleteView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data,
            {
                "predictions": [
                    {
                        "place_id": "ChIJ123",
                        "description": "Victoria Island, Lagos, Nigeria",
                        "main_text": "Victoria Island",
                        "secondary_text": "Lagos, Nigeria",
                    }
                ],
                "session_token": "sess-abc-123",
            },
        )
        mock_post.assert_called_once()
        _, kwargs = mock_post.call_args
        self.assertEqual(kwargs["headers"]["X-Goog-Api-Key"], "test-google-key")
        self.assertEqual(kwargs["json"]["input"], "Victoria Island")
        self.assertEqual(kwargs["json"]["sessionToken"], "sess-abc-123")
        self.assertEqual(kwargs["json"]["includedRegionCodes"], ["NG"])

    @patch("routing.places.requests.get")
    def test_geocode_with_place_id_uses_places_new_and_session_token(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "id": "ChIJ123",
            "displayName": {"text": "Victoria Island"},
            "formattedAddress": "Victoria Island, Lagos, Nigeria",
            "location": {"latitude": 6.4281, "longitude": 3.4219},
            "addressComponents": [
                {
                    "longText": "Lagos",
                    "shortText": "LA",
                    "types": ["administrative_area_level_1"],
                },
                {
                    "longText": "Nigeria",
                    "shortText": "NG",
                    "types": ["country"],
                },
            ],
        }
        mock_resp.raise_for_status.return_value = None
        mock_get.return_value = mock_resp

        request = self.factory.post(
            "/api/customer/location/geocode/",
            {"place_id": "ChIJ123", "session_token": "sess-abc-123"},
            format="json",
        )
        force_authenticate(request, user=_auth_user(), token=_auth_token())
        response = LocationGeocodeView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["place_id"], "ChIJ123")
        self.assertEqual(response.data["latitude"], 6.4281)
        self.assertEqual(response.data["longitude"], 3.4219)
        self.assertEqual(response.data["address_components"]["country_code"], "NG")

        called_url, kwargs = mock_get.call_args[0][0], mock_get.call_args[1]
        self.assertEqual(called_url, "https://places.googleapis.com/v1/places/ChIJ123")
        self.assertEqual(kwargs["headers"]["X-Goog-Api-Key"], "test-google-key")
        self.assertIn("location", kwargs["headers"]["X-Goog-FieldMask"])
        self.assertEqual(kwargs["params"], {"sessionToken": "sess-abc-123"})

    @patch("routing.places.requests.get")
    def test_geocode_with_address_falls_back_to_geocoding_api(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "OK",
            "results": [
                {
                    "place_id": "ChIJaddr",
                    "formatted_address": "14 Adeola Odeku St, Victoria Island, Lagos",
                    "geometry": {"location": {"lat": 6.429, "lng": 3.422}},
                    "address_components": [],
                }
            ],
        }
        mock_resp.raise_for_status.return_value = None
        mock_get.return_value = mock_resp

        request = self.factory.post(
            "/api/customer/location/geocode/",
            {"address": "14 Adeola Odeku St, Lagos"},
            format="json",
        )
        force_authenticate(request, user=_auth_user(), token=_auth_token())
        response = LocationGeocodeView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["latitude"], 6.429)
        self.assertEqual(response.data["longitude"], 3.422)

    def test_geocode_requires_place_id_or_address(self):
        request = self.factory.post(
            "/api/customer/location/geocode/", {}, format="json"
        )
        force_authenticate(request, user=_auth_user(), token=_auth_token())
        response = LocationGeocodeView.as_view()(request)
        self.assertEqual(response.status_code, 400)

    @patch("routing.places.requests.get")
    def test_reverse_geocode_returns_formatted_address(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.json.return_value = {
            "status": "OK",
            "results": [
                {
                    "place_id": "ChIJrev",
                    "formatted_address": "Lekki Phase 1, Lagos, Nigeria",
                    "geometry": {"location": {"lat": 6.4474, "lng": 3.4723}},
                    "address_components": [
                        {
                            "long_name": "Nigeria",
                            "short_name": "NG",
                            "types": ["country"],
                        }
                    ],
                }
            ],
        }
        mock_resp.raise_for_status.return_value = None
        mock_get.return_value = mock_resp

        request = self.factory.post(
            "/api/customer/location/reverse-geocode/",
            {"latitude": 6.4474, "longitude": 3.4723},
            format="json",
        )
        force_authenticate(request, user=_auth_user(), token=_auth_token())
        response = LocationReverseGeocodeView.as_view()(request)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["formatted_address"], "Lekki Phase 1, Lagos, Nigeria"
        )
        self.assertEqual(response.data["address_components"]["country_code"], "NG")

    def test_reverse_geocode_validates_coordinates(self):
        request = self.factory.post(
            "/api/customer/location/reverse-geocode/",
            {"latitude": 120.0, "longitude": 3.47},
            format="json",
        )
        force_authenticate(request, user=_auth_user(), token=_auth_token())
        response = LocationReverseGeocodeView.as_view()(request)
        self.assertEqual(response.status_code, 400)

    @override_settings(GOOGLE_MAPS_API_KEY="")
    def test_missing_api_key_returns_503(self):
        request = self.factory.post(
            "/api/customer/location/autocomplete/",
            {"input": "Lagos"},
            format="json",
        )
        force_authenticate(request, user=_auth_user(), token=_auth_token())
        response = LocationAutocompleteView.as_view()(request)
        self.assertEqual(response.status_code, 503)

    @patch("routing.places.requests.post", side_effect=requests.Timeout("timed out"))
    def test_upstream_timeout_returns_502(self, _mock_post):
        request = self.factory.post(
            "/api/customer/location/autocomplete/",
            {"input": "Lagos"},
            format="json",
        )
        force_authenticate(request, user=_auth_user(), token=_auth_token())
        response = LocationAutocompleteView.as_view()(request)
        self.assertEqual(response.status_code, 502)
