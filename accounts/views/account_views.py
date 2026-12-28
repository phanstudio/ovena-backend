from rest_framework.generics import GenericAPIView
from common.serializers import EmptySerializer
from common.views import (
    BaseAuthenticatedAPIView, BaseCustomerAPIView, BaseActiveAuthenticatedAPIView, 
    BaseBusinessAdminAPIView, BaseAppAdminAPIView, AppAdminRoleGuardMixin
)
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework import status
from accounts.serializers import (
    CustomerProfileSerializer,
    DriverProfileSerializer,
    CreateCustomerSerializer,
    UpdateCustomerSerializer,
    BuisnessAdminProfileSerializer,
    PrimaryAgentProfileSerializer,
    Delete2Serializer,
)
from accounts.models import (
    User,
    Branch,
    PrimaryAgent,
    PrimaryAgentAction
)
from admin_api.models import AppAdmin
from django.db import transaction, IntegrityError
from authflow.services import verify, OTPInvalidError, OTPManager, verify_phonenumber
from common.otp import OTPPurpose
from authflow.services.jwt import issue_jwt_for_user_with_plan
from authflow.authentication import CustomCustomerAuth, CustomBAdminAuth
from authflow.permissions import IsBusinessAdmin
from accounts.services.roles import get_user_roles
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, inline_serializer  # type: ignore
from rest_framework import serializers as s
from accounts.serializers import InS, OpS
from common.phone.utils import get_phone_number
from django.db.models import Exists, OuterRef
from accounts.services.profiles import (
    PROFILE_BUSINESS_ADMIN,
    PROFILE_BUSINESS_STAFF,
    PROFILE_CUSTOMER,
    PROFILE_DRIVER,
    PROFILE_APP_ADMIN,
    normalize_profile_type,
    retieve_profile,
)
from accounts.services.passwords import (
    check_profile_password,
    get_existing_profiles,
    get_passworded_profiles,
    resolve_request_profile_type,
    set_profile_password,
)
from accounts.models import record_primary_agent_history
from accounts.services.penalties import check_identity_banned
from common.utils.deprecation import deprecated
from django.conf import settings

