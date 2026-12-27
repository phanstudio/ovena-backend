from typing import Any
from rest_framework import serializers
from phonenumber_field.serializerfields import PhoneNumberField
from accounts.models import User
from admin_api.models import AppAdmin
from django.db import transaction
from accounts.models import Business, BusinessPinResetRequest, DriverProfile
from accounts.models.driver import DriverDocument, DriverVerification
from payments.models import Withdrawal
from accounts.serializers import InS


class AdminLoginResponseSerializer(serializers.Serializer):
    message = serializers.CharField()
    refresh = serializers.CharField()
    access = serializers.CharField()


# Backward-compatible alias (kept out of schema collision by distinct class name)
LoginResponseSerializer = AdminLoginResponseSerializer


class AppAdminLoginSerializer(InS.LoginSerializer):
    ...

class DriverDashboardSerializer(serializers.Serializer):
    profile = serializers.DictField()
    wallet = serializers.DictField()
    active_order = serializers.DictField(allow_null=True)
    unread_notifications = serializers.IntegerField()
    open_tickets = serializers.IntegerField()

class UserSerializer(serializers.ModelSerializer):
    phone_number = PhoneNumberField()

    class Meta:
        model = User
        fields = ["id", "email", "phone_number"]

class DriverUserSerializer(UserSerializer):
    class Meta(UserSerializer.Meta):
        fields = UserSerializer.Meta.fields + ["is_active", "is_approved"]
    
class AppAdminProfileSerializer(serializers.ModelSerializer):

    class Meta:
        model = AppAdmin
        fields = ["id", "role", "name"]


class AdminUserProfileResponseSerializer(serializers.Serializer):
    user = UserSerializer()
    profile = AppAdminProfileSerializer()

class UpdateAppAdminSerializer(serializers.Serializer):
    name = serializers.CharField(required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)
    phone_number = PhoneNumberField(required=False, allow_blank=True)

    # app admin
    # device_name = serializers.FloatField(required=False)

    def validate(self, data):
        user = self.context["user"]

        if not hasattr(user, "app_admin"):
            raise serializers.ValidationError(
                "App Admin does not exist."
            )

        if data.get("email"):
            if User.objects.exclude(id=user.id).filter(email=data["email"]).exists():
                raise serializers.ValidationError(
                    {"email": "This email is already in use."}
                )

        if data.get("phone_number"):
            if User.objects.exclude(id=user.id).filter(
                phone_number=data["phone_number"]
            ).exists():
                raise serializers.ValidationError(
                    {"phone_number": "This phone number is already in use."}
                )

        return data

    @transaction.atomic
    def update(self, instance, validated_data):
        user = self.context["user"]

        # ─── USER UPDATES ─────────────────────
        user_fields = []

        # if validated_data.get("name"):
        #     user.name = validated_data["name"]
        #     user_fields.append("name")

        if validated_data.get("email"):
            user.email = validated_data["email"]
            user_fields.append("email")

        if validated_data.get("phone_number"):
            user.phone_number = validated_data["phone_number"]
            user_fields.append("phone_number")

        if user_fields:
            user.save(update_fields=user_fields)

        # ─── PROFILE UPDATES ──────────────────
        profile_updates = {}

        # if validated_data.get("device_name"): # we have to add device name if we want to
        #     profile_updates["name"] = validated_data["device_name"]
        if validated_data.get("name"):
            profile_updates["name"] = validated_data["name"]

        if profile_updates:
            for field, value in profile_updates.items():
                setattr(instance, field, value)
            instance.save(update_fields=list(profile_updates.keys()))

        return instance


class AdminUserListSerializer(serializers.ModelSerializer):
    phone_number = PhoneNumberField()
    roles = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ["id", "email", "phone_number", "is_active", "is_staff", "roles"]

    def get_roles(self, obj) -> list[str]:
        # Uses the derived roles system (profiles + legacy fallback).
        try:
            return sorted(list(obj.derived_roles))
        except Exception:
            return []


