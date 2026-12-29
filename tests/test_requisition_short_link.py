import re
import uuid
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from apps.accounts.models import Permission, Role, RolePermission, User, UserRole
from apps.audit.models import AuditLog
from apps.requisitions.models import Requisition, RequisitionEvidence, RequisitionStatus
from apps.requisitions.services import RequesterService, StaffService
from apps.requisitions.uploads import add_evidence_by_short_code

VALID = dict(
    requester_name="Ama Mensah",
    requester_phone="+233240001122",
    purpose="Youth retreat supplies",
    description="Stationery and badges for retreat",
    amount_requested="250.00",
)


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _user_with_perms(email, codes):
    role = Role.objects.create(name=f"Role {email}")
    for code in codes:
        perm, _ = Permission.objects.get_or_create(code=code, defaults={"name": code})
        RolePermission.objects.create(role=role, permission=perm)
    user = User.objects.create_user(email=email, password="ValidPassword123!")
    UserRole.objects.create(user=user, role=role)
    return user


def _submitted_req():
    req = RequesterService.create(uuid.uuid4())
    return RequesterService.save(RequesterService.token(req), VALID, submit=True)


def _approved_req(actor):
    req = _submitted_req()
    StaffService.start_working(actor, req.pk)
    StaffService.decide(actor, req.pk, "APPROVED", amount="200.00")
    return StaffService.disburse(actor, req.pk, amount="200.00", method="CASH")


def test_short_code_generated_and_very_short():
    req = RequesterService.create(uuid.uuid4())
    other = RequesterService.create(uuid.uuid4())
    assert req.short_code
    assert len(req.short_code) == 8
    assert req.short_code.isalnum()
    assert req.short_code != other.short_code

    short_path = reverse("requisition_short_link", args=[req.short_code])
    assert short_path == f"/r/{req.short_code}/"
    assert len(short_path) < 16


def test_invalid_short_code_rejected(client):
    with override_settings(REQUISITION_PORTAL_ENABLED=True):
        for bad in ("doesnotexist", "ab/cd", "!", "Z" * 16):
            with pytest.raises(PermissionDenied):
                RequesterService.resolve_by_short_code(bad)
        resp = client.get("/r/NoSuchCd/")
        assert resp.status_code == 403


def test_portal_redirects_to_short_link_and_hides_raw_url(client):
    with override_settings(REQUISITION_PORTAL_ENABLED=True):
        start = client.get(reverse("requisitions:portal"))
        key = start.context["creation_key"]
        resp = client.post(reverse("requisitions:portal"), {"creation_key": key})
        assert resp.status_code == 302
        location = resp["Location"]
        assert re.fullmatch(r"/r/[A-Za-z0-9]{8}/", location)

        page = client.get(location)
        assert page.status_code == 200
        assert page["Cache-Control"] == "no-store"
        html = page.content.decode()
        # Embedded on Copy Link button, never visibly printed in an input or anchor
        assert 'data-copy-url="' in html
        assert f'data-copy-url="http://testserver{location}"' in html
        assert f'value="http://testserver{location}"' not in html
        assert f'>{location}<' not in html
        assert f'>http://testserver{location}<' not in html

        # Draft save & submit work through the short link
        assert client.post(location, {**VALID, "action": "submit"}).status_code == 302
        after = client.get(location)
        assert b"Thank you for submitting your requisition" in after.content


def test_copy_link_embedded_on_queue_detail_and_dashboard_and_respects_lock(client):
    first = _user_with_perms("first_staff@tcihlc.org", ["requisition.view", "requisition.review"])
    second = _user_with_perms("second_staff@tcihlc.org", ["requisition.view", "requisition.review"])
    unlocked = _submitted_req()
    locked = _submitted_req()
    StaffService.start_working(first, locked.pk)

    unlocked_url = f"http://testserver/r/{unlocked.short_code}/"
    locked_url = f"http://testserver/r/{locked.short_code}/"

    client.force_login(second)
    # Queue shows embedded Copy Link only for unlocked req, never shows raw URL text
    queue_html = client.get(reverse("requisitions:queue")).content.decode()
    assert f'data-copy-url="{unlocked_url}"' in queue_html
    assert "Copy Link" in queue_html
    assert f">{unlocked_url}<" not in queue_html
    assert f"value=\"{unlocked_url}\"" not in queue_html
    assert locked.short_code not in queue_html

    # Dashboard Pending Workflow Queue respects the same rule
    dash_html = client.get(reverse("core:dashboard")).content.decode()
    assert f'data-copy-url="{unlocked_url}"' in dash_html
    assert locked.short_code not in dash_html

    # Detail page embeds Copy Link without rendering the URL text
    detail_html = client.get(reverse("requisitions:detail", args=[unlocked.pk])).content.decode()
    assert f'data-copy-url="{unlocked_url}"' in detail_html
    assert f">{unlocked_url}<" not in detail_html
    assert f'value="{unlocked_url}"' not in detail_html
    assert "Receipt / Proof of Payment" in detail_html


