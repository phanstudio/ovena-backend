from rest_framework import permissions
from accounts.services.roles import (
    has_role,
    PROFILE_CUSTOMER,
    PROFILE_BUSINESS_ADMIN,
    PROFILE_DRIVER,
    PROFILE_BUSINESS_STAFF,
    PROFILE_APP_ADMIN,
)
from .subscritpion import get_all_features
from accounts.services.suspensions import (
    is_suspended,
    resolve_business_id_for_user,
    verify_jwt_penalty_state,
)


class NeedsApprovalPermission(permissions.BasePermission):
    message = "User account not approved."

    def has_permission(self, request, view):
        return bool(request.user.is_authenticated and self.needs_approval(request))
    
    def needs_approval(self, request):
        if request.auth and hasattr(request.auth, "get") and "is_approved" in request.auth:
            return bool(request.auth.get("is_approved"))
        return bool(getattr(request.user, "is_approved", True))


class NeedsVerficationsPermission(permissions.BasePermission):
    message = "Business verification or onboarding incomplete."

    def has_permission(self, request, view):
        return bool(request.user.is_authenticated and self.needs_approval(request))
    
    def needs_approval(self, request):
        if request.auth and hasattr(request.auth, "get") and "is_approved" in request.auth:
            return bool(request.auth.get("is_approved"))
        business_admin = getattr(request.user, "business_admin", None)
        business = getattr(business_admin, "business", None) if business_admin else None
        if not business:
            primary_agent = getattr(request.user, "primary_agent", None)
            if primary_agent and getattr(primary_agent, "branch", None):
                business = primary_agent.branch.business
        if business:
            return bool(business.onboarding_complete)
        return False


class IsNotSuspended(permissions.BasePermission):
    message = "Your account has been suspended."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False

        auth = request.auth if (request.auth and hasattr(request.auth, "get")) else None

        # Backward compatibility: legacy/mock tokens with explicit suspended=True and no structured penalty dict
        if auth is not None and "penalty" not in auth and auth.get("suspended") is True:
            self.message = "Your account has been suspended."
            return False

        active_profile = (auth.get("active_profile") if auth else None) or getattr(
            request, "active_profile", None
        )
        business_id = auth.get("business_id") if auth else None
        if business_id is None:
            business_id = resolve_business_id_for_user(user, active_profile)

        state, needs_refresh = verify_jwt_penalty_state(
            auth,
            user.id,
            role=active_profile,
            business_id=business_id,
        )
        request.penalty_state = state
        request.needs_token_refresh = needs_refresh

        if state.get("suspended"):
            scope = state.get("scope") or "account"
            level = state.get("level") or "suspended"
            expires_at = state.get("expires_at")
            if expires_at:
                self.message = (
                    f"Your {scope} access has a {level} suspension until {expires_at}. "
                    "You may submit an appeal."
                )
            else:
                self.message = (
                    f"Your {scope} access has a {level} suspension. "
                    "You may submit an appeal."
                )
            return False

        return True


class HasNoRestriction(permissions.BasePermission):
    """
    Granular restriction guard. Set `required_unrestricted = ["no_orders"]`
    on a view to block only users carrying that restriction (or `full_lock`).
    """

    message = "This action is restricted on your account."

    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False

        required = getattr(view, "required_unrestricted", None) or []
        if not required:
            return True

        state = getattr(request, "penalty_state", None)
        if state is None:
            auth = request.auth if (request.auth and hasattr(request.auth, "get")) else None
            active_profile = (auth.get("active_profile") if auth else None) or getattr(
                request, "active_profile", None
            )
            business_id = (auth.get("business_id") if auth else None) or resolve_business_id_for_user(
                user, active_profile
            )
            state, needs_refresh = verify_jwt_penalty_state(
                auth, user.id, role=active_profile, business_id=business_id
            )
            request.penalty_state = state
            request.needs_token_refresh = needs_refresh

        restrictions = set(state.get("restrictions") or [])
        if "full_lock" in restrictions:
            return False
        for r in required:
            if r in restrictions:
                return False
        return True



class IsCustomer(permissions.BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and has_role(request, PROFILE_CUSTOMER)


class IsDriver(NeedsApprovalPermission):
    def has_permission(self, request, view):
        return super().has_permission(request, view) and has_role(request, PROFILE_DRIVER)


class IsDriverWithoutApproval(permissions.BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and has_role(request, PROFILE_DRIVER)


class IsBusinessAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and has_role(
            request, PROFILE_BUSINESS_ADMIN
        )


# might add role based restriction like admin, support.
class IsAppAdmin(permissions.BasePermission):  
    def has_permission(self, request, view):
        return request.user.is_authenticated and has_role(request, PROFILE_APP_ADMIN)


class IsBusinessStaff(permissions.BasePermission):
    def has_permission(self, request, view):
        valid_staff = validate_staff(request)
        if not valid_staff:
            self.message = "Staff access revoked or not a valid staff member."
        return request.user.is_authenticated and valid_staff


class IsBusinessAgent(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        if not user or not user.is_authenticated:
            return False

        if validate_staff(request):
            request.actor_type = "staff"
            return True

        if has_role(request, PROFILE_BUSINESS_ADMIN):
            request.actor_type = "admin"
            return True
        return False


def validate_staff(request):  # can i return revoked
    primary_agent = getattr(request.user, "primary_agent", None)
    return bool(
        primary_agent
        and not primary_agent.revoked
        and has_role(request, PROFILE_BUSINESS_STAFF)
    )

class HasFeature(permissions.BasePermission):
    message = "Your subscription plan does not have access to this feature."

    def check_feature(self, token_features, required_features):
        return all(feature in token_features for feature in required_features)

    def has_permission(self, request, view):
        required_feature = getattr(view, "required_feature", [])
        if not required_feature:
            return True

        if not request.auth or not hasattr(request.auth, "get"):
            return False

        plan_id = request.auth.get("plan_id")
        if not plan_id and isinstance(request.auth.get("plan_info"), dict):
            plan_id = request.auth.get("plan_info", {}).get("plan_id")

        if not plan_id:
            return False

        plan_features = get_all_features(plan_id)
        return self.check_feature(plan_features, required_feature)

