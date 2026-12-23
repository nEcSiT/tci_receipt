import uuid
import pytest
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import Client

from apps.accounts.models import Role, User, UserRole, Permission, RolePermission, AdminRecoverySession
from apps.accounts.services import AdminRecoveryService
from apps.contributions.models import ContributionType
from apps.members.models import Member, MemberStatus, TemporaryContributor, TemporaryContributorStatus
from apps.notifications.services import NotificationTemplateService
from apps.receipts.models import Receipt
from apps.receipts.services import ReceiptService
from apps.requisitions.uploads import validate_upload
from django.core.files.uploadedfile import SimpleUploadedFile


@pytest.fixture(autouse=True)
def clear_test_cache():
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def unprivileged_user(db):
    user = User.objects.create_user(
        email="unprivileged@tcihlc.org",
        password="ValidPassword123!",
        first_name="Plain",
        last_name="User",
    )
    role = Role.objects.create(name="Guest Staff", description="No permissions")
    UserRole.objects.create(user=user, role=role)
    return user


def test_member_search_api_unauthorized_access_blocked(seed_data, unprivileged_user, system_user):
    """Member search JSON endpoint rejects unauthenticated and unauthorized users."""
    client = Client()

    # Anonymous user -> 401
    resp = client.get("/contributions/members/search/?q=Ni")
    assert resp.status_code == 401

    # Authenticated user without contribution permissions -> 403
    client.force_login(unprivileged_user)
    resp = client.get("/contributions/members/search/?q=Ni")
    assert resp.status_code == 403

    # Authenticated user with contribution.create -> 200
    client.force_login(system_user)
    resp = client.get("/contributions/members/search/?q=Ni")
    assert resp.status_code == 200


def test_temporary_contributor_action_unauthorized_blocked(seed_data, unprivileged_user):
    """Unauthorized users cannot POST to TemporaryContributorActionView."""
    tc = TemporaryContributor.objects.create(
        phone_number="0249998888",
        status=TemporaryContributorStatus.UNVERIFIED,
    )
    client = Client()
    client.force_login(unprivileged_user)

    resp = client.post(f"/members/temporary/{tc.id}/action/", {"action": "under_review"})
    assert resp.status_code == 403


def test_template_format_spec_and_attribute_injection_blocked(seed_data):
    """Format specifiers, conversion flags, and attribute access in templates are rejected."""
    # Format specifier (DoS / memory exhaustion vector)
    with pytest.raises(ValidationError) as exc1:
        NotificationTemplateService.validate_template_body(
            "Dear {first_name:1000000000s}, thank you for your contribution!"
        )
    assert "Format specifiers and conversion modifiers are not allowed" in str(exc1.value)

    # Conversion flag
    with pytest.raises(ValidationError) as exc2:
        NotificationTemplateService.validate_template_body(
            "Dear {first_name!r}, thank you for your contribution!"
        )
    assert "Format specifiers and conversion modifiers are not allowed" in str(exc2.value)

    # Attribute access
    with pytest.raises(ValidationError) as exc3:
        NotificationTemplateService.validate_template_body(
            "Dear {first_name.__class__}, thank you for your contribution!"
        )
    assert "Attribute and index lookups are not allowed" in str(exc3.value)


def test_admin_recovery_verify_rate_limiting_and_lockout(seed_data, system_admin):
    """Recovery session locks after 5 invalid OTP attempts."""
    session, _, _, _ = AdminRecoveryService.initiate_recovery(system_admin.email)
    client = Client()
    session_data = client.session
    session_data["recovery_session_token"] = session.session_token
    session_data.save()

    # 4 invalid attempts
    for _ in range(4):
        resp = client.post("/recovery/verify/", {"step": "email", "otp": "000000"})
        assert resp.status_code == 400

    # 5th attempt triggers lockout
    resp = client.post("/recovery/verify/", {"step": "email", "otp": "000000"})
    assert resp.status_code == 429
    assert "locked for security" in resp.content.decode()

    # Session is marked completed/locked in database
    session.refresh_from_db()
    assert session.is_completed is True