@extend_schema(responses={200: OpenApiTypes.OBJECT})
class UserProfileView(BaseAuthenticatedAPIView):
    serializer_class = OpS.UserSerializer

    def get(self, request):
        user = request.user
        requested_type = normalize_profile_type(request.query_params.get("profile_type"))
        if not requested_type:
            requested_type = resolve_request_profile_type(request)
        user_roles = sorted(get_user_roles(user))
        user_context = {"user": user}

        active_profile_type = requested_type
        if requested_type == "customer":
            profile = getattr(user, "customer_profile", None)
            if not profile:
                return Response(
                    {"detail": "Customer profile not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            serializer = CustomerProfileSerializer(profile, context=user_context)
        elif requested_type == "driver":
            profile = getattr(user, "driver_profile", None)
            if not profile:
                return Response(
                    {"detail": "Driver profile not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            serializer = DriverProfileSerializer(profile)
        elif requested_type == "businessadmin":
            profile = getattr(user, "business_admin", None)
            if not profile:
                return Response(
                    {"detail": "Business Admin profile not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            serializer = BuisnessAdminProfileSerializer(profile)
        elif requested_type in ("businessstaff", "buisnessstaff"):
            profile = getattr(user, "primary_agent", None)
            if not profile:
                return Response(
                    {"detail": "Primary Agent profile not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            serializer = PrimaryAgentProfileSerializer(profile)
        elif hasattr(user, "customer_profile"):
            serializer = CustomerProfileSerializer(user.customer_profile, context=user_context)
            active_profile_type = "customer"
        elif hasattr(user, "driver_profile"):
            serializer = DriverProfileSerializer(user.driver_profile)
            active_profile_type = "driver"
        elif hasattr(user, "business_admin"):
            serializer = BuisnessAdminProfileSerializer(user.business_admin)
            active_profile_type = "businessadmin"
        elif getattr(user, "primary_agent", None):
            serializer = PrimaryAgentProfileSerializer(user.primary_agent)
            active_profile_type = "businessstaff"
        else:
            return Response(
                {"detail": "No profile found for this user."},
                status=status.HTTP_404_NOT_FOUND,
            )
        userserializer = OpS.UserSerializer(user)
        return Response(
            {
                "user": userserializer.data,
                "roles": user_roles,
                "active_profile_type": active_profile_type,
                "profile": serializer.data,
            }
        )


@deprecated(
    "Developer-only unlimited hard delete endpoint; disabled when DEBUG=False. Use normal delete endpoints.",
    remove_after="2027-01-01",
)
class Delete2AccountView(GenericAPIView):
    serializer_class = Delete2Serializer

    def delete(self, request):
        if not settings.DEBUG:
            return Response(
                {"detail": "This endpoint is disabled."},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        User.objects.filter(id=vd["user_id"]).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema(responses={204: None})
class DeleteAccountView(BaseActiveAuthenticatedAPIView):  # will change to a soft delete, we need a profile delete
    serializer_class = EmptySerializer

    def delete(self, request):
        user = request.user
        user.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)  # remove the delete later


@extend_schema(
    responses={
        200: inline_serializer(
            "LinkRequestCreateResponse", fields={"otp": s.CharField()}
        )
    },
)
class LinkRequestCreateView(BaseBusinessAdminAPIView):
    serializer_class = InS.LinkRequestSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        user = request.user
        otp = OTPManager.send_blank(
            f"{get_phone_number(user)};{vd['branch_id']}",
            purpose=OTPPurpose.STAFF_LINK,
        )  # or id since it can be auto gen
        return Response({"otp": otp})


# might add password
@extend_schema(
    responses=OpS.RegisterBAdminResponseSerializer,
    auth=[],
)
class LinkApproveView(GenericAPIView):
    serializer_class = InS.LinkApproveSerializer
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        device_id = vd["device_id"]

        # 🔐 Step 1: Verify OTP
        try:
            identifier = OTPManager.verify(
                otp_code=vd["otp"], purpose=OTPPurpose.STAFF_LINK
            )
        except OTPInvalidError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        phone_number, branch_id = identifier.split(";")

        # 🔒 Step 2: Atomic block with row locking
        with transaction.atomic():
            branch = (
                Branch.objects.select_related("business__admin__user")
                .select_for_update()  # 🔥 prevents race conditions
                .filter(id=branch_id, business__admin__user__phone_number=phone_number)
                .first()
            )

            if not branch:
                return Response(
                    {"detail": "Invalid branch or not authorized"},
                    status=status.HTTP_403_FORBIDDEN,
                )

            business_admin = branch.business.admin

            # 🔎 Step 3: Resolve identity for the *new* phone number up front.
            # This number may already belong to a customer, a driver, an
            # active agent elsewhere, or a revoked agent elsewhere — we need
            # to know which before touching any rows.
            target_user = (
                User.objects.select_for_update()
                .filter(phone_number=vd["phone_number"])
                .first()
            )
            target_agent = getattr(target_user, "primary_agent", None) if target_user else None

            # Policy: number already tied to an ACTIVE agent on another branch -> reject.
            if (
                target_agent is not None
                and not target_agent.revoked
                and target_agent.branch_id != branch.id
            ):
                return Response(
                    {"detail": "This phone number is already in use by an active agent on another branch."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            existing_agent = (
                PrimaryAgent.objects
                .select_for_update()
                .filter(branch=branch)
                .annotate(
                    has_conflict=Exists(
                        PrimaryAgent.objects.filter(
                            device_name=device_id,
                            revoked=False,
                        ).exclude(id=OuterRef("id"))
                    )
                )
                .first()
            )

            if existing_agent and existing_agent.has_conflict:
                return Response(
                    {"detail": "This device is already in use"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if existing_agent and not existing_agent.revoked:
                return Response(
                    {"detail": "Branch already has an active primary agent"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            user = target_user or User.objects.create(phone_number=vd["phone_number"])

            same_row = (
                existing_agent is not None
                and target_agent is not None
                and existing_agent.id == target_agent.id
            )

            try:
                if target_agent is not None and not same_row:
                    # ♻️ Reclaim: this phone number belongs to someone who
                    # already has their OWN (revoked) agent row elsewhere.
                    # A user can only ever hold one PrimaryAgent row, so we
                    # repurpose theirs for this branch and drop this
                    # branch's own stale row (if any) since it's disposable
                    # as a *live* row — its story is preserved in history
                    # below before it's deleted.
                    if existing_agent is not None:
                        record_primary_agent_history(
                            branch=existing_agent.branch,
                            user=existing_agent.user,
                            primary_agent=existing_agent,
                            device_name=existing_agent.device_name,
                            name=existing_agent.name,
                            action=PrimaryAgentAction.REVOKED,
                            created_by=business_admin,
                        )
                        existing_agent.delete()

                    target_agent.branch = branch
                    target_agent.device_name = device_id
                    target_agent.revoked = False
                    target_agent.revoked_at = None
                    target_agent.created_by = business_admin
                    target_agent.name = vd["username"]
                    target_agent.save()
                    sub_user = target_agent

                    record_primary_agent_history(
                        branch=branch,
                        user=user,
                        primary_agent=target_agent,
                        device_name=device_id,
                        name=vd["username"],
                        action=PrimaryAgentAction.RECLAIMED,
                        created_by=business_admin,
                    )

                elif existing_agent is not None: #why?? not mergewith else
                    # Same branch slot, either the same person returning
                    # with the same number, or a brand-new number that
                    # doesn't collide with anyone else.
                    existing_agent.user = user
                    existing_agent.device_name = device_id
                    existing_agent.revoked = False
                    existing_agent.revoked_at = None
                    existing_agent.created_by = business_admin
                    existing_agent.name = vd["username"]
                    existing_agent.save()
                    sub_user = existing_agent

                    record_primary_agent_history(
                        branch=branch,
                        user=user,
                        primary_agent=existing_agent,
                        device_name=device_id,
                        name=vd["username"],
                        action=PrimaryAgentAction.ASSIGNED,
                        created_by=business_admin,
                    )

                else:
                    # ✅ Brand new agent for this branch.
                    sub_user = PrimaryAgent.objects.create(
                        created_by=business_admin,
                        device_name=device_id,
                        branch=branch,
                        user=user,
                        name=vd["username"],
                    )

                    record_primary_agent_history(
                        branch=branch,
                        user=user,
                        primary_agent=sub_user,
                        device_name=device_id,
                        name=vd["username"],
                        action=PrimaryAgentAction.ASSIGNED,
                        created_by=business_admin,
                    )
            except IntegrityError:
                return Response(
                    {"detail": "Device already in use (race condition)"},
                    status=status.HTTP_409_CONFLICT,
                )

        # 🔑 Step 5: Issue token
        token = issue_jwt_for_user_with_plan(user, active_profile=PROFILE_BUSINESS_STAFF)

        response = OpS.RegisterBAdminResponseSerializer(
            {
                "message": "Account registered successfully",
                "refresh": token["refresh"],
                "access": token["access"],
                "user": {"id": sub_user.id, "name": sub_user.name},
            }
        )

        return Response(response.data, status=status.HTTP_201_CREATED)


# add transfer of ownership later
class RegisterCustomer(GenericAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = CreateCustomerSerializer

    def post(self, request):
        if check_identity_banned(
            phone=str(request.user.phone_number) if request.user.phone_number else None,
            email=request.data.get("email") or request.user.email,
        ):
            return Response(
                {"error": "This account or identity is restricted from registering."},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = self.get_serializer(
            data=request.data, context={"user": request.user, "request": request}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        token = issue_jwt_for_user_with_plan(request.user, active_profile=PROFILE_CUSTOMER)

        return Response(
            {
                "detail": "Customer registered successfully",
                "refresh": token["refresh"],
                "access": token["access"],
            },
            status=status.HTTP_201_CREATED,
        )


class UpdateCustomer(BaseCustomerAPIView):
    serializer_class = UpdateCustomerSerializer

    def put(self, request):
        serializer = UpdateCustomerSerializer(
            instance=request.user.customer_profile,
            data=request.data,
            context={"user": request.user},
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {"detail": "Profile updated successfully"},
            status=status.HTTP_200_OK,
        )


# app admin
@extend_schema(
    responses={
        200: inline_serializer(
            "AppAdminRequestCreateResponse", fields={"otp": s.CharField()}
        )
    },
)
class AppAdminRequestCreateView(BaseAppAdminAPIView, AppAdminRoleGuardMixin):
    allowed_roles = {AppAdmin.Role.ADMIN, AppAdmin.Role.OWNER}
    serializer_class = InS.AppAdminRequestSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        otp = OTPManager.send_blank(f"{vd['role']}", purpose=OTPPurpose.ADMIN_INVITE)
        return Response({"otp": otp})


@extend_schema(
    responses=OpS.RegisterBAdminResponseSerializer,
    auth=[],
)
class AppAdminApproveView(GenericAPIView):
    serializer_class = InS.AppAdminApproveSerializer
    permission_classes = [AllowAny]

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        # Verified strictly against ADMIN_INVITE purpose & HMAC signature
        try:
            identifier = OTPManager.verify(
                otp_code=vd["otp"], purpose=OTPPurpose.ADMIN_INVITE
            )
        except OTPInvalidError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                normalized_email = str(vd["email"]).strip().lower()
                email_user = User.objects.filter(email__iexact=normalized_email).first()
                phone_user = User.objects.filter(phone_number=vd["phone_number"]).first()
                if email_user and phone_user and email_user.id != phone_user.id:
                    return Response(
                        {"error": "Email and phone number belong to different accounts."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                user = email_user or phone_user
                if user:
                    if getattr(user, "app_admin", None):
                        return Response(
                            {"error": "App admin profile already exists for this account."},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    update_fields = []
                    if not user.email:
                        user.email = normalized_email
                        update_fields.append("email")
                    if not user.phone_number:
                        user.phone_number = vd["phone_number"]
                        update_fields.append("phone_number")
                    if update_fields:
                        user.save(update_fields=update_fields)
                else:
                    user = User.objects.create_user(
                        phone_number=vd["phone_number"],
                        email=normalized_email,
                    )
                subadmin = AppAdmin(user=user, role=identifier, name=vd["full_name"])
                subadmin.set_password(vd["password"])
                subadmin.save()
        except IntegrityError as e:
            return Response(
                {
                    "error": f"Registration failed due to a database constraint. Registration failed: {str(e)}"
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as e:
            return Response(
                {"detail": f"Registration failed: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        token = issue_jwt_for_user_with_plan(user, active_profile=PROFILE_APP_ADMIN)
        response = OpS.RegisterBAdminResponseSerializer(
            {
                "message": "Account registered successfully",
                "refresh": token["refresh"],
                "access": token["access"],
                "user": {"id": user.id, "name": subadmin.name, "role": subadmin.role},
            }
        )
        return Response(
            response.data,
            status=status.HTTP_201_CREATED,
        )

# Login views
@extend_schema(
    responses={
        200: InS.LoginResponseSerializer
    },
    auth=[],
)
class LoginView(GenericAPIView):
    permission_classes = [AllowAny]
    serializer_class = InS.LoginSerializer

    def get_profile_type(self):
        return PROFILE_CUSTOMER

    def get_user_profile(self, user):
        profile = retieve_profile(user, self.get_profile_type())
        if not profile:
            return None, Response(
                {"error": f"Not a {self.get_profile_type().capitalize()} account"},
                status=status.HTTP_403_FORBIDDEN,
            )
        return profile, None
    
    def return_jwt(self, user):
        token = issue_jwt_for_user_with_plan(user, active_profile=self.get_profile_type())
        return Response(
            {
                "message": "Logged in successfully",
                "access": token["access"],
                "refresh": token["refresh"],
            }
        )

    def get_serialized_data(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data
        return vd

    def get_user_from_phone(self, vd):
        user = User.objects.filter(phone_number=vd["phone_number"]).first()
        if not user:
            return None, Response(
                {"error": "Invalid credentials (phone number)"}, status=status.HTTP_401_UNAUTHORIZED
            )
        return user, None
    
    def check_password(self, password, user):
        if not user or not check_profile_password(user, self.get_profile_type(), password):
            return Response(
                {"error": "Invalid password"}, status=status.HTTP_401_UNAUTHORIZED
            )
        return None

    def authenticate_user(self, request):
        """
        returns result(["user"], ["profile"])
        """
        vd = self.get_serialized_data(request)

        user, error = self.get_user_from_phone(vd)
        if error:
            return None, error

        profile, error = self.get_user_profile(user)
        if error:
            return None, error

        error = self.check_password(vd["password"], user)
        if error:
            return None, error

        return {"user": user, "profile": profile}, None

    def post(self, request):
        result, error = self.authenticate_user(request)
        if error:
            return error

        return self.return_jwt(result["user"])


class DriverLoginView(LoginView):
    serializer_class = InS.DriverLoginSerializer

    def get_profile_type(self):
        return PROFILE_DRIVER


class BusinessAdminLoginView(LoginView):
    serializer_class = InS.BusiAdminLoginSerializer

    def get_profile_type(self):
        return PROFILE_BUSINESS_ADMIN


class StaffLoginView(LoginView):
    serializer_class = InS.LinkStaffLoginSerializer

    def get_profile_type(self):
        return PROFILE_BUSINESS_STAFF

    def post(self, request):
        vd = self.get_serialized_data(request)

        device_id = vd["device_id"]  # migth add branch_id
        buisness_staff = (
            PrimaryAgent.objects.filter(
                device_name=device_id, 
                # user__phone_number=vd["phone_number"],
                revoked=False,
            ).select_related("user")
            .first()
        )

        if not buisness_staff:
            return Response(
                {"error": "Account doesn't exist"}, status=status.HTTP_403_FORBIDDEN
            )
        
        user = buisness_staff.user

        # if not user or not user.check_password(vd["password"]): # add this later after we remove
        #     return Response(
        #         {"error": "Invalid credentials"},
        #         status=status.HTTP_401_UNAUTHORIZED
        #     )

        return self.return_jwt(user)


@extend_schema(
    responses={
        200: inline_serializer(
            "AdminChangePasswordResponse",
            fields={
                "message": s.CharField(),
            },
        )
    },
)
class ChangePasswordView(GenericAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = InS.ChangePasswordSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        user: User = request.user
        profile_type = resolve_request_profile_type(request)
        if not profile_type:
            return Response(
                {"error": "Active profile token claim is required to change password"},
                status=status.HTTP_403_FORBIDDEN,
            )

        if not check_profile_password(user, profile_type, vd["password"]):
            return Response(
                {"error": "Current password is incorrect"}, status=status.HTTP_400_BAD_REQUEST
            )

        if not set_profile_password(user, profile_type, vd["new_password"]):
            return Response(
                {"error": "Profile not found for this account"}, status=status.HTTP_404_NOT_FOUND
            )
        return Response({"message": "Password Changed"})


@extend_schema(
    responses={
        200: inline_serializer(
            "PasswordResetResponse",
            fields={
                "message": s.CharField(),
            },
        )
    },
    auth=[],
)
class PasswordResetView(GenericAPIView):
    permission_classes = [AllowAny]
    serializer_class = InS.PasswordResetSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        vd = serializer.validated_data

        try:
            identifier = verify(
                vd["otp_code"], vd["email"], purpose=OTPPurpose.PASSWORD_RESET
            )
        except OTPInvalidError as e:
            return Response({"error": str(e)}, status=400)
        # identifier = vd["phone_number"]

        normalized_email = str(identifier).strip().lower()
        user = User.objects.filter(email__iexact=normalized_email).first()
        if not user:
            return Response({"error": "User not found"}, status=404)

        requested_profile = normalize_profile_type(vd.get("profile_type"))
        if requested_profile:
            if not set_profile_password(user, requested_profile, vd["new_password"]):
                return Response(
                    {"error": f"Profile '{requested_profile}' not found for this account"},
                    status=status.HTTP_404_NOT_FOUND,
                )
        else:
            passworded = get_passworded_profiles(user)
            if len(passworded) == 1:
                set_profile_password(user, passworded[0], vd["new_password"])
            elif len(passworded) > 1:
                return Response(
                    {
                        "error": "profile_type is required when an account has multiple passworded profiles.",
                        "available_profiles": passworded,
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            else:
                existing = get_existing_profiles(user)
                if len(existing) == 1:
                    set_profile_password(user, existing[0], vd["new_password"])
                else:
                    user.set_password(vd["new_password"])
                    user.save(update_fields=["password"])

        return Response({"message": "Password updated successfully"})
