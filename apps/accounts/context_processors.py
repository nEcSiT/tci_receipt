def permissions_context(request):
    """Provides user permissions and administrative role flags to templates (cached on request.user)."""
    if not hasattr(request, "user") or not request.user.is_authenticated:
        return {
            "user_permissions": set(),
            "is_system_administrator": False,
            "has_admin_permission": False,
        }

    user = request.user
    is_admin = getattr(user, "_request_is_admin", None)
    if is_admin is None:
        is_admin = user.is_system_administrator
        user._request_is_admin = is_admin

    perm_codes = getattr(user, "_request_perm_codes", None)
    has_admin_perm = getattr(user, "_request_has_admin_perm", None)
    if perm_codes is None or has_admin_perm is None:
        if not user.is_active:
            perm_codes = set()
            has_admin_perm = False
        elif is_admin:
            from apps.accounts.models import Permission
            perm_codes = set(Permission.objects.values_list("code", flat=True))
            has_admin_perm = True
        else:
            from apps.accounts.models import Permission, RolePermission
            raw_codes = set(
                RolePermission.objects.filter(
                    role__user_roles__user=user,
                    role__is_active=True,
                ).values_list("permission__code", flat=True)
            )
            has_admin_perm = "admin" in raw_codes
            if has_admin_perm:
                perm_codes = set(Permission.objects.values_list("code", flat=True))
            else:
                perm_codes = raw_codes
        user._request_perm_codes = perm_codes
        user._request_has_admin_perm = has_admin_perm

    return {
        "user_permissions": perm_codes,
        "is_system_administrator": is_admin,
        "has_admin_permission": has_admin_perm,
    }