def test_password_reset_rate_limiting(seed_data):
    """Password reset request rate-limiting blocks repeated spamming."""
    client = Client()
    for _ in range(10):
        resp = client.post("/password-reset/", {"email": "user@tcihlc.org"})
        assert resp.status_code == 200

    # 11th attempt is rate-limited
    resp = client.post("/password-reset/", {"email": "user@tcihlc.org"})
    assert resp.status_code == 429
    assert "Too many password reset requests" in resp.content.decode()


def test_receipt_access_rate_limiting(seed_data, system_admin):
    """Receipt access portal rate limits excessive requests."""
    from apps.contributions.models import Contribution, EntryMethod, PaymentMode
    c_type = ContributionType.objects.get(name="Tithe")
    member = Member.objects.create(
        first_name="Rate",
        last_name="LimitTest",
        member_number="MEM-RL001",
        status=MemberStatus.ACTIVE,
    )
    contrib = Contribution.objects.create(
        contribution_type=c_type,
        amount=100,
        currency="GHS",
        payment_mode=PaymentMode.CASH,
        entry_method=EntryMethod.MANUAL,
        recorded_by=system_admin,
        member=member,
    )
    receipt = Receipt.objects.create(
        contribution=contrib,
        generated_by_user=system_admin,
        pdf_storage_key="receipts/2026/11/sample.pdf",
    )
    token = ReceiptService.generate_secure_access_token(receipt)

    client = Client()
    # Populate cache up to the threshold
    cache.set("receipt-access:127.0.0.1", 60, 300)

    resp = client.get(f"/receipts/access/{token}/")
    assert resp.status_code == 429
    assert "Too many receipt access attempts" in resp.content.decode()


def test_logout_requires_post(seed_data, system_user):
    """LogoutView rejects GET (CSRF-able) and logs out only on POST."""
    client = Client()
    client.force_login(system_user)

    get_resp = client.get("/logout/")
    assert get_resp.status_code == 405
    assert "_auth_user_id" in client.session

    post_resp = client.post("/logout/")
    assert post_resp.status_code == 302
    assert "_auth_user_id" not in client.session


def test_ussd_gateway_does_not_autoconfirm_without_flag_and_handles_bad_amount(seed_data):
    """USSD HTTP gateway does not auto-confirm contributions unless USSD_SIMULATE_SUCCESS=True and handles bad amounts."""
    from apps.contributions.models import Contribution, PaymentTransaction, PaymentTransactionStatus
    from apps.contributions.services import UssdService
    from django.test import override_settings

    client = Client()
    with override_settings(DEBUG=True, USSD_SIMULATE_SUCCESS=False):
        resp = client.get("/contributions/ussd/", {"sessionId": "s-nosim", "phoneNumber": "0241119999", "text": "1*75*1"})
        assert resp.status_code == 200
        assert resp.content.decode().startswith("END Payment prompt sent")
        assert Contribution.objects.filter(amount=75).count() == 0
        assert PaymentTransaction.objects.filter(transaction_phone="0241119999", status=PaymentTransactionStatus.PENDING).exists()

    # Malformed amount on confirmation step returns prompt instead of 500
    bad_res = UssdService.handle_request(session_id="s-bad", phone_number="0241119999", text="1*notanumber*1")
    assert bad_res["is_terminal"] is False
    assert "Invalid amount" in bad_res["message"]


def test_automatic_payment_normalized_merchant_and_duplicate_guard(seed_data):
    """Normalized merchant phone (+233 vs 024) is quarantined and duplicate reference+type is blocked."""
    from decimal import Decimal
    from apps.contributions.models import Contribution
    from apps.contributions.providers.base import PaymentStatus
    from apps.contributions.services import AutomaticPaymentService

    # +233240000000 matches default merchant 0240000000
    merchant_res = AutomaticPaymentService.process_payment_confirmation(
        provider_reference="MERCH-NORM-001",
        transaction_phone="+233240000000",
        amount=Decimal("500.00"),
        contribution_type_name="Tithe",
        status=PaymentStatus.SUCCESSFUL,
    )
    assert merchant_res["status"] == "MERCHANT_TRANSACTION"
    assert merchant_res["contribution"] is None

    # Duplicate reference + type blocked atomically
    first = AutomaticPaymentService.process_payment_confirmation(
        provider_reference="DUP-REF-100",
        transaction_phone="0247654321",
        amount=Decimal("50.00"),
        contribution_type_name="Tithe",
        status=PaymentStatus.SUCCESSFUL,
    )
    assert first["status"] == "SUCCESSFUL"
    second = AutomaticPaymentService.process_payment_confirmation(
        provider_reference="DUP-REF-100",
        transaction_phone="0247654321",
        amount=Decimal("50.00"),
        contribution_type_name="Tithe",
        status=PaymentStatus.SUCCESSFUL,
    )
    assert second["status"] == "DUPLICATE"
    assert Contribution.objects.filter(reference_number="DUP-REF-100").count() == 1


