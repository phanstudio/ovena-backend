from rest_framework import serializers


class LocationAutocompleteRequestSerializer(serializers.Serializer):
    input = serializers.CharField(
        required=True,
        allow_blank=False,
        trim_whitespace=True,
        help_text="Search text for Google Places autocomplete.",
    )
    session_token = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Client-generated UUID/token for Places API (New) session billing.",
    )
    region_codes = serializers.ListField(
        child=serializers.CharField(min_length=2, max_length=2),
        required=False,
        help_text="Optional list of 2-letter CLDR region codes (e.g. ['NG']).",
    )
    latitude = serializers.FloatField(
        required=False, min_value=-90.0, max_value=90.0
    )
    longitude = serializers.FloatField(
        required=False, min_value=-180.0, max_value=180.0
    )
    radius_meters = serializers.FloatField(
        required=False, min_value=1.0, max_value=50000.0, default=50000.0
    )

    def validate(self, attrs):
        has_lat = "latitude" in attrs
        has_lng = "longitude" in attrs
        if has_lat != has_lng:
            raise serializers.ValidationError(
                "Both latitude and longitude must be provided together for location bias."
            )
        return attrs


class LocationPredictionSerializer(serializers.Serializer):
    place_id = serializers.CharField()
    description = serializers.CharField()
    main_text = serializers.CharField(allow_blank=True)
    secondary_text = serializers.CharField(allow_blank=True)


class LocationAutocompleteResponseSerializer(serializers.Serializer):
    predictions = LocationPredictionSerializer(many=True)
    session_token = serializers.CharField(allow_blank=True)


class LocationGeocodeRequestSerializer(serializers.Serializer):
    place_id = serializers.CharField(
        required=False,
        allow_blank=False,
        help_text="Google Place ID from autocomplete suggestions.",
    )
    address = serializers.CharField(
        required=False,
        allow_blank=False,
        help_text="Free-text address to geocode when place_id is not provided.",
    )
    session_token = serializers.CharField(
        required=False,
        allow_blank=True,
        help_text="Autocomplete session token to close the Places API (New) session.",
    )

    def validate(self, attrs):
        if not attrs.get("place_id") and not attrs.get("address"):
            raise serializers.ValidationError(
                "Either 'place_id' or 'address' must be provided."
            )
        return attrs


class LocationReverseGeocodeRequestSerializer(serializers.Serializer):
    latitude = serializers.FloatField(
        required=True, min_value=-90.0, max_value=90.0
    )
    longitude = serializers.FloatField(
        required=True, min_value=-180.0, max_value=180.0
    )


class LocationGeocodeResponseSerializer(serializers.Serializer):
    place_id = serializers.CharField(allow_blank=True)
    formatted_address = serializers.CharField(allow_blank=True)
    latitude = serializers.FloatField()
    longitude = serializers.FloatField()
    name = serializers.CharField(allow_blank=True, required=False)
    address_components = serializers.DictField(
        child=serializers.CharField(allow_blank=True), required=False
    )
