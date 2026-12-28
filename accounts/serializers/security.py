from phonenumber_field.serializerfields import PhoneNumberField  # type: ignore
from rest_framework import serializers

from accounts.services.security_guards import validate_pin_format


class RequestChangePhoneSerializer(serializers.Serializer):
    new_phone_number = PhoneNumberField()
    password = serializers.CharField(required=False, allow_blank=True)
    current_pin = serializers.CharField(required=False, allow_blank=True)
    otp_code = serializers.CharField(required=False, allow_blank=True)


class ConfirmChangePhoneSerializer(serializers.Serializer):
    new_phone_number = PhoneNumberField()
    otp_code = serializers.CharField()


class RequestChangeEmailSerializer(serializers.Serializer):
    new_email = serializers.EmailField()
    password = serializers.CharField(required=False, allow_blank=True)
    current_pin = serializers.CharField(required=False, allow_blank=True)
    otp_code = serializers.CharField(required=False, allow_blank=True)

    def validate_new_email(self, value: str) -> str:
        return value.strip().lower()


class ConfirmChangeEmailSerializer(serializers.Serializer):
    new_email = serializers.EmailField()
    otp_code = serializers.CharField()

    def validate_new_email(self, value: str) -> str:
        return value.strip().lower()


class CustomerPinStatusSerializer(serializers.Serializer):
    has_pin = serializers.BooleanField()
    is_locked = serializers.BooleanField()
    lockout_remaining_seconds = serializers.IntegerField()
    withdrawal_cooldown_active = serializers.BooleanField()
    cooldown_remaining_seconds = serializers.IntegerField()


class CustomerSetPinSerializer(serializers.Serializer):
    pin = serializers.CharField()
    confirm_pin = serializers.CharField()

    def validate_pin(self, value: str) -> str:
        validate_pin_format(value)
        return str(value)

    def validate(self, attrs):
        if str(attrs["pin"]) != str(attrs["confirm_pin"]):
            raise serializers.ValidationError({"confirm_pin": "PINs do not match."})
        return attrs


class CustomerChangePinSerializer(serializers.Serializer):
    current_pin = serializers.CharField()
    new_pin = serializers.CharField()
    confirm_pin = serializers.CharField()

    def validate_new_pin(self, value: str) -> str:
        validate_pin_format(value)
        return str(value)

    def validate(self, attrs):
        if str(attrs["new_pin"]) != str(attrs["confirm_pin"]):
            raise serializers.ValidationError({"confirm_pin": "New PINs do not match."})
        if str(attrs["new_pin"]) == str(attrs["current_pin"]):
            raise serializers.ValidationError(
                {"new_pin": "New PIN cannot be identical to current PIN."}
            )
        return attrs


class CustomerResetPinRequestSerializer(serializers.Serializer):
    channel = serializers.ChoiceField(
        choices=["phone", "email"], required=False, default="phone"
    )


class CustomerResetPinConfirmSerializer(serializers.Serializer):
    otp_code = serializers.CharField()
    new_pin = serializers.CharField()
    confirm_pin = serializers.CharField()

    def validate_new_pin(self, value: str) -> str:
        validate_pin_format(value)
        return str(value)

    def validate(self, attrs):
        if str(attrs["new_pin"]) != str(attrs["confirm_pin"]):
            raise serializers.ValidationError({"confirm_pin": "New PINs do not match."})
        return attrs


class SetPasswordSerializer(serializers.Serializer):
    new_password = serializers.CharField(min_length=8)
    current_pin = serializers.CharField(required=False, allow_blank=True)
    otp_code = serializers.CharField(required=False, allow_blank=True)
