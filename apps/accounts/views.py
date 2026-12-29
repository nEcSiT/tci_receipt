import logging
from django.contrib import messages
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError, PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.views import View
from django.views.generic import ListView, DetailView

from apps.accounts.decorators import permission_required, system_admin_required
from apps.accounts.models import User, Role, Permission, UserRole, RolePermission, PasswordResetToken, AdminRecoverySession
from apps.accounts.services import AuthService, AdminRecoveryService, UserService, RoleService, RolePermissionService
from apps.audit.models import AuditLog
from apps.core.utils.security import get_client_ip, increment_rate_limit, is_rate_limited

logger = logging.getLogger(__name__)


class LoginView(View):
    """Browser-based authentication view using TCI design identity."""

    def get(self, request):
        if request.user.is_authenticated:
            return redirect("core:dashboard")
        return render(request, "accounts/login.html", {
            "next": request.GET.get("next", ""),
        })

    def post(self, request):
        email = request.POST.get("email", "")
        password = request.POST.get("password", "")
        remember_me = request.POST.get("remember_me") == "on"
        requested_next = request.POST.get("next", "")
        next_url = requested_next if url_has_allowed_host_and_scheme(
            requested_next,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ) else reverse("core:dashboard")

        user, error = AuthService.authenticate_and_login(
            request, email=email, password=password, remember_me=remember_me
        )

        if error:
            return render(request, "accounts/login.html", {
                "error": error,
                "email": email,
                "next": next_url,
            }, status=400 if "inactive" in error.lower() else 401)

        return redirect(next_url)


class LogoutView(View):
    """Terminates session via POST and emits audit record."""

    def post(self, request):
        AuthService.logout(request)
        messages.info(request, "You have been logged out successfully.")
        return redirect("accounts:login")


class PasswordResetRequestView(View):
    """Initiates single-use password reset flow."""

    def get(self, request):
        return render(request, "accounts/password_reset_request.html")

    def post(self, request):
        client_ip = get_client_ip(request)
        rate_key = f"pwd-reset-req:{client_ip}"
        if is_rate_limited(rate_key, limit=10, timeout=600):
            return render(request, "accounts/password_reset_request.html", {
                "error": "Too many password reset requests. Please wait a few minutes and try again."
            }, status=429)

        email = request.POST.get("email", "")
        reset_url_base = request.build_absolute_uri("/password-reset/confirm/")
        success, raw_token = AuthService.request_password_reset(email, reset_url_base=reset_url_base)

        return render(request, "accounts/password_reset_sent.html", {"email": email})


class PasswordResetConfirmView(View):
    """Processes valid token and updates user password."""

    def get(self, request, token):
        return render(request, "accounts/password_reset_confirm.html", {"token": token})

    def post(self, request, token):
        new_password = request.POST.get("new_password", "")
        confirm_password = request.POST.get("confirm_password", "")

        if new_password != confirm_password:
            return render(request, "accounts/password_reset_confirm.html", {
                "token": token,
                "error": "Passwords do not match.",
            }, status=400)

        success, error = AuthService.confirm_password_reset(token, new_password)
        if not success:
            return render(request, "accounts/password_reset_confirm.html", {
                "token": token,
                "error": error,
            }, status=400)

        messages.success(request, "Your password has been reset successfully. Please sign in with your new password.")
        return redirect("accounts:login")


class AdminRecoveryInitiateView(View):
    """Initiates multi-factor recovery for the System Administrator."""

    def get(self, request):
        return render(request, "accounts/recovery_initiate.html")

    def post(self, request):
        client_ip = get_client_ip(request)
        rate_key = f"admin-rec-init:{client_ip}"
        if is_rate_limited(rate_key, limit=5, timeout=900):
            return render(request, "accounts/recovery_initiate.html", {
                "error": "Too many recovery attempts. Please wait 15 minutes before trying again."
            }, status=429)

        email = request.POST.get("email", "")
        session, email_otp, phone_otp, error = AdminRecoveryService.initiate_recovery(email)

        if error:
            return render(request, "accounts/recovery_initiate.html", {
                "error": error,
                "email": email,
            }, status=400)

        request.session["recovery_session_token"] = session.session_token
        return redirect("accounts:recovery_verify")


