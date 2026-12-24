from __future__ import annotations

from rest_framework import serializers, status
from rest_framework.response import Response

from admin_api.models import AppAdmin
from payments.integrations.config import (
    SUPPORTED_PROVIDERS,
    get_payment_gateway_config,
    set_active_providers,
)
from .base import BaseAppAdminAPIView, _AppAdminRoleGuardMixin


class AdminPaymentGatewayConfigUpdateSerializer(serializers.Serializer):
    checkout_provider = serializers.ChoiceField(
        choices=list(SUPPORTED_PROVIDERS),
        required=False,
        allow_null=True,
    )
    payout_provider = serializers.ChoiceField(
        choices=list(SUPPORTED_PROVIDERS),
        required=False,
        allow_null=True,
    )


class AdminPaymentGatewayConfigView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    GET /api/admin/payments/gateways/
      Inspect all configured payment gateways, live/test/unconfigured mode,
      key-mode mismatch warnings, masked key previews, and active routing.

    PATCH /api/admin/payments/gateways/
      Switch default checkout_provider and/or active payout_provider at runtime
      (stored in PlatformConfig). Only allows switching to configured providers.
    """

    read_roles = {
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.OWNER,
        AppAdmin.Role.OPERATIONS,
    }
    write_roles = {
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OWNER,
    }
    serializer_class = AdminPaymentGatewayConfigUpdateSerializer

    def get(self, request):
        self._require_app_admin_roles(request, self.read_roles)
        return Response(get_payment_gateway_config(include_admin_details=True))

    def patch(self, request):
        self._require_app_admin_roles(request, self.write_roles)
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        checkout_provider = vd.get("checkout_provider")
        payout_provider = vd.get("payout_provider")
        if checkout_provider is None and payout_provider is None:
            return Response(
                {"error": "Provide at least one of 'checkout_provider' or 'payout_provider'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            updated = set_active_providers(
                checkout_provider=checkout_provider,
                payout_provider=payout_provider,
            )
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response(
            {
                "detail": "Payment gateway routing updated.",
                "updated": updated,
                "config": get_payment_gateway_config(include_admin_details=True),
            }
        )
