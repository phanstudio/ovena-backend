import base64
from django.db import transaction
from django.utils import timezone
from django.shortcuts import get_object_or_404
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import status
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from common.views import BaseAuthenticatedAPIView
from rest_framework.generics import GenericAPIView

from accounts.models import (
    DriverProfile, DriverCred, DriverAvailability, User,
    DriverDocument, DriverBankAccount, DriverOnboardingSubmission, DriverVerification,
)
from accounts.serializers import (
    OnboardingPhase1InputSerializer, OnboardingPhase1OutputSerializer,
    OnboardingPhase2InputSerializer, OnboardingPhase2OutputSerializer,
    OnboardingPhase3InputSerializer, OnboardingPhase3OutputSerializer,
    OnboardingPhase4InputSerializer, OnboardingPhase4OutputSerializer,
    OnboardingStatusOutputSerializer,
)
from payments.models import Bank
from payments.integrations.client import get_payment_client
from verification import service as verification_service
from referrals.services import apply_referral_code
from drf_spectacular.utils import extend_schema # type: ignore
from authflow.services.phone_number import get_phone_number
from authflow.services.jwt import issue_jwt_for_user_with_plan
from accounts.services.profiles import (
    PROFILE_DRIVER,
)
from image.models import ImageAsset
from image.services import S3StorageService
from image.sync import register_asset_for_field, remove_assets_for_keys_or_urls
from image.utils import ALLOWED_IMAGE_TYPES, get_image, validate_uploaded_image


def _replace_driver_doc_file(doc: DriverDocument, uploaded_file, user) -> str | None:
    width, height = validate_uploaded_image(
        uploaded_file,
        allowed_types={**ALLOWED_IMAGE_TYPES, "image/gif": "gif"},
    )
    old_name = doc.file.name if (doc.file and getattr(doc.file, "name", None)) else ""
    old_key = S3StorageService.build_full_key(old_name, ImageAsset.STORAGE_PRIVATE) if old_name else ""

    doc.file = uploaded_file
    doc.status = DriverDocument.STATUS_PENDING
    doc.save(update_fields=["file", "status"])

    new_name = doc.file.name if (doc.file and getattr(doc.file, "name", None)) else ""
    new_key = S3StorageService.build_full_key(new_name, ImageAsset.STORAGE_PRIVATE) if new_name else ""

    if old_key and old_key != new_key:
        remove_assets_for_keys_or_urls([old_key], storage_alias=ImageAsset.STORAGE_PRIVATE)
        S3StorageService.schedule_delete_keys([old_key], storage_alias=ImageAsset.STORAGE_PRIVATE)

    register_asset_for_field(
        doc,
        "file",
        purpose=ImageAsset.PURPOSE_DRIVER_DOC,
        storage_alias=ImageAsset.STORAGE_PRIVATE,
        uploaded_by=user,
        content_type=getattr(uploaded_file, "content_type", "") or "",
        file_size=getattr(uploaded_file, "size", 0) or 0,
        width=width,
        height=height,
        original_filename=getattr(uploaded_file, "name", "") or "",
    )
    if not new_key:
        return None
    return S3StorageService.generate_presigned_get_url(
        new_key, storage_alias=ImageAsset.STORAGE_PRIVATE
    ) or get_image(doc.file)

# transaction atomics.

def _get_or_create_submission(profile: DriverProfile) -> DriverOnboardingSubmission:
    """Always work against the latest non-approved/non-rejected submission."""
    qs = (
        DriverOnboardingSubmission.objects
        .filter(driver=profile)
        .exclude(status__in=[
            DriverOnboardingSubmission.STATUS_APPROVED,
            DriverOnboardingSubmission.STATUS_REJECTED,
        ])
        .order_by("-created_at")
    )
    if transaction.get_connection().in_atomic_block:
        qs = qs.select_for_update()

    submission = qs.first()
    if not submission:
        last_rejected = (
            DriverOnboardingSubmission.objects
            .filter(driver=profile, status=DriverOnboardingSubmission.STATUS_REJECTED)
            .order_by("-created_at")
            .first()
        )
        inherited_answers = dict(last_rejected.answers) if last_rejected and last_rejected.answers else {}
        submission = DriverOnboardingSubmission.objects.create(
            driver=profile,
            status=DriverOnboardingSubmission.STATUS_DRAFT,
            answers=inherited_answers,
        )
    return submission


