from __future__ import annotations

from rest_framework import serializers

from accounts.models import (
    Appeal,
    BanCluster,
    IdentityBan,
    Penalty,
    Suspension,
)
from accounts.models.penalties import normalize_penalty_role


class PenaltySerializer(serializers.ModelSerializer):
    is_effective = serializers.BooleanField(read_only=True)

    class Meta:
        model = Penalty
        fields = [
            "id",
            "user",
            "role",
            "business",
            "category",
            "points",
            "reason",
            "source_type",
            "source_id",
            "is_active",
            "is_effective",
            "voided_at",
            "voided_by",
            "void_reason",
            "expires_at",
            "issued_by",
            "issuer_type",
            "created_at",
        ]
        read_only_fields = fields


class SuspensionSerializer(serializers.ModelSerializer):
    is_currently_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = Suspension
        fields = [
            "id",
            "scope",
            "user",
            "role",
            "business",
            "ban_cluster",
            "level",
            "restrictions",
            "reason",
            "trigger_type",
            "issued_by",
            "starts_at",
            "expires_at",
            "created_at",
            "lifted_at",
            "lifted_by",
            "lift_reason",
            "is_currently_active",
        ]
        read_only_fields = fields


class AppealSerializer(serializers.ModelSerializer):
    class Meta:
        model = Appeal
        fields = [
            "id",
            "appellant",
            "suspension",
            "penalty",
            "reason",
            "status",
            "void_linked_penalties",
            "submitted_at",
            "updated_at",
            "reviewed_by",
            "reviewed_at",
            "resolution_notes",
        ]
        read_only_fields = fields


class IdentityBanSerializer(serializers.ModelSerializer):
    is_currently_active = serializers.BooleanField(read_only=True)

    class Meta:
        model = IdentityBan
        fields = [
            "id",
            "cluster",
            "identifier_type",
            "reason",
            "issued_by",
            "is_active",
            "is_currently_active",
            "expires_at",
            "lifted_at",
            "lifted_by",
            "created_at",
        ]
        read_only_fields = fields


class BanClusterSerializer(serializers.ModelSerializer):
    identity_bans = IdentityBanSerializer(many=True, read_only=True)
    suspensions_count = serializers.SerializerMethodField()

    class Meta:
        model = BanCluster
        fields = [
            "id",
            "reason",
            "created_by",
            "is_active",
            "created_at",
            "lifted_at",
            "lifted_by",
            "suspensions_count",
            "identity_bans",
        ]
        read_only_fields = fields

    def get_suspensions_count(self, obj):
        return obj.suspensions.count()


# ---------------------------------------------------------------------------
# Input serializers
# ---------------------------------------------------------------------------


class UserAppealCreateSerializer(serializers.Serializer):
    suspension_id = serializers.IntegerField(required=False, allow_null=True)
    penalty_id = serializers.IntegerField(required=False, allow_null=True)
    reason = serializers.CharField(min_length=5, max_length=2000)
    evidence_asset_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list
    )

    def validate(self, attrs):
        susp_id = attrs.get("suspension_id")
        pen_id = attrs.get("penalty_id")
        if bool(susp_id) == bool(pen_id):
            raise serializers.ValidationError(
                "Provide exactly one of 'suspension_id' or 'penalty_id'."
            )
        return attrs


class AdminPenaltyCreateSerializer(serializers.Serializer):
    user_id = serializers.IntegerField()
    role = serializers.CharField(max_length=20)
    reason = serializers.CharField(min_length=3, max_length=2000)
    points = serializers.IntegerField(min_value=1, max_value=10, default=1)
    category = serializers.ChoiceField(
        choices=[c[0] for c in Penalty.CATEGORY_CHOICES],
        default=Penalty.CATEGORY_OTHER,
    )
    business_id = serializers.IntegerField(required=False, allow_null=True)
    expires_at = serializers.DateTimeField(required=False, allow_null=True)
    evidence_asset_ids = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list
    )

    def validate_role(self, value):
        return normalize_penalty_role(value)


class AdminSuspensionCreateSerializer(serializers.Serializer):
    scope = serializers.ChoiceField(
        choices=[c[0] for c in Suspension.SCOPE_CHOICES],
        default=Suspension.SCOPE_PROFILE,
    )
    level = serializers.ChoiceField(
        choices=[c[0] for c in Suspension.LEVEL_CHOICES],
        default=Suspension.LEVEL_TEMPORARY,
    )
    user_id = serializers.IntegerField(required=False, allow_null=True)
    role = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    business_id = serializers.IntegerField(required=False, allow_null=True)
    reason = serializers.CharField(min_length=3, max_length=2000)
    restrictions = serializers.ListField(
        child=serializers.CharField(max_length=40), required=False, allow_null=True, default=None
    )
    duration_days = serializers.IntegerField(min_value=1, max_value=3650, required=False, allow_null=True)
    expires_at = serializers.DateTimeField(required=False, allow_null=True)
    revoke_tokens = serializers.BooleanField(default=False)

    def validate(self, attrs):
        scope = attrs["scope"]
        if scope == Suspension.SCOPE_PROFILE:
            if not attrs.get("user_id") or not attrs.get("role"):
                raise serializers.ValidationError(
                    "Profile-scoped suspension requires both 'user_id' and 'role'."
                )
            attrs["role"] = normalize_penalty_role(attrs["role"])
        elif scope == Suspension.SCOPE_ACCOUNT:
            if not attrs.get("user_id"):
                raise serializers.ValidationError("Account-scoped suspension requires 'user_id'.")
        elif scope == Suspension.SCOPE_BUSINESS:
            if not attrs.get("business_id"):
                raise serializers.ValidationError("Business-scoped suspension requires 'business_id'.")
        return attrs


class AdminMultiAccountBanSerializer(serializers.Serializer):
    reason = serializers.CharField(min_length=3, max_length=2000)
    level = serializers.ChoiceField(
        choices=[Suspension.LEVEL_TEMPORARY, Suspension.LEVEL_PERMANENT],
        default=Suspension.LEVEL_PERMANENT,
    )
    user_ids = serializers.ListField(child=serializers.IntegerField(), required=False, default=list)
    phones = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    emails = serializers.ListField(child=serializers.EmailField(), required=False, default=list)
    bvns = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    nins = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    bank_accounts = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    device_ids = serializers.ListField(child=serializers.CharField(), required=False, default=list)
    expires_at = serializers.DateTimeField(required=False, allow_null=True)
    revoke_tokens = serializers.BooleanField(default=True)

    def validate(self, attrs):
        has_target = any(
            attrs.get(k)
            for k in ("user_ids", "phones", "emails", "bvns", "nins", "bank_accounts", "device_ids")
        )
        if not has_target:
            raise serializers.ValidationError(
                "Provide at least one target (user_ids, phones, emails, bvns, nins, bank_accounts, or device_ids)."
            )
        return attrs


class AdminAppealReviewSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(
        choices=[Appeal.STATUS_APPROVED, Appeal.STATUS_REJECTED]
    )
    notes = serializers.CharField(required=False, allow_blank=True, default="")
    void_penalties = serializers.BooleanField(default=False)