class AdminRecoveryVerifyView(View):
    """Verifies Email OTP followed by Phone OTP with brute-force defense."""

    def get(self, request):
        session_token = request.session.get("recovery_session_token")
        if not session_token:
            messages.error(request, "No active recovery session found.")
            return redirect("accounts:recovery_initiate")

        session = AdminRecoverySession.objects.filter(session_token=session_token).first()
        if not session or not session.is_valid:
            messages.error(request, "Recovery session has expired.")
            return redirect("accounts:recovery_initiate")

        return render(request, "accounts/recovery_verify.html", {
            "session": session,
        })

    def post(self, request):
        session_token = request.session.get("recovery_session_token")
        session = AdminRecoverySession.objects.filter(session_token=session_token).first()
        if not session or not session.is_valid:
            messages.error(request, "Recovery session expired.")
            return redirect("accounts:recovery_initiate")

        attempt_key = f"admin-rec-attempts:{session_token}"
        failed_attempts = cache.get(attempt_key, 0)
        if failed_attempts >= 4:
            session.is_completed = True
            session.save(update_fields=["is_completed"])
            request.session.pop("recovery_session_token", None)
            return render(request, "accounts/recovery_verify.html", {
                "session": session,
                "error": "Too many invalid attempts. This recovery session has been locked for security.",
            }, status=429)

        step = request.POST.get("step")
        otp = request.POST.get("otp", "")

        if step == "email":
            success, error = AdminRecoveryService.verify_email_otp(session_token, otp)
            if not success:
                increment_rate_limit(attempt_key, 900)
                return render(request, "accounts/recovery_verify.html", {
                    "session": session,
                    "error": error,
                }, status=400)
            messages.success(request, "Email OTP verified. Now enter your Phone OTP.")
            return redirect("accounts:recovery_verify")

        elif step == "phone":
            success, error = AdminRecoveryService.verify_phone_otp(session_token, otp)
            if not success:
                increment_rate_limit(attempt_key, 900)
                return render(request, "accounts/recovery_verify.html", {
                    "session": session,
                    "error": error,
                }, status=400)
            cache.delete(attempt_key)
            messages.success(request, "Verification complete! You may now set a new password.")
            return redirect("accounts:recovery_reset")

        return redirect("accounts:recovery_verify")


class AdminRecoveryResetView(View):
    """Final password reset step of the System Administrator recovery process."""

    def get(self, request):
        session_token = request.session.get("recovery_session_token")
        session = AdminRecoverySession.objects.filter(session_token=session_token).first()
        if not session or not session.is_ready_for_reset:
            messages.error(request, "Verification incomplete or session expired.")
            return redirect("accounts:recovery_initiate")

        return render(request, "accounts/recovery_reset.html")

    def post(self, request):
        session_token = request.session.get("recovery_session_token")
        new_password = request.POST.get("new_password", "")
        confirm_password = request.POST.get("confirm_password", "")

        if new_password != confirm_password:
            return render(request, "accounts/recovery_reset.html", {
                "error": "Passwords do not match.",
            }, status=400)

        success, error = AdminRecoveryService.complete_recovery(session_token, new_password)
        if not success:
            return render(request, "accounts/recovery_reset.html", {
                "error": error,
            }, status=400)

        # Clear session recovery keys
        request.session.pop("recovery_session_token", None)

        messages.success(request, "System Administrator password updated successfully. Please log in.")
        return redirect("accounts:login")


# ==============================================================================
# System User Management Views (Requires "user.manage" or System Administrator)
# ==============================================================================

class RoleListView(View):
    """Lists configurable roles and their assigned permissions."""

    def get(self, request):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not request.user.is_system_administrator:
            raise PermissionDenied("Only the System Administrator may manage role permissions.")

        roles = list(Role.objects.filter(is_active=True).exclude(name__in=[Role.SYSTEM_ADMINISTRATOR, Role.SYSTEM_USER]).prefetch_related("role_permissions__permission"))
        permissions = Permission.objects.all().order_by("code")
        for role in roles:
            role.assigned_permission_codes = {rp.permission.code for rp in role.role_permissions.all()}
        return render(request, "accounts/role_list.html", {
            "roles": roles,
            "permissions": permissions,
        })

    def post(self, request):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not request.user.is_system_administrator:
            raise PermissionDenied("Only the System Administrator may manage roles.")

        try:
            role = RoleService.create_role(
                actor=request.user,
                name=request.POST.get("name", ""),
                description=request.POST.get("description", ""),
            )
            messages.success(request, f"Role '{role.name}' was created successfully. You can now assign its permissions.")
        except ValidationError as exc:
            messages.error(request, str(exc))
        return redirect("accounts:role_list")


