from pathlib import Path
from django.urls import reverse
from apps.accounts.models import RolePermission, Permission
from apps.notifications.models import Notification, NotificationType, NotificationStatus


def test_notification_list_view(client, system_user):
    url = reverse("notifications:notification_list")

    # Anonymous user redirected
    response = client.get(url)
    assert response.status_code == 302

    # Authentication alone does not grant access to notification history
    client.force_login(system_user)
    assert client.get(url).status_code == 403
    role = system_user.user_roles.first().role
    RolePermission.objects.create(role=role, permission=Permission.objects.get(code="notification.view"))
    Notification.objects.create(
        notification_type=NotificationType.THANK_YOU,
        recipient_phone="+233200000002",
        channel="SMS",
        status=NotificationStatus.SENT,
        message="Thank you for your generous contribution.",
    )
    response = client.get(url)
    assert response.status_code == 200
    assert "System Notifications" in response.content.decode()
    assert "+233200000002" in response.content.decode()


def test_reports_routing(client, system_user):
    # Direct /reports/ URL routes to payment summary
    client.force_login(system_user)
    role = system_user.user_roles.first().role
    report_perm = Permission.objects.get(code="report.view")
    RolePermission.objects.create(role=role, permission=report_perm)

    response = client.get("/reports/")
    assert response.status_code == 200
    assert "Contributions by Payment Method" in response.content.decode()


def test_fixed_sidebar_nested_flyout_navigation_for_admin(client, seed_data, system_admin):
    client.force_login(system_admin)

    # Visiting Welfare marks Contributions parent and Welfare Overview child active
    resp = client.get(reverse("contributions:welfare_overview"))
    assert resp.status_code == 200
    html = resp.content.decode()

    assert 'class="nav-item-group is-expanded"' in html
    for expected_href in [
        reverse("contributions:contribution_list"),
        reverse("contributions:contribution_create"),
        reverse("contributions:bulk_entry"),
        reverse("contributions:bulk_upload"),
        reverse("contributions:welfare_overview"),
        reverse("receipts:receipt_list"),
        reverse("receipts:receipt_verify"),
        reverse("members:member_list"),
        reverse("members:member_create"),
        reverse("members:member_import"),
        reverse("members:temporary_list"),
        reverse("members:linking_request_list"),
        reverse("members:merge_list"),
        reverse("notifications:notification_list"),
        reverse("notifications:manual_action_list"),
        reverse("notifications:template_list"),
        reverse("accounts:user_list"),
        reverse("accounts:user_create"),
        reverse("accounts:role_list"),
        reverse("audit:log_list"),
    ]:
        assert f'href="{expected_href}"' in html


def test_nested_sidebar_respects_permissions(client, seed_data):
    from apps.accounts.models import Role, User, UserRole

    role = Role.objects.create(name="Contribution Viewer Role")
    RolePermission.objects.create(role=role, permission=Permission.objects.get(code="contribution.view"))
    viewer = User.objects.create_user(
        email="contrib_viewer@tcihlc.org",
        password="ValidPassword123!",
        first_name="Contrib",
        last_name="Viewer",
    )
    UserRole.objects.create(user=viewer, role=role)
    client.force_login(viewer)

    resp = client.get(reverse("notifications:manual_action_list"))
    assert resp.status_code == 200
    html = resp.content.decode()

    # Permitted nested items visible
    assert reverse("contributions:contribution_list") in html
    assert reverse("contributions:welfare_overview") in html
    assert reverse("notifications:manual_action_list") in html

    # Restricted nested items hidden
    assert reverse("contributions:contribution_create") not in html
    assert reverse("contributions:bulk_entry") not in html
    assert reverse("notifications:template_list") not in html
    assert reverse("members:member_list") not in html
    assert reverse("accounts:role_list") not in html


def test_sidebar_css_fixed_no_scroll_and_flyout_rules():
    css_path = Path(__file__).resolve().parent.parent / "static" / "css" / "tci-hlc.css"
    css = css_path.read_text(encoding="utf-8")

    assert "position: fixed;" in css
    assert "margin-left: 260px;" in css
    assert "overflow: visible;" in css
    assert ".nav-submenu" in css
    assert "left: calc(100% + 8px);" in css


def test_submitted_requisition_reflects_on_dashboard(client, seed_data, system_admin, settings):
    from decimal import Decimal
    from apps.requisitions.models import Requisition, RequisitionStatus

    settings.REQUISITION_PORTAL_ENABLED = True

    # Submit via public portal flow
    start_resp = client.get(reverse("requisitions:portal"))
    assert start_resp.status_code == 200
    assert "Start Fund Requisition" in start_resp.content.decode()
    creation_key = start_resp.context["creation_key"]

    create_resp = client.post(reverse("requisitions:portal"), {"creation_key": creation_key})
    assert create_resp.status_code == 302
    req_url = create_resp["Location"]

    submit_resp = client.post(req_url, {
        "action": "submit",
        "requester_name": "Ama Boateng",
        "requester_phone": "0241234567",
        "purpose": "Youth Camp Sound Equipment",
        "description": "Renting microphones and speakers for youth camp.",
        "amount_requested": "450.00",
    })
    assert submit_resp.status_code == 302

    req = Requisition.objects.get(purpose="Youth Camp Sound Equipment")
    assert req.status == RequisitionStatus.SUBMITTED

    # Also ensure PENDING_REVIEW shows up on dashboard
    req_pr = Requisition.objects.create(
        requester_name="Kwesi Mensah",
        requester_phone="0201112233",
        purpose="Choir Robes",
        description="New choir robes for easter service",
        amount_requested=Decimal("300.00"),
        status=RequisitionStatus.PENDING_REVIEW,
    )

    client.force_login(system_admin)
    dash_resp = client.get(reverse("core:dashboard"))
    assert dash_resp.status_code == 200
    dash_html = dash_resp.content.decode()
    assert dash_resp.context["pending_req_count"] == 2
    assert req.requisition_number in dash_html
    assert "Youth Camp Sound Equipment" in dash_html
    assert req_pr.requisition_number in dash_html
    assert "Choir Robes" in dash_html


def test_google_style_login_and_requisition_form_rendering(client, settings):
    settings.REQUISITION_PORTAL_ENABLED = True

    login_resp = client.get(reverse("accounts:login"))
    assert login_resp.status_code == 200
    login_html = login_resp.content.decode()
    assert "g-auth-card" in login_html
    assert "Public Church Services" not in login_html
    assert login_html.count("Request Funds") == 1
    assert login_html.count("Verify Receipt") == 1

    start_resp = client.get(reverse("requisitions:portal"))
    create_resp = client.post(reverse("requisitions:portal"), {"creation_key": start_resp.context["creation_key"]})
    req_resp = client.get(create_resp["Location"])
    assert req_resp.status_code == 200
    req_html = req_resp.content.decode()
    assert "Requester &amp; Ministry Information" in req_html
    assert "Request &amp; Financial Details" in req_html
    assert "Submit Request" in req_html
    assert "5 MB" in req_html

    # Validation failure highlights specific field errors clearly
    bad_resp = client.post(create_resp["Location"], {"action": "submit", "requester_name": "Ama"})
    assert bad_resp.status_code == 400
    bad_html = bad_resp.content.decode()
    assert "Please fix the following before continuing:" in bad_html
    assert "Phone Number:" in bad_html
