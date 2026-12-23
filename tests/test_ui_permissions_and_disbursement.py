from decimal import Decimal
import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.urls import reverse
from apps.accounts.models import Permission, Role, RolePermission, User, UserRole
from apps.audit.models import AuditLog
from apps.notifications.models import Notification
from apps.requisitions.models import RequisitionDisbursement, RequisitionStatus
from apps.requisitions.services import StaffService
from tests.test_m7_assignment import pending, reviewer


def _user_with_perms(email, perm_codes):
    role = Role.objects.create(name=f"Role {email}")
    for code in perm_codes:
        perm, _ = Permission.objects.get_or_create(code=code, defaults={"name": code})
        RolePermission.objects.create(role=role, permission=perm)
    user = User.objects.create_user(email=email, password="ValidPassword123!")
    UserRole.objects.create(user=user, role=role)
    return user


def test_sidebar_hides_ungranted_sections_and_admin_header(client, seed_data):
    user = _user_with_perms("minimal@tcihlc.org", ["requisition.view"])
    client.force_login(user)

    resp = client.get(reverse("core:dashboard"))
    assert resp.status_code == 200
    html = resp.content.decode()

    # Granted section & shortcut visible
    assert reverse("requisitions:queue") in html
    assert "Operational Shortcuts" in html

    # Ungranted sections and Administration header hidden
    assert reverse("contributions:contribution_list") not in html
    assert reverse("contributions:welfare_overview") not in html
    assert reverse("receipts:receipt_list") not in html
    assert reverse("members:member_list") not in html
    assert reverse("reports:payment_summary") not in html
    assert reverse("accounts:user_list") not in html
    assert reverse("audit:log_list") not in html
    assert '<div class="nav-section-title">Administration</div>' not in html

    # User with zero permissions sees neither Operational Shortcuts nor Administration
    empty_user = _user_with_perms("noperm@tcihlc.org", [])
    client.force_login(empty_user)
    empty_html = client.get(reverse("core:dashboard")).content.decode()
    assert "Operational Shortcuts" not in empty_html
    assert '<div class="nav-section-title">Administration</div>' not in empty_html


def test_meaningful_403_page_rendered_instead_of_404(client, seed_data):
    user = _user_with_perms("noreceipt@tcihlc.org", ["requisition.view"])
    client.force_login(user)

    resp = client.get(reverse("contributions:contribution_list"))
    assert resp.status_code == 403
    html = resp.content.decode()
    assert "Access Restricted" in html
    assert "You do not have permission to view contributions." in html
    assert "Return to Dashboard" in html


def test_meaningful_404_page_rendered(client, seed_data, settings):
    settings.DEBUG = False
    settings.ALLOWED_HOSTS = ["testserver"]
    user = _user_with_perms("viewer404@tcihlc.org", ["requisition.view"])
    client.force_login(user)

    resp = client.get("/this-route-does-not-exist/")
    assert resp.status_code == 404
    html = resp.content.decode()
    assert "We couldn&rsquo;t find that page" in html
    assert "Return to Dashboard" in html


def test_login_page_uses_background_image_with_dark_overlay(client):
    resp = client.get(reverse("accounts:login"))
    assert resp.status_code == 200
    html = resp.content.decode()
    assert "_03A4352.jpg" in html
    assert "linear-gradient(rgba(1, 19, 69, 0.62)" in html


def test_requisition_disburse_button_and_workflow(client, seed_data, django_capture_on_commit_callbacks):
    admin1 = _user_with_perms("approver1@tcihlc.org", ["admin"])
    disburse_staff = _user_with_perms("disburse_staff@tcihlc.org", ["requisition.view"])
    req = pending()
    StaffService.start_working(admin1, req.pk)
    StaffService.decide(admin1, req.pk, "APPROVED", amount="100.00")

    # User without requisition.disburse cannot see button or disburse
    client.force_login(disburse_staff)
    detail_url = reverse("requisitions:detail", args=[req.pk])
    resp = client.get(detail_url)
    assert resp.status_code == 200
    assert "Mark as Disbursed" not in resp.content.decode()

    with pytest.raises(PermissionDenied):
        StaffService.disburse(disburse_staff, req.pk, amount="100.00", method="CASH")

    # Grant requisition.disburse and verify button + disbursement flow
    disburse_perm = Permission.objects.get(code="requisition.disburse")
    RolePermission.objects.create(
        role=disburse_staff.user_roles.first().role,
        permission=disburse_perm,
    )

    resp = client.get(detail_url)
    assert resp.status_code == 200
    assert "Mark as Disbursed" in resp.content.decode()

    # Over-disbursement fails validation cleanly
    bad_resp = client.post(detail_url, {
        "action": "DISBURSED",
        "amount": "150.00",
        "method": "MOBILE_MONEY",
        "recipient_name": "Ama Boateng",
    })
    assert bad_resp.status_code == 302
    req.refresh_from_db()
    assert req.status == RequisitionStatus.PENDING_DISBURSEMENT
    assert req.disbursements.count() == 0

    # Valid disbursement transitions status to DISBURSED, logs audit & notification
    with django_capture_on_commit_callbacks(execute=True):
        post_resp = client.post(detail_url, {
            "action": "DISBURSED",
            "amount": "100.00",
            "method": "MOBILE_MONEY",
            "recipient_name": "Ama Boateng",
            "recipient_phone": "0241234567",
            "transaction_reference": "MOMO-12345",
            "remarks": "Paid in full",
        })
    assert post_resp.status_code == 302
    req.refresh_from_db()
    assert req.status == RequisitionStatus.DISBURSED
    assert req.disbursed_amount == Decimal("100.00")
    assert RequisitionDisbursement.objects.filter(requisition=req, transaction_reference="MOMO-12345").count() == 1
    assert AuditLog.objects.filter(entity_id=req.pk, action="REQUISITION_DISBURSED").count() == 1
    assert Notification.objects.filter(related_record_id=req.pk, notification_type="REQUISITION_DISBURSED").count() == 1

    # Idempotent retry does not duplicate disbursement
    StaffService.disburse(disburse_staff, req.pk, amount="100.00", method="MOBILE_MONEY")
    assert req.disbursements.count() == 1

    # Disbursement history visible and button hidden once disbursed
    final_html = client.get(detail_url).content.decode()
    assert "Mark as Disbursed" not in final_html
    assert "MOMO-12345" in final_html
    assert "Disbursement History" in final_html


def test_disbursement_rejects_non_approved_status():
    actor = _user_with_perms(
        "early_disburse@tcihlc.org",
        ["requisition.view", "requisition.review", "requisition.disburse"],
    )
    req = pending()
    StaffService.start_working(actor, req.pk)
    with pytest.raises(ValidationError):
        StaffService.disburse(actor, req.pk, amount="50.00", method="CASH")
