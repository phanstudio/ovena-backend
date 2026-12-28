from django.db.models import Count, Q, OuterRef, Subquery
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.generics import ListAPIView
from rest_framework.response import Response
from rest_framework.exceptions import NotFound
from common.serializers import EmptySerializer

from accounts.models import User, DriverProfile
from accounts.models.driver import DriverOnboardingSubmission, DriverDocument
from admin_api.models import AppAdmin
from admin_api.serializers import (
    AdminDriverListSerializer,
    AdminDriverDetailSerializer,
    AdminDriverContactSerializer,
    AdminDriverStatusSerializer,
    AdminDriverDocumentSerializer,
    AdminDriverDocumentReviewSerializer,
)
from admin_api.services import contact_driver, search_drivers_queryset
from common.pagination import StandardResultsSetPagination
from .base import BaseAppAdminAPIView, _AppAdminRoleGuardMixin


def _annotated_drivers_queryset(*select_related_fields: str):
    latest = DriverOnboardingSubmission.objects.filter(
        driver=OuterRef("pk")
    ).order_by("-created_at")
    return (
        DriverProfile.objects.select_related(*select_related_fields)
        .annotate(
            pending_documents_count=Count(
                "documents",
                filter=Q(documents__status=DriverDocument.STATUS_PENDING),
                distinct=True,
            ),
            pending_onboarding_submissions_count=Count(
                "onboarding_submissions",
                filter=Q(
                    onboarding_submissions__status=DriverOnboardingSubmission.STATUS_SUBMITTED
                ),
                distinct=True,
            ),
            latest_onboarding_status=Subquery(latest.values("status")[:1]),
            latest_onboarding_submitted_at=Subquery(
                latest.values("submitted_at")[:1]
            ),
        )
    )


class AdminDriverOnboardingReviewSerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=[
            DriverOnboardingSubmission.STATUS_APPROVED,
            DriverOnboardingSubmission.STATUS_REJECTED,
        ]
    )
    reviewer_note = serializers.CharField(required=False, allow_blank=True)


class AdminDriverListView(BaseAppAdminAPIView, ListAPIView):
    """
    GET /api/admin/employees/drivers/
    List/search drivers with online/busy filters, pending document counts, vehicle details, and phone number.
    """
    serializer_class = AdminDriverListSerializer
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        qs = _annotated_drivers_queryset("user", "driver_creds").order_by("-created_at")

        status_filter = (self.request.query_params.get("status") or "").strip().lower()
        if status_filter == "online":
            qs = qs.filter(is_online=True)
        elif status_filter == "offline":
            qs = qs.filter(is_online=False)
        elif status_filter == "available":
            qs = qs.filter(is_online=True, is_available=True)
        elif status_filter == "busy":
            qs = qs.filter(is_online=True, is_available=False)

        license_expired = (self.request.query_params.get("license_expired") or "").strip().lower()
        today = timezone.localdate()
        if license_expired == "true":
            qs = qs.filter(driver_creds__drivers_license_expiry__lt=today)
        elif license_expired == "false":
            qs = qs.filter(driver_creds__drivers_license_expiry__gte=today)

        search = self.request.query_params.get("search") or self.request.query_params.get("q")
        qs = search_drivers_queryset(qs, search)

        return qs


class AdminDriverDetailView(BaseAppAdminAPIView):
    """
    GET /api/admin/employees/drivers/<driver_id>/
    Retrieve full details and contact information for a specific rider.
    """
    serializer_class = AdminDriverDetailSerializer

    def get(self, request, driver_id: int):
        driver = (
            _annotated_drivers_queryset("user", "driver_creds", "current_order")
            .prefetch_related("verifications")
            .filter(id=driver_id)
            .first()
        )
        if not driver:
            raise NotFound("Driver not found")

        serializer = self.get_serializer(driver)
        return Response(serializer.data)


