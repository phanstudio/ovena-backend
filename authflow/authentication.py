from rest_framework.authentication import BaseAuthentication
from rest_framework_simplejwt.authentication import JWTAuthentication as SimpleJWTAuth
from rest_framework_simplejwt.exceptions import AuthenticationFailed, InvalidToken
from django.utils.translation import gettext_lazy as _
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.utils import get_md5_hash_password
from accounts.services.profiles import (
    PROFILE_BUSINESS_ADMIN,
    PROFILE_CUSTOMER,
    PROFILE_DRIVER,
    PROFILE_BUSINESS_STAFF,
    PROFILE_APP_ADMIN,
    has_profile,
    normalize_profile_type,
    resolve_active_profile_type,
    apply_profile_fetches,
)
from common.utils.deprecation import deprecated


def _prime_profile_cache(user):
    """
    After select_related has loaded related profile objects,
    populate the profile cache so permissions never hit the DB.
    """
    from accounts.services.profiles import _profile_cache

    cache = _profile_cache(user)

    try:
        cache[PROFILE_CUSTOMER] = user.customer_profile
    except Exception:
        cache[PROFILE_CUSTOMER] = None

    try:
        cache[PROFILE_DRIVER] = user.driver_profile
    except Exception:
        cache[PROFILE_DRIVER] = None

    try:
        cache[PROFILE_BUSINESS_ADMIN] = user.business_admin
    except Exception:
        cache[PROFILE_BUSINESS_ADMIN] = None

    try:
        cache[PROFILE_BUSINESS_STAFF] = user.primary_agent
    except Exception:
        cache[PROFILE_BUSINESS_STAFF] = None

    try:
        cache[PROFILE_APP_ADMIN] = user.app_admin
    except Exception:
        cache[PROFILE_APP_ADMIN] = None


@deprecated("Use _prime_profile_cache instead.", remove_after="2027-01-01")
def _prime_profile_cache_from_prefetch(user):
    """Backward compatibility alias for _prime_profile_cache."""
    _prime_profile_cache(user)


# add login mechanics also consider when to perfom the login on evry reuest or on every session and whta is a sesion considered
class CustomJWTAuthentication(BaseAuthentication):  # any way to speed this up
    """
    Supports both:
    - Main user tokens (SimpleJWT) → "Authorization: Bearer <token>"
    - Sub user tokens (custom)     → "Authorization: SubBearer <token>"
    """

    def authenticate(self, request):
        auth_header = request.headers.get("Authorization")

        if not auth_header:
            return None

        if auth_header.startswith("Bearer "):
            # Delegate to SimpleJWT for normal tokens
            simple_jwt = CustomBusinessAgentsAuth()
            return simple_jwt.authenticate(request)

        return None


# doesn't password vary depending on the settings??
class CustomJWtAuth(SimpleJWTAuth):
    def custom_get_user(self, user_id):
        qs = apply_profile_fetches(
            self.user_model.objects.all(),
            self.allowed_profile_types(),
        )
        return qs.get(**{api_settings.USER_ID_FIELD: user_id})

    def allowed_profile_types(self):
        return []

    def get_user(self, validated_token):
        """
        Return user with primary_agent preloaded for efficiency.
        """
        try:
            user_id = validated_token[api_settings.USER_ID_CLAIM]
        except KeyError:
            raise InvalidToken(_("Token contained no recognizable user identification"))

        try:
            user = self.custom_get_user(user_id)
        except self.user_model.DoesNotExist:
            raise AuthenticationFailed(_("User not found"), code="user_not_found")

        if api_settings.CHECK_USER_IS_ACTIVE and not user.is_active:
            raise AuthenticationFailed(_("User is inactive"), code="user_inactive")

        if api_settings.CHECK_REVOKE_TOKEN:  # i migth have to change to match?
            if validated_token.get(
                api_settings.REVOKE_TOKEN_CLAIM
            ) != get_md5_hash_password(user.password):
                raise AuthenticationFailed(
                    _("The user's password has been changed."), code="password_changed"
                )

        return user

    def authenticate(self, request):
        result = self.custom_auth(request)
        if result is None:
            return None
        user, token, _active_profile = result
        return (user, token)

    def custom_auth(self, request):
        result = SimpleJWTAuth.authenticate(self, request)
        if result is None:
            return None
        user, token = result

        _prime_profile_cache(user)

        # Reject legacy tokens missing unified JWT claims -> force client sign-out
        has_active_profile_claim = hasattr(token, "__contains__") and "active_profile" in token
        has_penalty_claim = hasattr(token, "get") and isinstance(token.get("penalty"), dict)
        if not has_active_profile_claim or not has_penalty_claim:
            self.raise_error(
                "Session expired. Please sign in again.",
                code="token_legacy_signout",
            )

        token_profile = token.get("active_profile")
        if token_profile:
            normalized_profile = normalize_profile_type(token_profile)
            # Check of the active profile: verify user actually has this profile in DB / cache
            if not has_profile(user, normalized_profile):
                self.raise_error(
                    f"User does not possess active profile '{normalized_profile}'",
                    code="profile_invalid",
                )
            active_profile = normalized_profile
        else:
            # Newly minted pre-registration token (active_profile=None)
            active_profile = None

        allowed = [normalize_profile_type(t) for t in self.allowed_profile_types()]
        if allowed and active_profile not in allowed:
            # Active profile mismatch with this specific auth class
            return (user, token, None)

        request.active_profile = active_profile
        user.active_profile = active_profile
        return (user, token, active_profile)

    def get_auth(self, result, holder_label):
        if result is None:
            return None
        user, token, profile_type = result
        if not profile_type:
            self.raise_profile_error(holder_label)
        token["active_profile"] = profile_type
        return (user, token)

    
    @staticmethod
    def raise_error(message= "profile", code=""):
        raise AuthenticationFailed(
            _(message), code=code
        )
    
    def raise_profile_error(self, holder=""):
        code = "profile_"
        if holder:
            holder += " "
            code = holder.replace(" ", "_").lower()

        self.raise_error(
            f"{holder}profile not found", 
            code=f"{code}missing"
        )


class CustomBusinessAgentsAuth(CustomJWtAuth):
    def allowed_profile_types(self):
        return [PROFILE_BUSINESS_ADMIN, PROFILE_BUSINESS_STAFF]

    def authenticate(self, request):
        result = super().custom_auth(request)
        return self.get_auth(result, "Business agents")


class CustomBStaffAuth(CustomJWtAuth):
    def allowed_profile_types(self):
        return [PROFILE_BUSINESS_STAFF]

    def authenticate(self, request):
        result = super().custom_auth(request)
        return self.get_auth(result, "Business staff")


class CustomDriverAuth(CustomJWtAuth):
    def allowed_profile_types(self):
        return [PROFILE_DRIVER]

    def authenticate(self, request):
        result = super().custom_auth(request)
        return self.get_auth(result, "Driver")
        

class CustomCustomerAuth(CustomJWtAuth):
    def allowed_profile_types(self):
        return [PROFILE_CUSTOMER]

    def authenticate(self, request):
        result = super().custom_auth(request)
        return self.get_auth(result, "Customer")


class CustomBAdminAuth(CustomJWtAuth):
    def allowed_profile_types(self):
        return [PROFILE_BUSINESS_ADMIN]

    def authenticate(self, request):
        result = super().custom_auth(request)
        return self.get_auth(result, "Business Admin")


class CustomAppAdminAuth(CustomJWtAuth):
    def allowed_profile_types(self):
        return [PROFILE_APP_ADMIN]

    def authenticate(self, request):
        result = super().custom_auth(request)
        return self.get_auth(result, "App Admin")
