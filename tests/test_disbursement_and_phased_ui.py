import uuid
from io import BytesIO
from decimal import Decimal
import pytest
from PIL import Image
from pypdf import PdfWriter
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from apps.accounts.models import Permission, Role, RolePermission, User, UserRole
from apps.audit.models import AuditLog
from apps.notifications.models import Notification
from apps.requisitions.models import DisbursementMethod, EvidenceStatus, RequisitionStatus
from apps.requisitions.services import RequesterService, StaffService
from apps.requisitions.uploads import add_attachments_by_short_code, add_evidence_by_short_code
from tests.test_m7_requester import VALID


def _user_with_perms(email, perm_codes, first_name="Test", last_name="Admin"):
    role = Role.objects.create(name=f"Role {email}")
    for code in perm_codes:
        perm, _ = Permission.objects.get_or_create(code=code, defaults={"name": code})
        RolePermission.objects.create(role=role, permission=perm)
    user = User.objects.create_user(
        email=email,
        password="ValidPassword123!",
        first_name=first_name,
        last_name=last_name,
    )
    UserRole.objects.create(user=user, role=role)
    return user


def _submitted_req(amount="200.00", method="CASH"):
    req = RequesterService.create(uuid.uuid4())
    data = {**VALID, "amount_requested": amount, "preferred_disbursement_method": method}
    return RequesterService.save(RequesterService.token(req), data, submit=True)


def _approved_req(actor, amount="200.00", method="CASH"):
    req = _submitted_req(amount=amount, method=method)
    StaffService.start_working(actor, req.pk)
    StaffService.decide(actor, req.pk, "APPROVED", amount=amount)
    return req


@override_settings(REQUISITION_PORTAL_ENABLED=True)
def test_cash_disbursement_sms_includes_collector_and_shows_on_portal(client):
    admin = _user_with_perms("cash_admin@tcihlc.org", ["admin"], "Grace", "Osei")
    req = _approved_req(admin, amount="200.00", method="CASH")

    client.force_login(admin)
    detail_url = reverse("requisitions:detail", args=[req.pk])
    detail_html = client.get(detail_url).content.decode()
    assert 'id="cashDetailsBox"' in detail_html
    assert 'name="cash_collector_name"' in detail_html
    assert 'value="Grace Osei"' in detail_html

    resp = client.post(detail_url, {
        "action": "DISBURSED",
        "amount": "200.00",
        "method": DisbursementMethod.CASH,
        "recipient_name": "Ama Mensah",
        "recipient_phone": "0241234567",
        "cash_collector_name": "Lyzibond Mensah",
        "cash_collector_phone": "0550009999",
        "collection_location": "Finance Office",
        "remarks": "Internal handover note",
    })
    assert resp.status_code == 302
    req.refresh_from_db()
    disb = req.latest_disbursement
    assert disb.cash_collector_name == "Lyzibond Mensah"
    assert disb.cash_collector_phone == "0550009999"
    assert disb.collection_location == "Finance Office"

    sms = Notification.objects.filter(
        related_record_id=req.pk,
        notification_type="REQUISITION_DISBURSED",
    ).latest("created_at")
    assert "cash is ready for collection" in sms.message
    assert "Lyzibond Mensah" in sms.message
    assert "0550009999" in sms.message
    assert "Finance Office" in sms.message
    assert "Internal handover note" not in sms.message
    assert f"/r/{req.short_code}/" in sms.message

    # Staff detail history shows collector
    updated_detail = client.get(detail_url).content.decode()
    assert "Collect from:" in updated_detail
    assert "Lyzibond Mensah" in updated_detail

    # Requester portal evidence view also shows who to collect cash from
    client.logout()
    portal_html = client.get(reverse("requisition_short_link", args=[req.short_code])).content.decode()
    assert "Cash Ready for Collection" in portal_html
    assert "Lyzibond Mensah" in portal_html
    assert "Finance Office" in portal_html


def test_cash_disbursement_falls_back_to_processor_name_when_omitted():
    admin = _user_with_perms("cash_fallback@tcihlc.org", ["admin"], "Kwame", "Mensah")
    req = _approved_req(admin, amount="150.00", method="CASH")

    StaffService.disburse(admin, req.pk, amount="150.00", method="CASH")
    disb = req.latest_disbursement
    assert disb.cash_collector_name == "Kwame Mensah"

    sms = Notification.objects.filter(
        related_record_id=req.pk,
        notification_type="REQUISITION_DISBURSED",
    ).latest("created_at")
    assert "Kwame Mensah" in sms.message


