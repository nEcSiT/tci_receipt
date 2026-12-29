import pytest
from django.core.exceptions import ValidationError
from django.utils import timezone
from datetime import timedelta
from apps.accounts.models import User, Role, UserRole, PasswordResetToken


def test_single_system_administrator_constraint(seed_data, system_admin):
    """Enforce Business Principle 1 & 5: Exactly one System Administrator exists."""
    second_user = User.objects.create_user(
        email="second_admin@tcihlc.org",
        password="ValidPassword123!",
        first_name="Second",
        last_name="Admin"
    )
    admin_role = Role.objects.get(name=Role.SYSTEM_ADMINISTRATOR)

    with pytest.raises(ValidationError, match="Exactly one System Administrator may exist"):
        UserRole.objects.create(user=second_user, role=admin_role)


def test_permission_checks(system_admin, system_user):
    """Verify fine-grained permission enforcement."""
    # System administrator has all permissions
    assert system_admin.has_permission("audit.view")
    assert system_admin.has_permission("contribution.create")

    # System user has default granted permissions
    assert system_user.has_permission("contribution.create")
    assert system_user.has_permission("requisition.view")

    # System user is denied ungranted permissions (e.g., audit.view, user.manage)
    assert not system_user.has_permission("audit.view")
    assert not system_user.has_permission("user.manage")


def test_deactivated_user_permission_denial(system_user):
    """Deactivated users must be denied permissions."""
    system_user.is_active = False
    system_user.save()
    assert not system_user.has_permission("contribution.create")


def test_password_reset_token_validity(system_user):
    """Expiring, single-use password reset tokens."""
    token = PasswordResetToken.objects.create(
        user=system_user,
        token_hash="sample_hash_123",
        expires_at=timezone.now() + timedelta(minutes=15)
    )
    assert token.is_valid is True

    # Mark as used
    token.is_used = True
    token.save()
    assert token.is_valid is False


def test_alternate_administrator_creation_paths_are_disabled(seed_data, system_admin):
    """No alternate Django staff/superuser path may create another administrator."""
    with pytest.raises(ValueError, match="superuser creation is disabled"):
        User.objects.create_superuser(
            email="second.superadmin@tcihlc.org",
            password="ValidPassword123!",
            first_name="Second",
            last_name="Administrator",
        )

    with pytest.raises(ValueError, match="staff/admin accounts are disabled"):
        User.objects.create_user(
            email="second.staff@tcihlc.org",
            password="ValidPassword123!",
            first_name="Second",
            last_name="Staff",
            is_staff=True,
        )

    assert User.objects.filter(is_staff=True).count() == 0
    assert UserRole.objects.filter(role__name=Role.SYSTEM_ADMINISTRATOR).count() == 1


def test_user_cannot_persist_django_staff_flag(system_admin):
    """Django's staff flag cannot be used as a second privileged identity."""
    system_admin.is_staff = True
    system_admin.save(update_fields=["is_staff"])
    system_admin.refresh_from_db()

    assert system_admin.is_staff is False
    assert system_admin.is_system_administrator is True


def test_system_admin_creates_custom_role_and_permissions(system_admin, seed_data):
    """Roles are created by the System Administrator and contain selected permissions."""
    from apps.accounts.services import RoleService, RolePermissionService

    role = RoleService.create_role(system_admin, "Finance Officer", "Handles finance operations")
    RolePermissionService.update_role_permissions(
        system_admin,
        role,
        ["contribution.create", "report.view"],
    )

    role.refresh_from_db()
    assert role.name == "Finance Officer"
    assert set(role.role_permissions.values_list("permission__code", flat=True)) == {
        "contribution.create", "report.view"
    }


def test_protected_roles_cannot_be_created_or_assigned(system_admin, seed_data):
    """Protected role names cannot be created or assigned to System Users."""
    from apps.accounts.services import RoleService, UserService

    with pytest.raises(ValidationError, match="reserved"):
        RoleService.create_role(system_admin, Role.SYSTEM_ADMINISTRATOR)
    with pytest.raises(ValidationError, match="reserved"):
        RoleService.create_role(system_admin, Role.SYSTEM_USER)

    custom_role = RoleService.create_role(system_admin, "Operations Officer")
    user = UserService.create_system_user(
        creator=system_admin,
        email="operations@tcihlc.org",
        first_name="Operations",
        last_name="Officer",
        role_name=custom_role.name,
        initial_password="SecurePassword123!",
    )
    assert user.user_roles.filter(role=custom_role).exists()


def test_system_administrator_cannot_be_edited_as_system_user(system_admin):
    from apps.accounts.services import UserService

    with pytest.raises(ValidationError, match="protected System Administrator"):
        UserService.update_system_user(
            actor=system_admin,
            user=system_admin,
            first_name="Changed",
            last_name="Admin",
            role_name="Finance Officer",
        )