class AdminDriverListSerializer(serializers.ModelSerializer):
    user = DriverUserSerializer(read_only=True)
    phone_number = PhoneNumberField(source="user.phone_number", read_only=True)
    email = serializers.EmailField(source="user.email", read_only=True)
    latest_onboarding_status = serializers.CharField(read_only=True, allow_blank=True, default="")
    latest_onboarding_submitted_at = serializers.DateTimeField(read_only=True, allow_null=True, default=None)
    pending_documents_count = serializers.IntegerField(read_only=True, default=0)
    pending_onboarding_submissions_count = serializers.IntegerField(read_only=True, default=0)
    drivers_license = serializers.SerializerMethodField()
    drivers_license_expiry = serializers.SerializerMethodField()
    is_drivers_license_expired = serializers.SerializerMethodField()

    class Meta:
        model = DriverProfile
        fields = [
            "id",
            "user",
            "phone_number",
            "email",
            "first_name",
            "last_name",
            "gender",
            "is_online",
            "is_available",
            "last_location_update",
            "vehicle_make",
            "vehicle_type",
            "vehicle_number",
            "total_deliveries",
            "avg_rating",
            "created_at",
            "latest_onboarding_status",
            "latest_onboarding_submitted_at",
            "pending_documents_count",
            "pending_onboarding_submissions_count",
            "drivers_license",
            "drivers_license_expiry",
            "is_drivers_license_expired",
        ]

    def _get_creds(self, obj):
        try:
            return obj.driver_creds
        except Exception:
            return None

    def get_drivers_license(self, obj) -> str:
        creds = self._get_creds(obj)
        return creds.drivers_license if creds else ""

    def get_drivers_license_expiry(self, obj) -> str | None:
        creds = self._get_creds(obj)
        if creds and creds.drivers_license_expiry:
            return creds.drivers_license_expiry.isoformat()
        return None

    def get_is_drivers_license_expired(self, obj) -> bool | None:
        creds = self._get_creds(obj)
        return creds.is_drivers_license_expired if creds else None


class AdminDriverDetailSerializer(AdminDriverListSerializer):
    current_order_id = serializers.IntegerField(source="current_order.id", read_only=True, allow_null=True)
    rating_count = serializers.IntegerField(read_only=True)
    residential_address = serializers.CharField(read_only=True)
    next_of_kin = serializers.SerializerMethodField()
    drivers_license_verification = serializers.SerializerMethodField()

    class Meta(AdminDriverListSerializer.Meta):
        fields = AdminDriverListSerializer.Meta.fields + [
            "rating_count",
            "residential_address",
            "current_order_id",
            "next_of_kin",
            "drivers_license_verification",
        ]

    def get_next_of_kin(self, obj) -> dict[str, Any] | None:
        creds = self._get_creds(obj)
        if not creds:
            return None
        return {
            "name": creds.next_of_kin_name,
            "phone_number": creds.next_of_kin_phone,
        }

    def get_drivers_license_verification(self, obj) -> dict[str, Any] | None:
        ver = next(
            (
                v
                for v in obj.verifications.all()
                if v.verification_type == DriverVerification.TYPE_DRIVERS_LICENSE
            ),
            None,
        )
        if not ver:
            return None
        return {
            "status": ver.status,
            "provider_name": ver.provider_name,
            "completed_at": ver.completed_at,
        }


class AdminDriverContactSerializer(serializers.Serializer):
    channel = serializers.ChoiceField(choices=["push", "sms", "email", "all"], default="push")
    title = serializers.CharField(
        max_length=160,
        required=False,
        allow_blank=True,
        default="Message from Ovena Admin",
    )
    message = serializers.CharField(allow_blank=False)
    payload_json = serializers.JSONField(required=False, default=dict)


class AdminBusinessListSerializer(serializers.ModelSerializer):
    admin_user = serializers.SerializerMethodField()
    branches_count = serializers.IntegerField(read_only=True)

    class Meta:
        model = Business
        fields = [
            "id",
            "business_name",
            "business_type",
            "country",
            "business_address",
            "email",
            "phone_number",
            "onboarding_complete",
            "created_at",
            "branches_count",
            "admin_user",
        ]

    def get_admin_user(self, obj) -> dict[str, Any] | None:
        try:
            admin = obj.admin
        except Exception:
            return None
        if not admin or not getattr(admin, "user", None):
            return None
        return UserSerializer(admin.user).data