class RolePermissionUpdateView(View):
    """Updates permissions for a configurable role."""

    def post(self, request, role_id):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not request.user.is_system_administrator:
            raise PermissionDenied("Only the System Administrator may manage role permissions.")

        role = get_object_or_404(Role, id=role_id)
        if role.name in {Role.SYSTEM_ADMINISTRATOR, Role.SYSTEM_USER}:
            raise PermissionDenied("Protected system roles cannot be configured here.")
        permission_codes = request.POST.getlist("permissions")

        try:
            RolePermissionService.update_role_permissions(
                actor=request.user,
                role=role,
                permission_codes=permission_codes,
            )
            messages.success(request, f"Permissions for '{role.name}' were updated.")
        except ValidationError as exc:
            messages.error(request, str(exc))
        return redirect("accounts:role_list")


class UserListView(View):
    """Lists system users with search, role filters, and active state controls."""

    def get(self, request):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not (request.user.is_system_administrator or request.user.has_permission("user.manage")):
            raise PermissionDenied("You do not have permission to manage users.")

        query = request.GET.get("q", "").strip()
        status_filter = request.GET.get("status", "all")
        role_filter = request.GET.get("role", "all")

        users = User.objects.all().prefetch_related("user_roles__role")

        if query:
            users = users.filter(
                Q(first_name__icontains=query) |
                Q(last_name__icontains=query) |
                Q(email__icontains=query)
            )

        if status_filter == "active":
            users = users.filter(is_active=True)
        elif status_filter == "inactive":
            users = users.filter(is_active=False)

        if role_filter != "all":
            users = users.filter(user_roles__role__name=role_filter)

        roles = Role.objects.filter(is_active=True).exclude(name__in=[Role.SYSTEM_ADMINISTRATOR, Role.SYSTEM_USER])
        paginator = Paginator(users, 25)
        page_obj = paginator.get_page(request.GET.get("page", 1))

        return render(request, "accounts/user_list.html", {
            "users": page_obj,
            "page_obj": page_obj,
            "roles": roles,
            "query": query,
            "status_filter": status_filter,
            "role_filter": role_filter,
        })


class UserCreateView(View):
    """Creates a new System User."""

    def get(self, request):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not (request.user.is_system_administrator or request.user.has_permission("user.manage")):
            raise PermissionDenied("You do not have permission to create users.")

        roles = Role.objects.filter(is_active=True).exclude(name__in=[Role.SYSTEM_ADMINISTRATOR, Role.SYSTEM_USER])
        return render(request, "accounts/user_form.html", {
            "roles": roles,
            "is_create": True,
        })

    def post(self, request):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not (request.user.is_system_administrator or request.user.has_permission("user.manage")):
            raise PermissionDenied("You do not have permission to create users.")

        email = request.POST.get("email", "").strip()
        first_name = request.POST.get("first_name", "").strip()
        last_name = request.POST.get("last_name", "").strip()
        role_name = request.POST.get("role_name", "").strip()
        initial_password = request.POST.get("password", "").strip() or None
        send_invite = request.POST.get("send_invite") == "on"
        reset_url_base = request.build_absolute_uri("/password-reset/confirm/")
        login_url = request.build_absolute_uri("/login/")

        try:
            if initial_password:
                candidate = User(
                    email=email,
                    first_name=first_name,
                    last_name=last_name,
                )
                validate_password(initial_password, user=candidate)
            user = UserService.create_system_user(
                creator=request.user,
                email=email,
                first_name=first_name,
                last_name=last_name,
                role_name=role_name,
                initial_password=initial_password,
                send_invite=False,
            )
            if send_invite:
                invite_ok, invite_err = UserService.send_invite_email(
                    user=user,
                    role_name=role_name,
                    actor=request.user,
                    reset_url_base=reset_url_base,
                    login_url=login_url,
                )
                if invite_ok:
                    messages.success(
                        request,
                        f"System User '{user.full_name}' was created and a welcome setup email was sent to {user.email}.",
                    )
                else:
                    messages.warning(
                        request,
                        f"System User '{user.full_name}' was created, but the welcome email could not be sent ({invite_err}). You can resend it from the user's profile.",
                    )
            else:
                messages.success(request, f"System User '{user.full_name}' was created successfully.")
            return redirect("accounts:user_list")
        except (ValidationError, Exception) as e:
            roles = Role.objects.filter(is_active=True).exclude(name__in=[Role.SYSTEM_ADMINISTRATOR, Role.SYSTEM_USER])
            return render(request, "accounts/user_form.html", {
                "roles": roles,
                "is_create": True,
                "error": str(e),
                "form_data": request.POST,
            }, status=400)


