from authflow.permissions import IsAppAdmin

# Leave as None to allow all AppAdmin roles for now.
# To restrict support access or assignment later, set to a tuple of AppAdmin.Role values,
# e.g. (AppAdmin.Role.OWNER, AppAdmin.Role.ADMIN, AppAdmin.Role.SUPERVISOR, AppAdmin.Role.SUPPORT).
ALLOWED_SUPPORT_ADMIN_ROLES: tuple[str, ...] | None = None
ASSIGNABLE_SUPPORT_ADMIN_ROLES: tuple[str, ...] | None = None


class IsSupportAppAdmin(IsAppAdmin):
    """
    AppAdmin permission for support endpoints.
    All AppAdmin roles are allowed by default, with a hook to restrict by role
    via `view.allowed_admin_roles`, `self.allowed_roles`, or `ALLOWED_SUPPORT_ADMIN_ROLES`.
    """

    allowed_roles: tuple[str, ...] | None = None

    def has_permission(self, request, view):
        if not super().has_permission(request, view):
            return False

        roles = getattr(view, "allowed_admin_roles", None)
        if roles is None:
            roles = (
                self.allowed_roles
                if self.allowed_roles is not None
                else ALLOWED_SUPPORT_ADMIN_ROLES
            )

        if not roles:
            return True

        app_admin = getattr(request.user, "app_admin", None)
        return bool(app_admin and app_admin.role in roles)
