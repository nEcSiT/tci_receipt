from decimal import Decimal
from io import BytesIO
import uuid
import pytest
from PIL import Image
from pypdf import PdfWriter
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Permission, Role, RolePermission, User, UserRole
from apps.receipts.models import Receipt, ReceiptStatus
from apps.receipts.services import ReceiptService
from apps.requisitions.models import RequisitionConfig, RequisitionStatus
from apps.requisitions.services import RequesterService, StaffService
from apps.requisitions.uploads import add_evidence_by_short_code
from tests.test_m7_requester import VALID


def _user_with_perms(email, codes):
    role = Role.objects.create(name=f"Role {email}")
    for code in codes:
        perm, _ = Permission.objects.get_or_create(code=code, defaults={"name": code})
        RolePermission.objects.create(role=role, permission=perm)
    user = User.objects.create_user(email=email, password="ValidPassword123!")
    UserRole.objects.create(user=user, role=role)
    return user


def _submitted_req(amount="250.00", requester_name="Kwame Boateng"):
    req = RequesterService.create(uuid.uuid4())
    data = {**VALID, "amount_requested": amount, "requester_name": requester_name}
    return RequesterService.save(RequesterService.token(req), data, submit=True)


def test_admin_permission_grants_all_permissions():
    admin_user = _user_with_perms("full_admin@tcihlc.org", ["admin"])
    assert admin_user.has_admin_permission
    assert admin_user.has_permission("requisition.view")
    assert admin_user.has_permission("requisition.disburse")
    assert admin_user.has_permission("member.create")
    assert admin_user.has_permission("audit.view")


def test_ordinary_requisition_requires_one_admin_approval_and_rejects_non_admin():
    non_admin = _user_with_perms("nonadmin@tcihlc.org", ["requisition.view", "requisition.review", "requisition.approve"])
    admin1 = _user_with_perms("admin1@tcihlc.org", ["admin"])
    admin2 = _user_with_perms("admin2@tcihlc.org", ["admin"])

    assert RequisitionConfig.get_ordinary_threshold() == Decimal("500.00")
    req = _submitted_req(amount="500.00")
    StaffService.start_working(non_admin, req.pk)

    with pytest.raises(PermissionDenied):
        StaffService.decide(non_admin, req.pk, "APPROVED", amount="500.00")

    # Single admin approval immediately moves <= threshold requisition to PENDING_DISBURSEMENT
    res = StaffService.decide(admin1, req.pk, "APPROVED", amount="500.00")
    assert res.status == RequisitionStatus.PENDING_DISBURSEMENT
    assert res.approvals.count() == 1
    assert admin2.pk not in set(res.approvals.values_list("approver_id", flat=True))


def test_above_threshold_requires_all_admins_to_vote_and_threshold_is_configurable(client):
    admin1 = _user_with_perms("vote_admin1@tcihlc.org", ["admin"])
    admin2 = _user_with_perms("vote_admin2@tcihlc.org", ["admin"])
    admin3 = _user_with_perms("vote_admin3@tcihlc.org", ["admin"])
    staff = _user_with_perms("plain_staff@tcihlc.org", ["requisition.view"])

    # Non-admin cannot update threshold
    client.force_login(staff)
    assert client.post(reverse("requisitions:queue"), {"ordinary_amount_threshold": "1000.00"}).status_code == 403

    # Admin configures threshold to 300.00
    client.force_login(admin1)
    resp = client.post(reverse("requisitions:queue"), {"ordinary_amount_threshold": "300.00"})
    assert resp.status_code == 302
    assert RequisitionConfig.get_ordinary_threshold() == Decimal("300.00")

    # Request 350.00 (> 300.00) -> all 3 admins must vote
    req = _submitted_req(amount="350.00")
    StaffService.start_working(admin1, req.pk)
    assert StaffService.decide(admin1, req.pk, "APPROVED", amount="350.00").status == RequisitionStatus.UNDER_REVIEW
    assert StaffService.decide(admin2, req.pk, "APPROVED", amount="350.00").status == RequisitionStatus.UNDER_REVIEW
    final = StaffService.decide(admin3, req.pk, "APPROVED", amount="350.00")
    assert final.status == RequisitionStatus.PENDING_DISBURSEMENT
    assert final.approvals.count() == 3