@override_settings(REQUISITION_PORTAL_ENABLED=True)
def test_approved_short_link_shows_only_proof_submission_and_handles_uploads(client, tmp_path):
    actor = _user_with_perms(
        "approver_ev@tcihlc.org",
        ["admin"],
    )
    req = _approved_req(actor)
    other = _approved_req(actor)
    url = reverse("requisition_short_link", args=[req.short_code])

    with override_settings(REQUISITION_PRIVATE_STORAGE=tmp_path):
        page = client.get(url)
        assert page.status_code == 200
        html = page.content.decode()

        # Only proof/receipt submission form is shown
        assert "Receipt / Proof of Payment Submission" in html
        assert 'name="evidence_files"' in html
        assert 'value="upload_evidence"' in html
        assert "Your request has been submitted" not in html
        assert "Supporting Documents" not in html
        assert 'id="copyResumeBtn"' not in html
        assert 'name="purpose"' not in html

        # Non-evidence actions are blocked
        bad_action = client.post(url, {"action": "save", "purpose": "Hacked"})
        assert bad_action.status_code == 400

        # Empty upload fails cleanly
        empty_up = client.post(url, {"action": "upload_evidence"})
        assert empty_up.status_code == 400

        # Valid proof upload on DISBURSED moves status to EVIDENCE_SUBMITTED
        proof = SimpleUploadedFile("receipt.txt", b"Paid GHS 200 for supplies")
        up = client.post(url, {"action": "upload_evidence", "evidence_files": proof})
        assert up.status_code == 302
        req.refresh_from_db()
        assert req.status == RequisitionStatus.EVIDENCE_SUBMITTED
        assert req.evidence_files.count() == 1
        ev = req.evidence_files.first()
        audit = AuditLog.objects.filter(entity_id=req.pk, action="REQUISITION_EVIDENCE_UPLOADED").latest("created_at")
        assert audit.user_id is None
        assert audit.actor_type == "REQUESTER"

        # Requestor can download own evidence, not another requisition's evidence
        ev_url = reverse("requisition_short_evidence", args=[req.short_code, ev.pk])
        dl = client.get(ev_url)
        assert dl.status_code == 200
        assert dl["Content-Disposition"].startswith("attachment;")
        assert dl["X-Content-Type-Options"] == "nosniff"
        other_ev_url = reverse("requisition_short_evidence", args=[other.short_code, ev.pk])
        assert client.get(other_ev_url).status_code == 404

        # Staff can see and download proof on detail page
        client.force_login(actor)
        detail_html = client.get(reverse("requisitions:detail", args=[req.pk])).content.decode()
        assert "receipt.txt" in detail_html
        staff_ev_url = reverse("requisitions:staff_evidence", args=[req.pk, ev.pk])
        assert client.get(staff_ev_url).status_code == 200

        # Once proof is submitted, the uploaded doc is NOT shown back on the portal;
        # a submitted message is displayed and extra uploads are blocked until rejected.
        pending_page = client.get(url)
        assert pending_page.status_code == 200
        pending_html = pending_page.content.decode()
        assert "Receipt / Proof of Payment Submitted" in pending_html
        assert "awaiting review" in pending_html
        assert "receipt.txt" not in pending_html
        assert 'value="upload_evidence"' not in pending_html
        with pytest.raises(ValidationError):
            add_evidence_by_short_code(req.short_code, [SimpleUploadedFile("receipt2.txt", b"Second receipt")])
        assert client.post(url, {
            "action": "upload_evidence",
            "evidence_files": SimpleUploadedFile("receipt2.txt", b"Second receipt"),
        }).status_code == 400

        # Rejecting the proof shows a Reopen button (without exposing the old file)
        StaffService.verify_evidence(actor, req.pk, "REJECTED", remarks="Blurry image")
        req.refresh_from_db()
        assert req.status == RequisitionStatus.DISBURSED
        reopened_html = client.get(url).content.decode()
        assert "Receipt / Proof of Payment Rejected" in reopened_html
        assert "Blurry image" in reopened_html
        assert 'id="reopenProofBtn"' in reopened_html
        assert "receipt.txt" not in reopened_html
        assert 'id="proofUploadFormWrap" style="display: none;"' in reopened_html

        # Uploading a replacement proof moves status back to EVIDENCE_SUBMITTED
        add_evidence_by_short_code(req.short_code, [SimpleUploadedFile("receipt2.txt", b"Second receipt")])
        req.refresh_from_db()
        assert req.status == RequisitionStatus.EVIDENCE_SUBMITTED
        assert req.evidence_files.count() == 2

        # Completed requisition shows accepted message without exposing uploaded documents
        req.status = RequisitionStatus.COMPLETED
        req.save()
        done_page = client.get(url)
        assert done_page.status_code == 200
        done_html = done_page.content.decode()
        assert "Receipt / Proof of Payment Accepted" in done_html
        assert "receipt.txt" not in done_html
        assert "receipt2.txt" not in done_html
        assert 'value="upload_evidence"' not in done_html
        with pytest.raises(ValidationError):
            add_evidence_by_short_code(req.short_code, [SimpleUploadedFile("late.txt", b"Too late")])


def test_evidence_upload_storage_failure_cleans_up(tmp_path):
    actor = _user_with_perms(
        "approver_cleanup@tcihlc.org",
        ["admin"],
    )
    req = _approved_req(actor)
    with override_settings(REQUISITION_PRIVATE_STORAGE=tmp_path):
        with patch("apps.requisitions.uploads.RequisitionEvidence.objects.create", side_effect=RuntimeError):
            with pytest.raises(RuntimeError):
                add_evidence_by_short_code(req.short_code, [SimpleUploadedFile("proof.txt", b"Receipt")])
    assert RequisitionEvidence.objects.filter(requisition=req).count() == 0
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
