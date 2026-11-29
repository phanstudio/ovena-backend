from rest_framework import serializers


class CampaignPerformanceQuerySerializer(serializers.Serializer):
    period = serializers.CharField(required=False, default="all")
    from_date = serializers.DateField(required=False)
    to_date = serializers.DateField(required=False)
    status = serializers.ChoiceField(
        choices=["active", "inactive", "scheduled", "expired", "exhausted"],
        required=False,
    )
    scope = serializers.ChoiceField(choices=["global", "business"], required=False)
    is_reward = serializers.BooleanField(required=False, allow_null=True, default=None)
    business_id = serializers.IntegerField(required=False, min_value=1)


class CouponUsageQuerySerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=["active", "inactive", "scheduled", "expired", "exhausted"],
        required=False,
    )
    scope = serializers.ChoiceField(choices=["global", "business"], required=False)
    is_reward = serializers.BooleanField(required=False, allow_null=True, default=None)
    business_id = serializers.IntegerField(required=False, min_value=1)


class ReferralLeaderboardQuerySerializer(serializers.Serializer):
    period = serializers.CharField(required=False, default="all")
    from_date = serializers.DateField(required=False)
    to_date = serializers.DateField(required=False)
    role = serializers.ChoiceField(choices=["customer", "driver"], required=False)