def _phases_complete(submission: DriverOnboardingSubmission) -> list[int]:
    answers = submission.answers or {}
    complete = []
    if answers.get("phase_1_complete"):
        complete.append(1)
    if answers.get("phase_2_complete"):
        complete.append(2)
    if answers.get("phase_3_complete"):
        complete.append(3)
    if answers.get("phase_4_complete"):
        complete.append(4)
    return complete


def _current_phase(complete: list[int]) -> int:
    for p in [1, 2, 3, 4]:
        if p not in complete:
            return p
    return 4


def _guard_submitted(submission: DriverOnboardingSubmission, response_on_fail):
    """Returns an error Response if the submission is already submitted/approved/rejected."""
    if submission.status == DriverOnboardingSubmission.STATUS_SUBMITTED:
        return Response(
            {"detail": "Onboarding is already submitted and awaiting review. Contact support to make changes."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return None


def _ref_from(result: dict) -> str:
    """Best-effort pull of a provider reference out of a verification.service result."""
    data = result.get("data")
    if not isinstance(data, dict):
        return ""
    for key in ("reference", "tracking_id", "entity_id", "id"):
        if data.get(key):
            return str(data[key])
    return ""


def _guard_already_approved(profile: DriverProfile):
    """
    Blocks phase PUTs once this driver has already been approved.

    Without this, _get_or_create_submission() would never even see the
    problem: it explicitly EXCLUDES approved/rejected submissions when
    looking for an "in progress" one, so for an already-approved driver
    it finds nothing and happily creates a brand new DRAFT submission -
    which sails straight past _guard_submitted() (that only checks for
    STATUS_SUBMITTED) and lets every phase view overwrite profile data,
    bank details, vehicle info, even the account password (Phase 1 is
    AllowAny) with no re-review at all. This has to run BEFORE
    _get_or_create_submission() is called, using the true latest
    submission, not the filtered one.
    """
    latest = (
        DriverOnboardingSubmission.objects
        .filter(driver=profile)
        .order_by("-created_at")
        .first()
    )
    if latest and latest.status == DriverOnboardingSubmission.STATUS_APPROVED:
        return Response(
            {"detail": "Your onboarding has already been approved. Contact support to update your details."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


# ─── Status ───────────────────────────────────────────────────────────────────

@extend_schema(
    responses=OnboardingStatusOutputSerializer,
)
class OnboardingStatusView(BaseAuthenticatedAPIView):
    """
    GET /onboarding/status/
    Returns the driver's overall onboarding progress.
    """
    serializer_class = OnboardingStatusOutputSerializer

    def get(self, request):
        profile = get_object_or_404(DriverProfile, user=request.user)
        latest = (
            DriverOnboardingSubmission.objects
            .filter(driver=profile)
            .order_by("-created_at")
            .first()
        )
        if latest and latest.status in [
            DriverOnboardingSubmission.STATUS_REJECTED,
            DriverOnboardingSubmission.STATUS_APPROVED,
            DriverOnboardingSubmission.STATUS_SUBMITTED,
        ]:
            submission = latest
        else:
            submission = _get_or_create_submission(profile)

        complete = _phases_complete(submission)
        answers = submission.answers or {}

        out = {
            "current_phase": _current_phase(complete),
            "phases_complete": complete,
            "all_phases_complete": len(complete) == 4,
            "submission_status": submission.status,
            "reviewer_note": submission.reviewer_note or "",
            "can_retry": submission.status == DriverOnboardingSubmission.STATUS_REJECTED,
            "phase_data": {
                "phase_1": answers.get("phase_1"),
                "phase_2": answers.get("phase_2"),
                "phase_3": answers.get("phase_3"),
                "phase_4": answers.get("phase_4"),
            },
        }
        return Response(OnboardingStatusOutputSerializer(out).data)


class OnboardingPhase1View(GenericAPIView):
    """
    PUT /onboarding/phase/1/
    Saves personal info, contact details, and next-of-kin.
    Driver can re-submit to update until final submission.
    """
    permission_classes = [AllowAny]
    serializer_class = OnboardingPhase1InputSerializer

    def put(self, request):
        raw_email = request.data.get("email")
        normalized_email = str(raw_email).strip().lower() if raw_email else None
        raw_phone = request.data.get("phone_number")

        from accounts.services.penalties import check_identity_banned

        if check_identity_banned(phone=str(raw_phone) if raw_phone else None, email=normalized_email):
            return Response(
                {"error": "This phone number or email is restricted from onboarding."},
                status=status.HTTP_403_FORBIDDEN,
            )

        email_user = (
            User.objects.filter(email__iexact=normalized_email).first()
            if normalized_email
            else None
        )
        phone_user = None
        if raw_phone:
            try:
                phone_user = User.objects.filter(phone_number=raw_phone).first()
            except Exception:
                phone_user = None

        if email_user and phone_user and email_user.pk != phone_user.pk:
            return Response(
                {"detail": "Email and phone number belong to different accounts."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing_user = email_user or phone_user
        if existing_user and hasattr(existing_user, "driver_profile"):
            guard = _guard_already_approved(existing_user.driver_profile)
            if guard:
                return guard

        serializer = self.get_serializer(
            data=request.data,
            context={"driver_user_id": existing_user.pk if existing_user else None},
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        clean_email = str(data["email"]).strip().lower()

        if existing_user:
            if existing_user.email and existing_user.email.strip().lower() != clean_email:
                return Response(
                    {"email": ["This account already has a different email registered."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if existing_user.phone_number and str(existing_user.phone_number) != str(data["phone_number"]):
                return Response(
                    {"phone_number": ["This account already has a different phone number registered."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        with transaction.atomic():
            if existing_user:
                user = existing_user
                user_update_fields = []
                if not user.email:
                    user.email = clean_email
                    user_update_fields.append("email")
                if not user.phone_number:
                    user.phone_number = data["phone_number"]
                    user_update_fields.append("phone_number")
                if user_update_fields:
                    user.save(update_fields=user_update_fields)
            else:
                user = User.objects.create(
                    email=clean_email,
                    phone_number=data["phone_number"],
                )

            profile, _ = DriverProfile.objects.get_or_create(user=user)

            guard = _guard_already_approved(profile)
            if guard:
                return guard

            submission = _get_or_create_submission(profile)

            guard = _guard_submitted(submission, None)
            if guard:
                return guard

            # ── Persist to DriverProfile (including driver-scoped password) ──
            profile.first_name = data["first_name"]
            profile.last_name = data["last_name"]
            profile.gender = data["gender"]
            profile.birth_date = data["birth_date"]
            profile.residential_address = data["residential_address"]
            profile.set_password(data["password"])
            profile.save(
                update_fields=[
                    "first_name",
                    "last_name",
                    "gender",
                    "birth_date",
                    "residential_address",
                    "password_hash",
                ]
            )

            token = issue_jwt_for_user_with_plan(user, active_profile=PROFILE_DRIVER)

            # ── Persist next-of-kin to DriverCred ──
            cred, _ = DriverCred.objects.get_or_create(user=profile)
            cred.next_of_kin_name = data["next_of_kin_name"]
            cred.next_of_kin_phone = data["next_of_kin_phone"]
            cred.save(update_fields=["next_of_kin_name", "next_of_kin_phone"])

            referre_code = data.get("referre_code", "")
            if referre_code:
                try:
                    device_id = request.headers.get("X-Device-ID")
                    ip_address = request.META.get("REMOTE_ADDR")
                    apply_referral_code(
                        user=profile.user,
                        profile=profile,
                        code=referre_code,
                        role="driver",
                        device_id=device_id,
                        ip_address=ip_address,
                    )
                except DjangoValidationError as exc:
                    msg = exc.messages[0] if getattr(exc, "messages", None) else str(exc)
                    return Response({"detail": msg}, status=status.HTTP_400_BAD_REQUEST)

            # ── Snapshot into submission answers ──
            answers = submission.answers or {}
            answers["phase_1"] = {
                "first_name": data["first_name"],
                "last_name": data["last_name"],
                "phone_number": get_phone_number(data["phone_number"]),
                "email": clean_email,
                "gender": data["gender"],
                "birth_date": str(data["birth_date"]),
                "residential_address": data["residential_address"],
                "next_of_kin_name": data["next_of_kin_name"],
                "next_of_kin_phone": get_phone_number(data["next_of_kin_phone"]),
                "next_of_kin_address": data["next_of_kin_address"],
            }
            answers["phase_1_complete"] = True
            submission.answers = answers
            submission.updated_at = timezone.now()
            submission.save(update_fields=["answers", "updated_at"])

        out = {
            "phase": 1,
            "status": "saved",
            "refresh": token["refresh"],
            "access": token["access"],
            **answers["phase_1"],
        }
        return Response(OnboardingPhase1OutputSerializer(out).data)


class OnboardingPhase2View(GenericAPIView):
    """
    PUT /onboarding/phase/2/
    Saves driver's license image, NIN/BVN (verified via Mono),
    vehicle info, and guarantor details.
    Phase 1 must be complete.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]
    serializer_class = OnboardingPhase2InputSerializer

    def put(self, request):
        profile = get_object_or_404(DriverProfile, user=request.user)

        guard = _guard_already_approved(profile)
        if guard:
            return guard

        submission = _get_or_create_submission(profile)

        guard = _guard_submitted(submission, None)
        if guard:
            return guard

        answers = submission.answers or {}
        if not answers.get("phase_1_complete"):
            return Response(
                {"detail": "Complete Phase 1 before proceeding."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # # ── Selfie document (Private storage + Pillow validation) ──
        # try:
        #     selfie_doc, _ = DriverDocument.objects.get_or_create(
        #         driver=profile,
        #         doc_type=DriverDocument.DOC_SELFIE,
        #     )
        #     selfie_url = _replace_driver_doc_file(selfie_doc, data["verified_selfie"], request.user)
        # except ValueError as exc:
        #     return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # ── Driver's License verification: Dojah first, Mono fallback ──
        dob_str = profile.birth_date.isoformat() if profile.birth_date else ""
        dl_number = data["drivers_license"]
        dl_result = verification_service.verify_drivers_license(
            license_number=dl_number,
            first_name=profile.first_name or "",
            last_name=profile.last_name or "",
            dob=dob_str,
        )
        dl_ver, _ = DriverVerification.objects.update_or_create(
            driver=profile,
            verification_type=DriverVerification.TYPE_DRIVERS_LICENSE,
            defaults={
                "status": DriverVerification.STATUS_SUCCESS if dl_result["success"] else DriverVerification.STATUS_FAILED,
                "provider_name": dl_result["provider"] or "",
                "provider_ref": _ref_from(dl_result),
                "request_payload": {
                    "license_number": f"***{dl_number[-4:]}" if len(dl_number) > 4 else dl_number,
                    "first_name": profile.first_name or "",
                    "last_name": profile.last_name or "",
                    "dob": dob_str,
                },
                "response_payload": dl_result["data"] if dl_result["success"] else {"attempts": dl_result["attempts"]},
                "completed_at": timezone.now(),
            },
        )
        dl_expiry = (
            verification_service.extract_drivers_license_expiry(dl_result["data"])
            if dl_result["success"]
            else None
        )

        # ── NIN verification: Dojah first, Mono fallback ──
        nin_result = verification_service.verify_nin(data["nin"])
        nin_ver, _ = DriverVerification.objects.update_or_create(
            driver=profile,
            verification_type=DriverVerification.TYPE_NIN,
            defaults={
                "status": DriverVerification.STATUS_SUCCESS if nin_result["success"] else DriverVerification.STATUS_FAILED,
                "provider_name": nin_result["provider"] or "",
                "provider_ref": _ref_from(nin_result),
                "request_payload": {"nin": data["nin"][-4:].zfill(11)},  # store masked
                "response_payload": nin_result["data"] if nin_result["success"] else {"attempts": nin_result["attempts"]},
                "completed_at": timezone.now(),
            }
        )

        # ── BVN verification: Dojah only (Mono's BVN product needs an
        #    OTP round-trip with the driver, not a silent fallback here) ──
        bvn_result = verification_service.verify_bvn(data["bvn"])
        bvn_ver, _ = DriverVerification.objects.update_or_create(
            driver=profile,
            verification_type=DriverVerification.TYPE_BVN,
            defaults={
                "status": DriverVerification.STATUS_SUCCESS if bvn_result["success"] else DriverVerification.STATUS_FAILED,
                "provider_name": bvn_result["provider"] or "",
                "provider_ref": _ref_from(bvn_result),
                "request_payload": {"bvn": data["bvn"][-4:].zfill(11)},  # store masked
                "response_payload": bvn_result["data"] if bvn_result["success"] else {"attempts": bvn_result["attempts"]},
                "completed_at": timezone.now(),
            }
        )

        # # ── Face match: selfie vs BVN/NIN registry photo (Dojah) ──
        # data["verified_selfie"].seek(0)
        # selfie_b64 = base64.b64encode(data["verified_selfie"].read()).decode("utf-8")
        # face_result = verification_service.match_face_to_name(
        #     image=selfie_b64,
        #     first_name=profile.first_name,
        #     last_name=profile.last_name,
        #     bvn=data["bvn"],
        #     nin=data["nin"],
        # )

        # face_ver, _ = DriverVerification.objects.update_or_create(
        #     driver=profile,
        #     verification_type=DriverVerification.TYPE_FACE_MATCH,
        #     defaults={
        #         "status": DriverVerification.STATUS_SUCCESS if face_result["success"] else DriverVerification.STATUS_FAILED,
        #         "provider_name": face_result["provider"] or "",
        #         "provider_ref": _ref_from(face_result),
        #         "request_payload": {"first_name": profile.first_name, "last_name": profile.last_name},
        #         "response_payload": face_result["data"] if face_result["success"] else {"attempts": face_result["attempts"]},
        #         "completed_at": timezone.now(),
        #     },
        # )

        # ── Store last4 & license info in DriverCred ──
        cred, _ = DriverCred.objects.get_or_create(user=profile)
        cred.nin_last4 = data["nin"][-4:]
        cred.bvn_last4 = data["bvn"][-4:]
        cred.drivers_license = dl_number
        cred_update_fields = [
            "nin_last4", "bvn_last4", "drivers_license",
            "guarantor1_name", "guarantor1_phone",
            "guarantor2_name", "guarantor2_phone",
        ]
        if dl_expiry is not None:
            cred.drivers_license_expiry = dl_expiry
            cred_update_fields.append("drivers_license_expiry")
        cred.guarantor1_name = data["guarantor1_name"]
        cred.guarantor1_phone = data["guarantor1_phone"]
        cred.guarantor2_name = data["guarantor2_name"]
        cred.guarantor2_phone = data["guarantor2_phone"]
        cred.save(update_fields=cred_update_fields)

        # ── Vehicle info on DriverProfile ──
        profile.vehicle_type = data["vehicle_type"]
        profile.vehicle_make = data["vehicle_make"]
        profile.vehicle_number = data["plate_number"]
        profile.save(update_fields=["vehicle_type", "vehicle_make", "vehicle_number"])

        # ── Snapshot ──
        answers["phase_2"] = {
            "drivers_license_no": dl_number,
            "drivers_license_verification_status": dl_ver.status,
            "drivers_license_expiry": dl_expiry.isoformat() if dl_expiry else None,
            # "selfie_url": selfie_url or "",
            "nin_last4": data["nin"][-4:],
            "bvn_last4": data["bvn"][-4:],
            "nin_verification_status": nin_ver.status,
            "bvn_verification_status": bvn_ver.status,
            # "face_match_status": "verified" if face_result["success"] else "failed",
            "vehicle_type": data["vehicle_type"],
            "vehicle_make": data["vehicle_make"],
            "plate_number": data["plate_number"],
            "guarantor1_name": data["guarantor1_name"],
            "guarantor1_phone": data["guarantor1_phone"],
            "guarantor2_name": data["guarantor2_name"],
            "guarantor2_phone": data["guarantor2_phone"],
        }
        answers["phase_2_complete"] = True
        submission.answers = answers
        submission.updated_at = timezone.now()
        submission.save(update_fields=["answers", "updated_at"])

        out = {"phase": 2, "status": "saved", **answers["phase_2"]}
        return Response(OnboardingPhase2OutputSerializer(out).data)


# ─── Phase 3 — Availability, Compliance & Delivery Bag ───────────────────────

class OnboardingPhase3View(GenericAPIView):
    """
    PUT /onboarding/phase/3/
    Saves availability schedule, compliance Q&A, and delivery bag photo.
    Phase 2 must be complete.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]
    serializer_class = OnboardingPhase3InputSerializer

    def put(self, request):
        profile = get_object_or_404(DriverProfile, user=request.user)

        guard = _guard_already_approved(profile)
        if guard:
            return guard

        submission = _get_or_create_submission(profile)

        guard = _guard_submitted(submission, None)
        if guard:
            return guard

        answers = submission.answers or {}
        if not answers.get("phase_2_complete"):
            return Response(
                {"detail": "Complete Phase 2 before proceeding."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data=request.data)
        # OnboardingPhase3InputSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # ── Availability slots ──
        # Replace all existing slots for this driver
        DriverAvailability.objects.filter(driver=profile).delete()
        for slot in data["availability"]:
            DriverAvailability.objects.create(
                driver=profile,
                weekday=slot["weekday"],
                time_mask=slot["time_mask"],
            )

        # ── Delivery bag document (Private storage + Pillow validation) ──
        try:
            bag_doc, _ = DriverDocument.objects.get_or_create(
                driver=profile,
                doc_type=DriverDocument.DOC_DELIVERY_BAG,
            )
            bag_url = _replace_driver_doc_file(bag_doc, data["delivery_bag"], request.user)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # ── Snapshot ──
        answers["phase_3"] = {
            "availability": data["availability"],
            "compliance_answers": data["compliance_answers"],
            "delivery_bag_url": bag_url or "",
        }
        answers["phase_3_complete"] = True
        # Store compliance in submission answers too for admin review
        answers["compliance"] = data["compliance_answers"]
        submission.answers = answers
        submission.updated_at = timezone.now()
        submission.save(update_fields=["answers", "updated_at"])

        out = {
            "phase": 3,
            "status": "saved",
            "availability": data["availability"],
            "compliance_answers": data["compliance_answers"],
            "delivery_bag_url": answers["phase_3"]["delivery_bag_url"],
        }
        return Response(OnboardingPhase3OutputSerializer(out).data)


# ─── Phase 4 — Bank Account & Selfie ─────────────────────────────────────────

class OnboardingPhase4View(GenericAPIView):
    """
    PUT /onboarding/phase/4/
    Saves bank account (verified via Paystack) and verified selfie.
    Phase 3 must be complete.
    Completing this phase marks onboarding as fully drafted — admin pulls for review.
    """
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]
    serializer_class = OnboardingPhase4InputSerializer

    def put(self, request):
        profile = get_object_or_404(DriverProfile, user=request.user)

        guard = _guard_already_approved(profile)
        if guard:
            return guard

        submission = _get_or_create_submission(profile)

        guard = _guard_submitted(submission, None)
        if guard:
            return guard

        answers = submission.answers or {}
        if not answers.get("phase_3_complete"):
            return Response(
                {"detail": "Complete Phase 3 before proceeding."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # ── Selfie document (Private storage + Pillow validation) ──
        try:
            selfie_doc, _ = DriverDocument.objects.get_or_create(
                driver=profile,
                doc_type=DriverDocument.DOC_SELFIE,
            )
            selfie_url = _replace_driver_doc_file(selfie_doc, data["verified_selfie"], request.user)
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        bank_code = data["bank_code"]
        payload = {
            "account_number": data["account_number"],
            "bank_code": bank_code
        }
        try:
            paystack_resp = get_payment_client("paystack").verify_account(payload)
            bank_data = paystack_resp.get("data") or {}
            bank_success = bool(paystack_resp.get("status")) and bool(bank_data.get("account_name")) #old: bank_result["success"]
            resolved_account_name = bank_data.get("account_name") or data["account_name"]
            provider_ref = str(bank_data.get("bank_id") or "")
        except Exception as exc:
            bank_success = False
            bank_data = {"error": str(exc)}
            resolved_account_name = data["account_name"]
            provider_ref = ""

        DriverVerification.objects.update_or_create(
            driver=profile,
            verification_type=DriverVerification.TYPE_BANK_ACCOUNT,
            defaults={
                "status": DriverVerification.STATUS_SUCCESS if bank_success else DriverVerification.STATUS_FAILED,
                "provider_name": "paystack",
                "provider_ref": provider_ref,
                "request_payload": {"account_number": data["account_number"], "bank_code": bank_code},
                "response_payload": bank_data,
                "completed_at": timezone.now(),
            },
        )

        # ── Face match: selfie vs BVN/NIN registry photo (Dojah) ──
        data["verified_selfie"].seek(0)
        selfie_b64 = base64.b64encode(data["verified_selfie"].read()).decode("utf-8")
        face_result = verification_service.match_face_to_name(
            image=selfie_b64,
            first_name=profile.first_name,
            last_name=profile.last_name,
            bvn=data["bvn"],
            nin=data["nin"],
        )

        face_ver, _ = DriverVerification.objects.update_or_create(
            driver=profile,
            verification_type=DriverVerification.TYPE_FACE_MATCH,
            defaults={
                "status": DriverVerification.STATUS_SUCCESS if face_result["success"] else DriverVerification.STATUS_FAILED,
                "provider_name": face_result["provider"] or "",
                "provider_ref": _ref_from(face_result),
                "request_payload": {"first_name": profile.first_name, "last_name": profile.last_name},
                "response_payload": face_result["data"] if face_result["success"] else {"attempts": face_result["attempts"]},
                "completed_at": timezone.now(),
            },
        )

        bank = Bank.objects.filter(code=bank_code).first()
        bank_name = bank.name if bank else ""

        bank_account, _ = DriverBankAccount.objects.get_or_create(driver=profile)
        bank_account.bank_name = bank_name
        bank_account.bank_code = bank_code
        bank_account.bank_account_number = data["account_number"]
        # Use Paystack-resolved name if available, else trust driver input
        bank_account.bank_account_name = resolved_account_name
        bank_account.is_verified = bank_success
        bank_account.verified_at = timezone.now()
        bank_account.save()

        needs_manual_review = not bank_success

        # ── Snapshot & mark complete ──
        answers["phase_4"] = {
            "bank_name": bank_account.bank_name,
            "account_number": bank_account.bank_account_number,
            "account_name": bank_account.bank_account_name,
            "selfie_url": selfie_url or "",
            "face_match_status": "verified" if face_result["success"] else "failed",
            "bank_verification_status": "verified" if bank_success else "failed",
            "needs_manual_review": needs_manual_review,
        }
        answers["phase_4_complete"] = True
        submission.answers = answers
        submission.status = DriverOnboardingSubmission.STATUS_SUBMITTED
        submission.submitted_at = timezone.now()
        submission.updated_at = timezone.now()
        submission.save(update_fields=["answers", "status", "submitted_at", "updated_at"])

        out = {
            "phase": 4,
            "status": "saved",
            "onboarding_complete": True,
            **answers["phase_4"],
        }
        if bank_success:
            from payments.payouts.tasks import ensure_paystack_recipient_for_driver
            ensure_paystack_recipient_for_driver.delay(profile.id)
        return Response(OnboardingPhase4OutputSerializer(out).data)