def test_locked_requisition_viewable_readonly_by_admin_and_requestor_in_queue(client):
    handler = _user_with_perms("handler@tcihlc.org", ["requisition.view", "requisition.review"])
    admin_viewer = _user_with_perms("admin_viewer@tcihlc.org", ["admin"])

    req = _submitted_req(amount="200.00", requester_name="Abena Serwaa")
    StaffService.start_working(handler, req.pk)

    client.force_login(admin_viewer)
    queue_html = client.get(reverse("requisitions:queue")).content.decode()
    assert "<th>Requestor</th>" in queue_html
    assert "<th>Reference</th>" in queue_html
    assert queue_html.index("<th>Requestor</th>") < queue_html.index("<th>Reference</th>")
    assert "Abena Serwaa" in queue_html
    assert queue_html.index("Abena Serwaa") < queue_html.index(req.requisition_number)

    detail_resp = client.get(reverse("requisitions:detail", args=[req.pk]))
    assert detail_resp.status_code == 200
    detail_html = detail_resp.content.decode()
    assert "Read-Only View:" in detail_html
    assert "Start Working" not in detail_html
    assert "Mark as Disbursed" not in detail_html
    # Admin cannot steal lock
    with pytest.raises(PermissionDenied):
        StaffService.start_working(admin_viewer, req.pk)


@override_settings(REQUISITION_PORTAL_ENABLED=True)
def test_inline_document_viewer_serves_pdf_image_and_txt_without_download(client, tmp_path):
    admin1 = _user_with_perms("viewer_admin1@tcihlc.org", ["admin"])
    req = _submitted_req(amount="100.00")
    StaffService.start_working(admin1, req.pk)
    StaffService.decide(admin1, req.pk, "APPROVED", amount="100.00")
    StaffService.disburse(admin1, req.pk, amount="100.00", method="CASH")

    pdf_buf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(pdf_buf)

    png_buf = BytesIO()
    Image.new("RGB", (10, 10), color="blue").save(png_buf, format="PNG")

    with override_settings(REQUISITION_PRIVATE_STORAGE=tmp_path):
        add_evidence_by_short_code(
            req.short_code,
            [
                SimpleUploadedFile("proof.pdf", pdf_buf.getvalue()),
                SimpleUploadedFile("photo.png", png_buf.getvalue()),
                SimpleUploadedFile("note.txt", b"Paid via MoMo"),
            ],
        )
        client.force_login(admin1)
        detail_html = client.get(reverse("requisitions:detail", args=[req.pk])).content.decode()
        assert "openDocViewer(" in detail_html
        assert "?inline=1" in detail_html

        for ev, expected_mime in [
            (req.evidence_files.get(file_name="proof.pdf"), "application/pdf"),
            (req.evidence_files.get(file_name="photo.png"), "image/png"),
            (req.evidence_files.get(file_name="note.txt"), "text/plain"),
        ]:
            resp = client.get(reverse("requisitions:staff_evidence", args=[req.pk, ev.id]) + "?inline=1")
            assert resp.status_code == 200
            assert resp["Content-Disposition"].startswith("inline;")
            assert expected_mime in resp["Content-Type"]
            assert resp["X-Frame-Options"] == "SAMEORIGIN"


@override_settings(REQUISITION_PORTAL_ENABLED=True)
def test_requisition_form_supporting_doc_before_submit_and_proof_form_after_submit(client, tmp_path):
    req = RequesterService.create(uuid.uuid4())
    url = reverse("requisition_short_link", args=[req.short_code])

    with override_settings(REQUISITION_PRIVATE_STORAGE=tmp_path):
        draft_html = client.get(url).content.decode()
        # Supporting documents input is inside the form BEFORE the Submit Request button
        assert draft_html.index('name="documents"') < draft_html.index('value="submit"')

        # Submit form + supporting invoice in one request
        resp = client.post(
            url,
            {
                **VALID,
                "action": "submit",
                "documents": SimpleUploadedFile("invoice.txt", b"Vendor invoice #101"),
            },
        )
        assert resp.status_code == 302
        req.refresh_from_db()
        assert req.status == RequisitionStatus.SUBMITTED
        assert req.attachments.filter(file_name="invoice.txt").exists()

        # After submit, show thank-you message + Copy Link fallback, but NOT supporting docs or proof upload yet
        after_html = client.get(url).content.decode()
        assert 'id="copyResumeBtn"' in after_html
        assert "Thank you for submitting your requisition." in after_html
        assert "Supporting Documents" not in after_html
        assert 'name="evidence_files"' not in after_html

        # Proof upload is blocked until funds are disbursed
        pre_disburse_ev = client.post(
            url,
            {
                "action": "upload_evidence",
                "evidence_files": SimpleUploadedFile("receipt.txt", b"Receipt #55"),
            },
        )
        assert pre_disburse_ev.status_code == 400
        assert not req.evidence_files.exists()

        # Once approved and disbursed, SMS notification includes the short link and proof form unlocks
        from apps.notifications.models import Notification
        admin_user = _user_with_perms("disburse_admin@tcihlc.org", ["admin"])
        StaffService.start_working(admin_user, req.pk)
        StaffService.decide(admin_user, req.pk, "APPROVED", amount=req.amount_requested)
        StaffService.disburse(admin_user, req.pk, amount=req.amount_requested, method="CASH")

        disburse_sms = Notification.objects.filter(
            related_record_id=req.pk,
            notification_type="REQUISITION_DISBURSED",
        ).latest("created_at")
        assert f"/r/{req.short_code}/" in disburse_sms.message

        disbursed_html = client.get(url).content.decode()
        assert "Receipt / Proof of Payment Submission" in disbursed_html
        assert 'name="evidence_files"' in disbursed_html
        assert 'value="upload_evidence"' in disbursed_html

        ev_resp = client.post(
            url,
            {
                "action": "upload_evidence",
                "evidence_files": SimpleUploadedFile("receipt.txt", b"Receipt #55"),
            },
        )
        assert ev_resp.status_code == 302
        assert req.evidence_files.filter(file_name="receipt.txt").exists()