@override_settings(REQUISITION_PORTAL_ENABLED=True)
def test_electronic_transfer_clears_cash_fields_and_sends_direct_sms(client):
    admin = _user_with_perms("momo_admin@tcihlc.org", ["admin"], "Abena", "Boateng")
    req = _approved_req(admin, amount="350.00", method="MOBILE_MONEY")

    StaffService.disburse(
        admin,
        req.pk,
        amount="350.00",
        method="MOBILE_MONEY",
        recipient_name="Kojo Owusu",
        recipient_phone="0244445555",
        transaction_reference="MOMO-778899",
        cash_collector_name="Should Be Cleared",
        cash_collector_phone="0201112222",
        collection_location="Should Be Cleared",
    )
    disb = req.latest_disbursement
    assert disb.cash_collector_name is None
    assert disb.cash_collector_phone is None
    assert disb.collection_location is None

    sms = Notification.objects.filter(
        related_record_id=req.pk,
        notification_type="REQUISITION_DISBURSED",
    ).latest("created_at")
    assert "has been sent directly via Mobile Money to Kojo Owusu" in sms.message
    assert "MOMO-778899" in sms.message
    assert "Should Be Cleared" not in sms.message
    assert f"/r/{req.short_code}/" in sms.message

    portal_html = client.get(reverse("requisition_short_link", args=[req.short_code])).content.decode()
    assert "Funds Sent Directly" in portal_html
    assert "MOMO-778899" in portal_html


@override_settings(REQUISITION_PORTAL_ENABLED=True)
def test_phased_detail_view_and_inline_supporting_document_previews(client, tmp_path):
    admin = _user_with_perms("phase_admin@tcihlc.org", ["admin"])
    req = RequesterService.create(uuid.uuid4())

    pdf_buf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    writer.write(pdf_buf)

    png_buf = BytesIO()
    Image.new("RGB", (20, 20), color="green").save(png_buf, format="PNG")

    with override_settings(REQUISITION_PRIVATE_STORAGE=tmp_path):
        add_attachments_by_short_code(
            req.short_code,
            [
                SimpleUploadedFile("quote.pdf", pdf_buf.getvalue()),
                SimpleUploadedFile("photo.png", png_buf.getvalue()),
            ],
        )
        RequesterService.save(RequesterService.token(req), VALID, submit=True)
        req.refresh_from_db()

        client.force_login(admin)
        detail_url = reverse("requisitions:detail", args=[req.pk])

        # Phase 1 active when SUBMITTED; supporting docs render inline previews
        html1 = client.get(detail_url).content.decode()
        assert 'id="phase-review" class="card phase-panel is-visible"' in html1
        assert "Phase 1: Request &amp; Review" in html1
        assert "Phase 2: Approval Decision" in html1
        assert "Phase 3: Disbursement" in html1
        assert "Phase 4: Proof &amp; Completion" in html1
        assert 'type="application/pdf"' in html1
        assert '<img' in html1 and '?inline=1' in html1
        assert 'doc-view-btn' in html1
        assert 'Open in New Tab' in html1

        # Phase 2 active when UNDER_REVIEW
        StaffService.start_working(admin, req.pk)
        html2 = client.get(detail_url).content.decode()
        assert 'id="phase-approval" class="card phase-panel is-visible"' in html2

        # Phase 3 active when PENDING_DISBURSEMENT
        StaffService.decide(admin, req.pk, "APPROVED", amount=req.amount_requested)
        html3 = client.get(detail_url).content.decode()
        assert 'id="phase-disbursement" class="card phase-panel is-visible"' in html3

        # Phase 4 active when DISBURSED
        StaffService.disburse(admin, req.pk, amount=req.amount_requested, method="CASH")
        html4 = client.get(detail_url).content.decode()
        assert 'id="phase-proof" class="card phase-panel is-visible"' in html4


