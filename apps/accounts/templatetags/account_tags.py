from django import template

register = template.Library()


def _check_user_perm(user, perm_code: str) -> bool:
    if not user or not user.is_authenticated or not getattr(user, "is_active", False):
        return False
    cached_admin = getattr(user, "_request_is_admin", None)
    if cached_admin is True:
        return True
    cached_perms = getattr(user, "_request_perm_codes", None)
    if cached_perms is not None:
        return perm_code in cached_perms or "admin" in cached_perms
    return user.has_permission(perm_code)


@register.filter(name="has_perm")
def has_perm(user, perm_code: str) -> bool:
    """Template filter to test if an authenticated user has the given permission code."""
    return _check_user_perm(user, perm_code)


@register.simple_tag(takes_context=True)
def user_has_perm(context, perm_code: str) -> bool:
    """Template tag to test permission code directly against request user."""
    request = context.get("request")
    if not request or not hasattr(request, "user"):
        return False
    return _check_user_perm(request.user, perm_code)
