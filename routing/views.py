from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.response import Response

from common.customer.view import BaseCustomerAPIView
from routing.places import (
    LocationConfigError,
    LocationServiceError,
    autocomplete_places,
    geocode_place,
    reverse_geocode,
)
from routing.serializers import (
    LocationAutocompleteRequestSerializer,
    LocationAutocompleteResponseSerializer,
    LocationGeocodeRequestSerializer,
    LocationGeocodeResponseSerializer,
    LocationReverseGeocodeRequestSerializer,
)


def _handle_location_call(fn, *args, **kwargs):
    """Execute a location service call and map errors to HTTP responses."""
    try:
        result = fn(*args, **kwargs)
    except LocationConfigError as exc:
        return Response(
            {"detail": str(exc)},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    except LocationServiceError as exc:
        http_status = (
            status.HTTP_404_NOT_FOUND
            if exc.status_code == 404
            else status.HTTP_502_BAD_GATEWAY
        )
        return Response({"detail": str(exc)}, status=http_status)
    return Response(result, status=status.HTTP_200_OK)


class LocationAutocompleteView(BaseCustomerAPIView):
    serializer_class = LocationAutocompleteRequestSerializer

    @extend_schema(
        request=LocationAutocompleteRequestSerializer,
        responses={200: LocationAutocompleteResponseSerializer},
        tags=["Customer Location"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return _handle_location_call(
            autocomplete_places,
            input_text=data["input"],
            session_token=data.get("session_token"),
            region_codes=data.get("region_codes"),
            latitude=data.get("latitude"),
            longitude=data.get("longitude"),
            radius_meters=data.get("radius_meters", 50000.0),
        )


class LocationGeocodeView(BaseCustomerAPIView):
    serializer_class = LocationGeocodeRequestSerializer

    @extend_schema(
        request=LocationGeocodeRequestSerializer,
        responses={200: LocationGeocodeResponseSerializer},
        tags=["Customer Location"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return _handle_location_call(
            geocode_place,
            place_id=data.get("place_id"),
            address=data.get("address"),
            session_token=data.get("session_token"),
        )


class LocationReverseGeocodeView(BaseCustomerAPIView):
    serializer_class = LocationReverseGeocodeRequestSerializer

    @extend_schema(
        request=LocationReverseGeocodeRequestSerializer,
        responses={200: LocationGeocodeResponseSerializer},
        tags=["Customer Location"],
    )
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return _handle_location_call(
            reverse_geocode,
            latitude=data["latitude"],
            longitude=data["longitude"],
        )