class AdminBusinessUpdateSerializer(serializers.Serializer):
    onboarding_complete = serializers.BooleanField(required=False)


class AdminBusinessPinResetListSerializer(serializers.ModelSerializer):
    business_name = serializers.CharField(source="business.business_name", read_only=True)
    business_admin_email = serializers.EmailField(source="business_admin.user.email", read_only=True)
    admin_message = serializers.SerializerMethodField()

    class Meta:
        model = BusinessPinResetRequest
        fields = [
            "id",
            "business_id",
            "business_name",
            "business_admin_id",
            "business_admin_email",
            "contact_phone",
            "status",
            "reason",
            "contact_confirmed",
            "reviewer_note",
            "reviewed_by_id",
            "reviewed_at",
            "expires_at",
            "completed_at",
            "created_at",
            "admin_message",
        ]

    def get_admin_message(self, obj) -> str:
        phone = obj.contact_phone or "their registered phone number"
        return (
            f"Contact the business admin at {phone} first to verify this PIN reset request "
            f"before approving."
        )


class AdminBusinessPinResetReviewSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=["approved", "rejected"])
    contact_confirmed = serializers.BooleanField(required=False, default=False)
    reviewer_note = serializers.CharField(required=False, allow_blank=True, default="")
    freeze_withdrawals = serializers.BooleanField(required=False, default=False)
    revoke_tokens = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        if attrs["decision"] == "approved" and not attrs.get("contact_confirmed"):
            raise serializers.ValidationError(
                {
                    "contact_confirmed": (
                        "You must confirm that you contacted the business admin on their "
                        "registered phone number before approving."
                    )
                }
            )
        return attrs


class AdminBusinessWithdrawalFreezeSerializer(serializers.Serializer):
    reason = serializers.CharField(allow_blank=False)
    duration_days = serializers.IntegerField(required=False, min_value=1, allow_null=True)
    expires_at = serializers.DateTimeField(required=False, allow_null=True)
    revoke_tokens = serializers.BooleanField(required=False, default=False)


class AdminBusinessWithdrawalUnfreezeSerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, allow_blank=True, default="")


class AdminWithdrawalSerializer(serializers.ModelSerializer):
    user = UserSerializer(read_only=True)
    amount_ngn = serializers.SerializerMethodField()
    ledger_role = serializers.SerializerMethodField()

    class Meta:
        model = Withdrawal
        fields = [
            "id",
            "user",
            "amount",
            "amount_ngn",
            "status",
            "strategy",
            "provider",
            "idempotency_key",
            "batch_date",
            "retry_count",
            "max_retries",
            "paystack_transfer_code",
            "paystack_transfer_ref",
            "paystack_recipient_code",
            "provider_transfer_code",
            "provider_transfer_ref",
            "ledger_role",
            "failure_reason",
            "requested_at",
            "processed_at",
            "completed_at",
        ]

    def get_amount_ngn(self, obj) -> float | None:
        try:
            return obj.amount / 100
        except Exception:
            return None

    def get_ledger_role(self, obj) -> str:
        try:
            if obj.ledger_entry_id and obj.ledger_entry:
                return obj.ledger_entry.role
        except Exception:
            pass
        return ""


class AdminWithdrawalMarkFailedSerializer(serializers.Serializer):
    reason = serializers.CharField()