@override_settings(REQUISITION_PORTAL_ENABLED=True)
def test_requisition_form_accepts_pdf_with_links_and_annotations(client, tmp_path):
    from pypdf.annotations import Link
    req = RequesterService.create(uuid.uuid4())
    url = reverse("requisition_short_link", args=[req.short_code])

    pdf_buf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_annotation(page_number=0, annotation=Link(rect=(10, 10, 50, 50), url="https://example.com"))
    writer.write(pdf_buf)

    with override_settings(REQUISITION_PRIVATE_STORAGE=tmp_path):
        draft_html = client.get(url).content.decode()
        assert 'accept=".pdf,application/pdf,' in draft_html

        resp = client.post(
            url,
            {
                **VALID,
                "action": "submit",
                "documents": SimpleUploadedFile("invoice_with_link.pdf", pdf_buf.getvalue(), content_type="application/pdf"),
            },
        )
        assert resp.status_code == 302
        req.refresh_from_db()
        assert req.status == RequisitionStatus.SUBMITTED
        assert req.attachments.filter(file_name="invoice_with_link.pdf").exists()


def test_short_receipt_link_generation_and_access(client, seed_data, system_admin, monkeypatch):
    from apps.contributions.models import Contribution, ContributionType, PaymentMode, EntryMethod, ContributionStatus
    from apps.members.models import Member
    member = Member.objects.create(first_name="Kofi", last_name="Mensah")
    c_type = ContributionType.objects.first()
    contrib = Contribution.objects.create(
        member=member,
        contribution_type=c_type,
        amount=Decimal("100.00"),
        currency="GHS",
        payment_mode=PaymentMode.CASH,
        entry_method=EntryMethod.MANUAL,
        contribution_date=timezone.now().date(),
        status=ContributionStatus.CONFIRMED,
        recorded_by=system_admin,
    )
    receipt = Receipt.objects.create(
        contribution=contrib,
        generated_by_user=system_admin,
        generated_by_system=False,
        pdf_storage_key="receipts/test/short.pdf",
    )
    assert receipt.short_code
    assert len(receipt.short_code) == 8

    monkeypatch.setattr(settings_obj := __import__("django.conf").conf.settings, "PUBLIC_APP_URL", "https://receipts.tcihlc.org")
    monkeypatch.setattr(settings_obj, "DEBUG", False)
    short_url = ReceiptService.build_short_access_url(receipt)
    assert short_url == f"https://receipts.tcihlc.org/rc/{receipt.short_code}/"

    resp = client.get(f"/rc/{receipt.short_code}/")
    assert resp.status_code == 200
    assert receipt.receipt_number in resp.content.decode()

    dl = client.get(f"/rc/{receipt.short_code}/?download=1")
    assert dl.status_code == 200
    assert dl["Content-Type"] == "application/pdf"

    # Expired short link
    monkeypatch.setattr(settings_obj, "RECEIPT_ACCESS_TOKEN_MAX_AGE", -1)
    expired = client.get(f"/rc/{receipt.short_code}/")
    assert expired.status_code == 404
    assert "expired" in expired.content.decode().lower()
