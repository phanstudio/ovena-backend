from rest_framework import serializers


class EmptySerializer(serializers.Serializer):
    """Placeholder serializer for GenericAPIViews with no request body."""


class DetailResponseSerializer(serializers.Serializer):
    """Standard single-message response serializer."""

    detail = serializers.CharField()
