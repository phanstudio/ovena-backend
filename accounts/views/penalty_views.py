from __future__ import annotations

from django.db import IntegrityError
from django.db.models import Q
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import IsAuthenticated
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
from authflow.authentication import CustomJWtAuth


class MyPenaltyStatusView(GenericAPIView):
    """
    GET /api/accounts/penalties/me/
    Intentionally omits IsNotSuspended so suspended users can inspect their
    active restrictions, strike history, and submit appeals.
    """

    authentication_classes = [CustomJWtAuth]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        auth = request.auth if (request.auth and hasattr(request.auth, "get")) else None
        active_profile = (auth.get("active_profile") if auth else None) or getattr(
            request, "active_profile", None
        )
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


class MyAppealsView(GenericAPIView):
    """
    GET  /api/accounts/appeals/me/  -> List the authenticated user's appeals.
    POST /api/accounts/appeals/me/  -> Submit a new appeal against a suspension or penalty.
    Intentionally omits IsNotSuspended so suspended users can appeal!
    """

    authentication_classes = [CustomJWtAuth]
    permission_classes = [IsAuthenticated]
    serializer_class = UserAppealCreateSerializer

    def get(self, request):
        appeals = Appeal.objects.filter(appellant=request.user).order_by("-submitted_at")
        return Response({"results": AppealSerializer(appeals, many=True).data})

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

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