def test_admin_recovery_sends_otp_to_recovery_email(system_admin, mailoutbox, settings):
    from apps.accounts.services import AdminRecoveryService

    settings.SYSTEM_ADMIN_RECOVERY_EMAIL = "recovery-box@tcihlc.org"
    session, email_otp, _, error = AdminRecoveryService.initiate_recovery(system_admin.email)

    assert error is None
    assert session is not None
    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == ["recovery-box@tcihlc.org"]
    assert email_otp in mailoutbox[0].body


def test_admin_recovery_falls_back_to_admin_email_when_unset(system_admin, mailoutbox, settings):
    from apps.accounts.services import AdminRecoveryService

    settings.SYSTEM_ADMIN_RECOVERY_EMAIL = ""
    session, _, _, error = AdminRecoveryService.initiate_recovery(system_admin.email)

    assert error is None
    assert session is not None
    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == [system_admin.email]


def test_welcome_invite_email_sets_up_account_without_plaintext_password(system_admin, seed_data, mailoutbox):
    from apps.accounts.services import AuthService, RoleService, UserService

    role = RoleService.create_role(system_admin, "Treasurer")
    user = UserService.create_system_user(
        creator=system_admin,
        email="treasurer@tcihlc.org",
        first_name="Ama",
        last_name="Mensah",
        role_name=role.name,
        send_invite=True,
        reset_url_base="https://tcireceipt.example/password-reset/confirm/",
        login_url="https://tcireceipt.example/login/",
    )

    assert len(mailoutbox) == 1
    msg = mailoutbox[0]
    assert msg.to == ["treasurer@tcihlc.org"]
    assert "Welcome to TCI HLC Finance" in msg.subject
    assert "Treasurer" in msg.body
    assert "password:" not in msg.body.lower()
    assert "https://tcireceipt.example/password-reset/confirm/" in msg.body

    token = msg.body.split("/password-reset/confirm/")[1].split("/")[0]
    ok, err = AuthService.confirm_password_reset(token, "NewStrongPass2026!")
    assert ok is True
    assert err is None
    user.refresh_from_db()
    assert user.check_password("NewStrongPass2026!") is True


def test_user_create_view_sends_invite_and_handles_smtp_failure(client, system_admin, seed_data, mailoutbox):
    from unittest.mock import patch
    from apps.accounts.services import RoleService

    role = RoleService.create_role(system_admin, "Accountant")
    client.force_login(system_admin)

    resp = client.post(
        "/accounts/users/create/",
        {
            "first_name": "Kofi",
            "last_name": "Boateng",
            "email": "kofi@tcihlc.org",
            "role_name": role.name,
            "send_invite": "on",
        },
        follow=True,
    )
    assert resp.status_code == 200
    assert User.objects.filter(email="kofi@tcihlc.org").exists()
    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == ["kofi@tcihlc.org"]
    assert "welcome setup email was sent" in resp.content.decode().lower()

    # Resend invite route works for staff user, blocked for system admin
    kofi = User.objects.get(email="kofi@tcihlc.org")
    resend_resp = client.post(f"/accounts/users/{kofi.id}/send-invite/", follow=True)
    assert resend_resp.status_code == 200
    assert len(mailoutbox) == 2

    admin_resp = client.post(f"/accounts/users/{system_admin.id}/send-invite/", follow=True)
    assert admin_resp.status_code == 200
    assert len(mailoutbox) == 2

    # SMTP failure during create still creates user and shows warning
    with patch("apps.accounts.services.send_mail", side_effect=OSError("SMTP down")):
        fail_resp = client.post(
            "/accounts/users/create/",
            {
                "first_name": "Yaa",
                "last_name": "Asantewaa",
                "email": "yaa@tcihlc.org",
                "role_name": role.name,
                "send_invite": "on",
            },
            follow=True,
        )
    assert fail_resp.status_code == 200
    assert User.objects.filter(email="yaa@tcihlc.org").exists()
    assert "welcome email could not be sent" in fail_resp.content.decode().lower()


def test_remember_me_sets_24_hour_session_expiry_and_login_renders_toggle(client, system_admin, settings):
    get_resp = client.get("/login/")
    assert get_resp.status_code == 200
    html = get_resp.content.decode()
    assert "Stay signed in for 24 hours" in html
    assert "2 weeks" not in html
    assert "password-toggle.js" in html

    post_resp = client.post(
        "/login/",
        {
            "email": settings.SYSTEM_ADMIN_EMAIL,
            "password": settings.SYSTEM_ADMIN_INITIAL_PASSWORD,
            "remember_me": "on",
        },
    )
    assert post_resp.status_code == 302
    assert client.session.get_expiry_age() <= 86400
    assert client.session.get_expiry_age() > 86300
