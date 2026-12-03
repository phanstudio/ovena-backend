from django.urls import path

from routing.views import (
    LocationAutocompleteView,
    LocationGeocodeView,
    LocationReverseGeocodeView,
)

urlpatterns = [
    path(
        "autocomplete/",
        LocationAutocompleteView.as_view(),
        name="customer-location-autocomplete",
    ),
    path(
        "geocode/",
        LocationGeocodeView.as_view(),
        name="customer-location-geocode",
    ),
    path(
        "reverse-geocode/",
        LocationReverseGeocodeView.as_view(),
        name="customer-location-reverse-geocode",
    ),
]