def test_admin_recovery_sends_phone_otp_via_sms(seed_data, system_admin):
    """AdminRecoveryService dispatches the phone OTP via configured SMS provider."""
    from django.test import override_settings
    from apps.notifications.providers.factory import get_sms_provider, set_sms_provider_instance
    from apps.notifications.providers.mock import MockSmsProvider

    mock_sms = MockSmsProvider()
    set_sms_provider_instance(mock_sms)
    try:
        with override_settings(SYSTEM_ADMIN_RECOVERY_PHONE="+233200000001"):
            session, email_otp, phone_otp, err = AdminRecoveryService.initiate_recovery(system_admin.email)
            assert err is None
            assert session is not None
            assert len(mock_sms.sent_messages) == 1
            assert mock_sms.sent_messages[0]["recipient_phone"] == "+233200000001"
            assert phone_otp in mock_sms.sent_messages[0]["message"]
    finally:
        set_sms_provider_instance(None)


def test_stage2_member_rbac_and_dashboard_visibility(seed_data, unprivileged_user, system_user):
    """Unprivileged users get 403 on member/merge/temporary views and see no restricted data on dashboard."""
    member = Member.objects.create(
        first_name="Hidden",
        last_name="Member",
        member_number="MEM-RBAC1",
        status=MemberStatus.ACTIVE,
    )
    client = Client()
    client.force_login(unprivileged_user)

    for url in [
        "/members/",
        f"/members/{member.id}/",
        "/members/temporary/",
        "/members/merges/",
    ]:
        resp = client.get(url)
        assert resp.status_code == 403, f"Expected 403 for {url}, got {resp.status_code}"

    # Dashboard still loads (200) but hides restricted sections & nav link
    dash = client.get("/dashboard/")
    assert dash.status_code == 200
    assert dash.context["can_view_contributions"] is False
    assert dash.context["can_view_requisitions"] is False
    assert dash.context["can_view_audit"] is False
    assert list(dash.context["recent_activities"]) == []
    assert list(dash.context["pending_requisitions"]) == []
    assert b'href="/members/"' not in dash.content
    assert b"unpkg.com/htmx" not in dash.content


def test_stage2_temporary_contributor_direct_link_restricted_to_admin(seed_data, system_admin):
    """Non-admin users cannot bypass approval workflow via direct action='link'."""
    tc = TemporaryContributor.objects.create(
        phone_number="0245551111",
        status=TemporaryContributorStatus.UNVERIFIED,
    )
    target = Member.objects.create(
        first_name="Target",
        last_name="Member",
        member_number="MEM-LINK1",
        status=MemberStatus.ACTIVE,
    )
    editor = User.objects.create_user(
        email="editor_stage2@tcihlc.org",
        password="ValidPassword123!",
        first_name="Ed",
        last_name="Itor",
    )
    role = Role.objects.create(name="Member Editor Stage2")
    perm = Permission.objects.get(code="member.edit")
    RolePermission.objects.create(role=role, permission=perm, assigned_by=system_admin)
    UserRole.objects.create(user=editor, role=role)

    client = Client()
    client.force_login(editor)
    resp = client.post(
        f"/members/temporary/{tc.id}/action/",
        {"action": "link", "target_member_id": str(target.id)},
    )
    assert resp.status_code == 403
    tc.refresh_from_db()
    assert tc.status == TemporaryContributorStatus.UNVERIFIED


