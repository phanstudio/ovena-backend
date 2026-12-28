from __future__ import annotations

from django.db import IntegrityError
from django.db.models import Q
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from common.views import BaseAuthenticatedAPIView
from rest_framework.response import Response

from accounts.models import Appeal, Penalty, Suspension
from accounts.serializers.penalties import (
    AppealSerializer,
    PenaltySerializer,
    SuspensionSerializer,
    UserAppealCreateSerializer,
)
from accounts.services.penalties import submit_appeal
from accounts.services.suspensions import (
    get_penalty_state,
    resolve_business_id_for_user,
)


@extend_schema(responses={200: OpenApiTypes.OBJECT})
class MyPenaltyStatusView(BaseAuthenticatedAPIView):
    """
    GET /api/accounts/penalties/me/
    Intentionally allows suspended users so they can inspect their
    active restrictions, strike history, and submit appeals.
    """
    serializer_class = PenaltySerializer

    def get(self, request):
        user = request.user
        auth = self.get_request_auth(request)
        active_profile = self.get_active_profile(request)
        business_id = (auth.get("business_id") if auth else None) or resolve_business_id_for_user(
            user, active_profile
        )

        state = get_penalty_state(
            user.id, role=active_profile, business_id=business_id, force_refresh=True
        )
        penalties = Penalty.objects.filter(user=user).order_by("-created_at")[:50]

        susp_q = Q(user=user)
        if business_id:
            susp_q |= Q(business_id=business_id, scope=Suspension.SCOPE_BUSINESS)
        suspensions = Suspension.objects.filter(susp_q).order_by("-created_at")[:50]

        return Response(
            {
                "active_profile": active_profile,
                "business_id": business_id,
                "state": state,
                "penalties": PenaltySerializer(penalties, many=True).data,
                "suspensions": SuspensionSerializer(suspensions, many=True).data,
            }
        )


class MyAppealsView(BaseAuthenticatedAPIView):
    """
    GET  /api/accounts/appeals/me/  -> List the authenticated user's appeals.
    POST /api/accounts/appeals/me/  -> Submit a new appeal against a suspension or penalty.
    Intentionally allows suspended users so they can appeal.
    """

    serializer_class = UserAppealCreateSerializer

    def get(self, request):
        appeals = Appeal.objects.filter(appellant=request.user).order_by("-submitted_at")
        return Response({"results": AppealSerializer(appeals, many=True).data})

    def post(self, request):
        vd = self.get_validated_data()

        user = request.user
        suspension = None
        penalty = None

        if vd.get("suspension_id"):
            suspension = Suspension.objects.filter(id=vd["suspension_id"]).first()
            if not suspension:
                raise NotFound("Suspension not found.")
            # Verify ownership: either user owns it or user is BusinessAdmin for that business
            is_owner = suspension.user_id == user.id
            if not is_owner and suspension.scope == Suspension.SCOPE_BUSINESS:
                ba = getattr(user, "business_admin", None)
                is_owner = bool(ba and ba.business_id == suspension.business_id)
            if not is_owner:
                raise PermissionDenied("You can only appeal your own suspension.")
            if not suspension.is_currently_active:
                return Response(
                    {"error": "This suspension is no longer active."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        if vd.get("penalty_id"):
            penalty = Penalty.objects.filter(id=vd["penalty_id"]).first()
            if not penalty:
                raise NotFound("Penalty not found.")
            if penalty.user_id != user.id:
                raise PermissionDenied("You can only appeal your own penalty.")
            if not penalty.is_effective:
                return Response(
                    {"error": "This penalty is no longer active."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        try:
            appeal = submit_appeal(
                appellant=user,
                reason=vd["reason"],
                suspension=suspension,
                penalty=penalty,
                evidence_asset_ids=vd.get("evidence_asset_ids") or None,
            )
        except IntegrityError:
            return Response(
                {"error": "An open appeal already exists for this record."},
                status=status.HTTP_409_CONFLICT,
            )

        return Response(
            {
                "detail": "Appeal submitted successfully",
                "appeal": AppealSerializer(appeal).data,
            },
            status=status.HTTP_201_CREATED,
        )