@override_settings(REQUISITION_PORTAL_ENABLED=True)
def test_evidence_reject_then_reupload_and_accept_closes_requisition_with_sms(client, tmp_path):
    admin = _user_with_perms("verify_admin@tcihlc.org", ["admin"])
    viewer = _user_with_perms("verify_viewer@tcihlc.org", ["requisition.view"])
    req = _approved_req(admin, amount="200.00", method="CASH")
    StaffService.disburse(admin, req.pk, amount="200.00", method="CASH")
    detail_url = reverse("requisitions:detail", args=[req.pk])
    portal_url = reverse("requisition_short_link", args=[req.short_code])

    with override_settings(REQUISITION_PRIVATE_STORAGE=tmp_path):
        add_evidence_by_short_code(req.short_code, [SimpleUploadedFile("blurry.txt", b"Unclear receipt")])
        req.refresh_from_db()
        assert req.status == RequisitionStatus.EVIDENCE_SUBMITTED
        ev1 = req.evidence_files.first()

        # User without evidence.verify cannot see confirmation buttons or verify
        client.force_login(viewer)
        viewer_html = client.get(detail_url).content.decode()
        assert "Accept Proof &amp; Close Requisition" not in viewer_html
        assert "Reject Proof" not in viewer_html

        client.force_login(admin)
        html = client.get(detail_url).content.decode()
        assert "Accept Proof &amp; Close Requisition" in html
        assert "Reject Proof" in html

        # Rejecting without a reason fails cleanly and keeps status
        bad_reject = client.post(detail_url, {"action": "EVIDENCE_REJECTED", "evidence_remarks": "   "})
        assert bad_reject.status_code == 302
        req.refresh_from_db()
        assert req.status == RequisitionStatus.EVIDENCE_SUBMITTED

        # Rejecting with reason notifies requester by SMS and reopens upload
        reject_resp = client.post(detail_url, {
            "action": "EVIDENCE_REJECTED",
            "evidence_remarks": "Receipt is blurry, please upload a clear copy",
        })
        assert reject_resp.status_code == 302
        req.refresh_from_db()
        ev1.refresh_from_db()
        assert req.status == RequisitionStatus.DISBURSED
        assert ev1.status == EvidenceStatus.REJECTED
        assert ev1.review_remarks == "Receipt is blurry, please upload a clear copy"
        assert AuditLog.objects.filter(entity_id=req.pk, action="REQUISITION_EVIDENCE_REJECTED").count() == 1

        rej_sms = Notification.objects.filter(
            related_record_id=req.pk,
            notification_type="EVIDENCE_REJECTED",
        ).latest("created_at")
        assert "rejected" in rej_sms.message.lower()
        assert "Receipt is blurry, please upload a clear copy" in rej_sms.message
        assert f"/r/{req.short_code}/" in rej_sms.message

        # Requester sees rejection reason + Reopen button (not the old document) and can upload a corrected receipt
        client.logout()
        portal_html = client.get(portal_url).content.decode()
        assert "Receipt is blurry, please upload a clear copy" in portal_html
        assert "blurry.txt" not in portal_html
        assert 'id="reopenProofBtn"' in portal_html
        assert 'id="proofUploadFormWrap" style="display: none;"' in portal_html

        reupload = client.post(portal_url, {
            "action": "upload_evidence",
            "evidence_files": SimpleUploadedFile("clear_receipt.txt", b"Clear paid receipt #99"),
        })
        assert reupload.status_code == 302
        req.refresh_from_db()
        assert req.status == RequisitionStatus.EVIDENCE_SUBMITTED
        ev2 = req.evidence_files.get(file_name="clear_receipt.txt")

        # Accepting proof closes requisition as COMPLETED and sends confirmation SMS
        client.force_login(admin)
        accept_resp = client.post(detail_url, {
            "action": "EVIDENCE_ACCEPTED",
            "evidence_remarks": "Verified against invoice",
        })
        assert accept_resp.status_code == 302
        req.refresh_from_db()
        ev1.refresh_from_db()
        ev2.refresh_from_db()
        assert req.status == RequisitionStatus.COMPLETED
        assert ev1.status == EvidenceStatus.REJECTED  # history preserved
        assert ev2.status == EvidenceStatus.VERIFIED
        assert AuditLog.objects.filter(entity_id=req.pk, action="REQUISITION_EVIDENCE_ACCEPTED").count() == 1

        acc_sms = Notification.objects.filter(
            related_record_id=req.pk,
            notification_type="EVIDENCE_ACCEPTED",
        ).latest("created_at")
        assert "accepted" in acc_sms.message.lower()
        assert "closed/completed" in acc_sms.message.lower()
        assert "Verified against invoice" in acc_sms.message

        # Confirmation buttons are gone once COMPLETED
        done_html = client.get(detail_url).content.decode()
        assert "Accept Proof &amp; Close Requisition" not in done_html
        assert "Requisition Completed:" in done_html