class AdminSendNotificationSerializer(serializers.Serializer):
    AUDIENCE_CHOICES = (
        "all",
        "customers",
        "drivers",
        "businesses",
        "business_admins",
        "business_staff",
        "admins",
    )

    # Target selection: single user_id, multiple user_ids, single audience, or list of audiences.
    user_id = serializers.IntegerField(required=False)
    user_ids = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        allow_empty=False,
    )
    audience = serializers.ChoiceField(
        choices=AUDIENCE_CHOICES,
        required=False,
    )
    audiences = serializers.ListField(
        child=serializers.ChoiceField(choices=AUDIENCE_CHOICES),
        required=False,
        allow_empty=False,
    )

    notification_type = serializers.CharField(required=False, allow_blank=True, default="system")
    title = serializers.CharField(max_length=160)
    body = serializers.CharField()
    payload_json = serializers.JSONField(required=False)
    push = serializers.BooleanField(required=False, default=True)

    def validate(self, attrs):
        has_single_user = bool(attrs.get("user_id"))
        has_multi_target = bool(
            attrs.get("user_ids") or attrs.get("audience") or attrs.get("audiences")
        )

        if not has_single_user and not has_multi_target:
            raise serializers.ValidationError(
                "Provide at least one target: user_id, user_ids, audience, or audiences."
            )
        if has_single_user and has_multi_target:
            raise serializers.ValidationError(
                "Provide only one of user_id or bulk target (audience, audiences, user_ids)."
            )

        combined_audiences = []
        if attrs.get("audience"):
            combined_audiences.append(attrs["audience"])
        if attrs.get("audiences"):
            for aud in attrs["audiences"]:
                if aud not in combined_audiences:
                    combined_audiences.append(aud)
        attrs["resolved_audiences"] = combined_audiences
        return attrs


class AdminUserStatusSerializer(serializers.Serializer):
    is_active = serializers.BooleanField()
    reason = serializers.CharField(required=False, allow_blank=True)


class AdminUserPasswordResetSerializer(serializers.Serializer):
    new_password = serializers.CharField(required=False, allow_blank=True, min_length=6)
    profile_type = serializers.CharField(required=False, allow_blank=True, default="")


class AdminCustomerWalletCreditSerializer(serializers.Serializer):
    amount_ngn = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=1)
    reason = serializers.CharField()
    notes = serializers.CharField(required=False, allow_blank=True)


class AdminDriverStatusSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["approve", "suspend", "block", "activate"])
    reason = serializers.CharField(required=False, allow_blank=True)


class AdminDriverDocumentSerializer(serializers.ModelSerializer):
    driver_id = serializers.IntegerField(read_only=True)
    doc_type_display = serializers.CharField(source="get_doc_type_display", read_only=True)
    file_url = serializers.SerializerMethodField()

    class Meta:
        model = DriverDocument
        fields = [
            "id",
            "driver_id",
            "doc_type",
            "doc_type_display",
            "file",
            "file_url",
            "status",
            "reviewer_note",
            "uploaded_at",
            "reviewed_at",
        ]
        read_only_fields = fields

    def get_file_url(self, obj) -> str | None:
        if not obj.file or not getattr(obj.file, "name", None):
            return None
        from image.services import S3StorageService

        try:
            full_key = S3StorageService.build_full_key(obj.file.name, "private")
            url = S3StorageService.generate_presigned_get_url(
                full_key, storage_alias="private"
            )
            if not url:
                url = obj.file.url
        except ValueError:
            return None
        if url.startswith(("http://", "https://")):
            return url
        request = self.context.get("request")
        if request is not None:
            return request.build_absolute_uri(url)
        return url


class AdminDriverDocumentReviewSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=["approved", "rejected"])
    rejection_reason = serializers.CharField(required=False, allow_blank=True)
    reviewer_note = serializers.CharField(required=False, allow_blank=True)


class AdminBusinessStatusSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["approve", "suspend", "activate", "feature", "unfeature", "hide", "unhide"])
    reason = serializers.CharField(required=False, allow_blank=True)


class AdminBusinessCommissionSerializer(serializers.Serializer):
    commission_rate = serializers.DecimalField(max_digits=5, decimal_places=2, min_value=0, max_value=100)


class AdminSystemSettingsSerializer(serializers.Serializer):
    service_fee_percent = serializers.FloatField(required=False, min_value=0, max_value=100)
    delivery_base_fee_ngn = serializers.DecimalField(required=False, max_digits=10, decimal_places=2, min_value=0)
    restaurant_commission_percent = serializers.FloatField(required=False, min_value=0, max_value=100)
    referral_reward_ngn = serializers.DecimalField(required=False, max_digits=10, decimal_places=2, min_value=0)
    minimum_order_ngn = serializers.DecimalField(required=False, max_digits=10, decimal_places=2, min_value=0)
    delivery_radius_km = serializers.FloatField(required=False, min_value=1)
    maintenance_mode = serializers.BooleanField(required=False)