class UserDetailView(View):
    """Inspects a single user, assigned roles, permissions, and recent audit activity."""

    def get(self, request, user_id):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not (request.user.is_system_administrator or request.user.has_permission("user.manage")):
            raise PermissionDenied("You do not have permission to view user details.")

        user = get_object_or_404(User, id=user_id)
        user_audit_logs = AuditLog.objects.filter(entity_type="User", entity_id=user.id)[:10]

        return render(request, "accounts/user_detail.html", {
            "target_user": user,
            "user_audit_logs": user_audit_logs,
        })


class UserEditView(View):
    """Edits a System User's details and role."""

    def get(self, request, user_id):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not (request.user.is_system_administrator or request.user.has_permission("user.manage")):
            raise PermissionDenied("You do not have permission to edit users.")

        user = get_object_or_404(User, id=user_id)
        roles = Role.objects.filter(is_active=True).exclude(name__in=[Role.SYSTEM_ADMINISTRATOR, Role.SYSTEM_USER])
        return render(request, "accounts/user_form.html", {
            "target_user": user,
            "roles": roles,
            "is_create": False,
        })

    def post(self, request, user_id):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not (request.user.is_system_administrator or request.user.has_permission("user.manage")):
            raise PermissionDenied("You do not have permission to edit users.")

        user = get_object_or_404(User, id=user_id)
        first_name = request.POST.get("first_name", "").strip()
        last_name = request.POST.get("last_name", "").strip()
        role_name = request.POST.get("role_name", "").strip()

        try:
            UserService.update_system_user(
                actor=request.user,
                user=user,
                first_name=first_name,
                last_name=last_name,
                role_name=role_name,
            )
            messages.success(request, f"User '{user.full_name}' updated successfully.")
            return redirect("accounts:user_detail", user_id=user.id)
        except (ValidationError, Exception) as e:
            roles = Role.objects.filter(is_active=True).exclude(name__in=[Role.SYSTEM_ADMINISTRATOR, Role.SYSTEM_USER])
            return render(request, "accounts/user_form.html", {
                "target_user": user,
                "roles": roles,
                "is_create": False,
                "error": str(e),
            }, status=400)


class UserToggleStatusView(View):
    """Soft deactivates or activates a system user."""

    def post(self, request, user_id):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not (request.user.is_system_administrator or request.user.has_permission("user.manage")):
            raise PermissionDenied("You do not have permission to toggle user status.")

        user = get_object_or_404(User, id=user_id)
        action = (request.POST.get("action") or "").strip()  # 'activate' or 'deactivate'
        reason = request.POST.get("reason", "")

        if action not in {"activate", "deactivate"}:
            messages.error(request, "Invalid action. Expected 'activate' or 'deactivate'.")
            return redirect("accounts:user_list")

        try:
            is_active = (action == "activate")
            UserService.toggle_user_status(actor=request.user, user=user, is_active=is_active, reason=reason)
            status_text = "activated" if is_active else "deactivated"
            messages.success(request, f"User '{user.full_name}' was successfully {status_text}.")
        except (ValidationError, Exception) as e:
            messages.error(request, str(e))

        return redirect("accounts:user_list")


class UserSendInviteView(View):
    """Resends a welcome/setup email with a 48-hour single-use password link."""

    def post(self, request, user_id):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        if not (request.user.is_system_administrator or request.user.has_permission("user.manage")):
            raise PermissionDenied("You do not have permission to send user invites.")

        target_user = get_object_or_404(User, id=user_id)
        if target_user.is_system_administrator:
            messages.error(request, "Cannot send a staff invite email to the System Administrator account.")
            return redirect("accounts:user_detail", user_id=target_user.id)

        ok, err = UserService.send_invite_email(
            user=target_user,
            actor=request.user,
            reset_url_base=request.build_absolute_uri("/password-reset/confirm/"),
            login_url=request.build_absolute_uri("/login/"),
        )
        if ok:
            messages.success(request, f"Welcome setup email sent to {target_user.email}.")
        else:
            messages.error(request, f"Could not send welcome email: {err}")
        return redirect("accounts:user_detail", user_id=target_user.id)