def test_stage2_welfare_invalid_date_filters_return_400(seed_data, system_admin):
    """Malformed date_from / date_to query params return 400 with clean message instead of 500."""
    client = Client()
    client.force_login(system_admin)
    resp = client.get("/contributions/welfare/", {"date_from": "not-a-date"})
    assert resp.status_code == 400
    assert "Invalid" in resp.content.decode()
    assert "date_from" in resp.content.decode()
    assert "YYYY-MM-DD" in resp.content.decode()


def test_stage2_excel_upload_size_and_row_limits(seed_data, system_admin):
    """Both member import and bulk contribution Excel parsers enforce row and size caps."""
    import io
    import openpyxl
    from django.test import override_settings
    from apps.contributions.services import BulkContributionService
    from apps.members.services import MemberImportService

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["First Name", "Last Name", "Phone Number"])
    for i in range(4):
        ws.append([f"First{i}", f"Last{i}", f"024000000{i}"])
    buf = io.BytesIO()
    wb.save(buf)

    with override_settings(EXCEL_MAX_ROWS=2):
        buf.seek(0)
        with pytest.raises(ValidationError, match="maximum allowed limit of 2 rows"):
            MemberImportService.parse_and_validate_file(buf, actor=system_admin)
        buf.seek(0)
        with pytest.raises(ValidationError, match="maximum allowed limit of 2 rows"):
            BulkContributionService.parse_excel(buf, actor=system_admin)

    with override_settings(EXCEL_MAX_UPLOAD_BYTES=50):
        buf.seek(0)
        with pytest.raises(ValidationError, match="maximum allowed size"):
            MemberImportService.parse_and_validate_file(buf, actor=system_admin)
        buf.seek(0)
        with pytest.raises(ValidationError, match="maximum allowed size"):
            BulkContributionService.parse_excel(buf, actor=system_admin)


def test_stage2_csv_formula_injection_sanitized():
    """CSV export neutralizes formula-leading characters without mangling numbers."""
    from apps.reports.services import ReportService
    csv_text = ReportService.export_to_csv(
        ["Name", "Note", "Amount"],
        [["=cmd|' /C calc'!A0", "+1234", 50.0], ["@evil", "-test", 10]],
    )
    assert "'=cmd|' /C calc'!A0" in csv_text
    assert "'+1234" in csv_text
    assert "'@evil" in csv_text
    assert "'-test" in csv_text


def test_stage2_user_create_password_validation_and_toggle_action_guard(seed_data, system_admin, system_user):
    """UserCreateView validates initial_password and UserToggleStatusView rejects unknown actions."""
    client = Client()
    client.force_login(system_admin)

    role = UserRole.objects.filter(user=system_user).first().role
    weak_resp = client.post("/users/create/", {
        "email": "weakpwd@tcihlc.org",
        "first_name": "Weak",
        "last_name": "Pass",
        "role_name": role.name,
        "password": "123",
    })
    assert weak_resp.status_code == 400
    assert not User.objects.filter(email="weakpwd@tcihlc.org").exists()

    bad_toggle = client.post(f"/users/{system_user.id}/toggle-status/", {"action": "bogus"})
    assert bad_toggle.status_code == 302
    system_user.refresh_from_db()
    assert system_user.is_active is True


def test_stage2_get_client_ip_trusted_proxy_and_seed_member_view(seed_data):
    """get_client_ip ignores X-Forwarded-For unless enabled and respects TRUSTED_PROXY_COUNT."""
    from django.test import RequestFactory, override_settings
    from apps.core.utils.security import get_client_ip

    rf = RequestFactory()
    req = rf.get("/", REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="1.2.3.4, 5.6.7.8")

    with override_settings(USE_X_FORWARDED_FOR=False):
        assert get_client_ip(req) == "10.0.0.1"
    with override_settings(USE_X_FORWARDED_FOR=True, TRUSTED_PROXY_COUNT=1):
        assert get_client_ip(req) == "5.6.7.8"
    with override_settings(USE_X_FORWARDED_FOR=True, TRUSTED_PROXY_COUNT=2):
        assert get_client_ip(req) == "1.2.3.4"

    assert Permission.objects.filter(code="member.view").exists()