class AdminDriverContactView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/employees/drivers/<driver_id>/contact/
    Contact an individual rider via push notification, SMS, email, or all channels.
    """
    allowed_roles = {
        AppAdmin.Role.SUPPORT,
        AppAdmin.Role.OPERATIONS,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.MANAGER,
        AppAdmin.Role.OWNER,
    }
    serializer_class = AdminDriverContactSerializer

    def post(self, request, driver_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)
        driver = DriverProfile.objects.filter(id=driver_id).select_related("user").first()
        if not driver:
            raise NotFound("Driver not found")

        vd = self.validate_serializer(request.data)
        result = contact_driver(
            driver=driver,
            admin_user=request.user,
            channel=vd["channel"],
            title=vd.get("title"),
            message=vd["message"],
            payload=vd.get("payload_json"),
        )
        return Response(result, status=status.HTTP_200_OK)


class AdminDriverOnboardingReviewView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/employees/drivers/<driver_id>/onboarding/review/
    Approve/reject the most recent submitted onboarding submission for a driver.
    """
    serializer_class = AdminDriverOnboardingReviewSerializer
    allowed_roles = {
        AppAdmin.Role.SUPPORT,
        AppAdmin.Role.SUPERVISOR,
        AppAdmin.Role.ADMIN,
        AppAdmin.Role.OPERATIONS,
        AppAdmin.Role.OWNER,
    }

    def post(self, request, driver_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)

        driver = (
            DriverProfile.objects.filter(id=driver_id).select_related("user").first()
        )
        if not driver:
            raise NotFound("Driver not found")

        decision = (request.data.get("status") or "").strip().lower()
        note = (request.data.get("reviewer_note") or "").strip()

        if decision not in {
            DriverOnboardingSubmission.STATUS_APPROVED,
            DriverOnboardingSubmission.STATUS_REJECTED,
        }:
            return Response(
                {"error": "Invalid status. Use 'approved' or 'rejected'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        submission = (
            DriverOnboardingSubmission.objects.filter(
                driver=driver, status=DriverOnboardingSubmission.STATUS_SUBMITTED
            )
            .order_by("-submitted_at", "-created_at")
            .first()
        )
        if not submission:
            raise NotFound("No submitted onboarding found for this driver")

        submission.status = decision
        submission.reviewed_by = request.user
        submission.reviewer_note = note
        submission.reviewed_at = timezone.now()
        submission.save(
            update_fields=[
                "status",
                "reviewed_by",
                "reviewer_note",
                "reviewed_at",
                "updated_at",
            ]
        )

        return Response(
            {
                "detail": "Driver onboarding reviewed",
                "driver_id": driver.id,
                "submission_id": submission.id,
                "status": submission.status,
            }
        )


@extend_schema(request=None, responses={200: OpenApiTypes.OBJECT})
class ApproveDriverView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/employees/drivers/<driver_id>/approve/
    Directly approve driver profile.
    """
    serializer_class = EmptySerializer
    allowed_roles = {AppAdmin.Role.SUPERVISOR, AppAdmin.Role.ADMIN, AppAdmin.Role.OPERATIONS, AppAdmin.Role.OWNER}

    def post(self, request, driver_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)
        updated = User.objects.filter(driver_profile__id=driver_id).update(is_approved=True)
        if updated == 0:
            raise NotFound("Driver not found")

        return Response({"detail": "Driver approved", "is_approved": True})


class AdminDriverStatusView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/employees/drivers/<driver_id>/status/
    Manage driver status: approve, suspend, block, activate.
    """
    allowed_roles = {AppAdmin.Role.SUPERVISOR, AppAdmin.Role.ADMIN, AppAdmin.Role.OPERATIONS, AppAdmin.Role.OWNER}
    serializer_class = AdminDriverStatusSerializer

    def post(self, request, driver_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)
        driver = DriverProfile.objects.filter(id=driver_id).select_related("user").first()
        if not driver:
            raise NotFound("Driver not found")

        vd = self.validate_serializer(request.data)
        action = vd["action"]
        reason = vd.get("reason", "")
        user = driver.user

        from accounts.models import Suspension
        from accounts.services.penalties import lift_suspension, suspend_target
        from accounts.services.profiles import PROFILE_DRIVER

        suspension_id = None
        if action == "approve":
            user.is_approved = True
            user.is_active = True
            user.save(update_fields=["is_active", "is_approved"])
            for susp in Suspension.objects.filter(
                user=user,
                scope=Suspension.SCOPE_PROFILE,
                role=PROFILE_DRIVER,
                lifted_at__isnull=True,
            ):
                lift_suspension(
                    suspension=susp,
                    lifted_by=request.user,
                    reason=reason or "Driver approved by admin",
                )
        elif action in {"suspend", "block"}:
            # Profile-scoped suspension so other profiles on the same User are NOT affected
            level = (
                Suspension.LEVEL_PERMANENT
                if action == "block"
                else Suspension.LEVEL_TEMPORARY
            )
            susp = suspend_target(
                scope=Suspension.SCOPE_PROFILE,
                user=user,
                role=PROFILE_DRIVER,
                level=level,
                reason=reason or f"Driver {action}ed by admin",
                issued_by=request.user,
            )
            suspension_id = susp.id
        elif action == "activate":
            if not user.is_active:
                user.is_active = True
                user.save(update_fields=["is_active"])
            for susp in Suspension.objects.filter(
                user=user,
                scope=Suspension.SCOPE_PROFILE,
                role=PROFILE_DRIVER,
                lifted_at__isnull=True,
            ):
                lift_suspension(
                    suspension=susp,
                    lifted_by=request.user,
                    reason=reason or "Driver reactivated by admin",
                )

        from accounts.services.suspensions import is_suspended

        return Response({
            "detail": f"Driver action '{action}' applied successfully",
            "driver_id": driver.id,
            "is_active": user.is_active,
            "is_approved": user.is_approved,
            "suspended": is_suspended(user.id, role=PROFILE_DRIVER),
            "suspension_id": suspension_id,
            "reason": reason,
        })


class AdminDriverDocumentListView(BaseAppAdminAPIView, ListAPIView):
    """
    GET /api/admin/employees/drivers/<driver_id>/documents/
    List all uploaded documents for a specific driver, with optional ?status= and ?doc_type= filters.
    """
    serializer_class = AdminDriverDocumentSerializer
    pagination_class = None

    def get_queryset(self):
        driver_id = self.kwargs["driver_id"]
        if not DriverProfile.objects.filter(id=driver_id).exists():
            raise NotFound("Driver not found")

        qs = DriverDocument.objects.filter(driver_id=driver_id).order_by("-uploaded_at")

        status_filter = (self.request.query_params.get("status") or "").strip().lower()
        if status_filter:
            qs = qs.filter(status=status_filter)

        doc_type_filter = (self.request.query_params.get("doc_type") or "").strip().lower()
        if doc_type_filter:
            qs = qs.filter(doc_type=doc_type_filter)

        return qs


class AdminDriverDocumentDetailView(BaseAppAdminAPIView):
    """
    GET /api/admin/employees/drivers/<driver_id>/documents/<document_id>/
    Retrieve details of a single driver document.
    """
    serializer_class = AdminDriverDocumentSerializer

    def get(self, request, driver_id: int, document_id: int):
        doc = DriverDocument.objects.filter(id=document_id, driver_id=driver_id).first()
        if not doc:
            raise NotFound("Driver document not found")

        serializer = self.get_serializer(doc)
        return Response(serializer.data)


class AdminDriverDocumentReviewView(BaseAppAdminAPIView, _AppAdminRoleGuardMixin):
    """
    POST /api/admin/employees/drivers/<driver_id>/documents/<document_id>/review/
    Approve or reject a specific driver document (bag, selfie, profile_pic).
    """
    allowed_roles = {AppAdmin.Role.SUPPORT, AppAdmin.Role.SUPERVISOR, AppAdmin.Role.ADMIN, AppAdmin.Role.OPERATIONS, AppAdmin.Role.OWNER}
    serializer_class = AdminDriverDocumentReviewSerializer

    def post(self, request, driver_id: int, document_id: int):
        self._require_app_admin_roles(request, self.allowed_roles)
        doc = DriverDocument.objects.filter(id=document_id, driver_id=driver_id).first()
        if not doc:
            raise NotFound("Driver document not found")

        vd = self.validate_serializer(request.data)
        doc.status = vd["status"]
        note = vd.get("reviewer_note") or vd.get("rejection_reason")
        if note is not None:
            doc.reviewer_note = note
        doc.reviewed_at = timezone.now()
        doc.save(update_fields=["status", "reviewer_note", "reviewed_at"])

        return Response({
            "detail": f"Document marked as {doc.status}",
            "driver_id": driver_id,
            "document_id": doc.id,
            "doc_type": doc.doc_type,
            "status": doc.status,
            "reviewer_note": doc.reviewer_note,
            "reviewed_at": doc.reviewed_at,
        })
