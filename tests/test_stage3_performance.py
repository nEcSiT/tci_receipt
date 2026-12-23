import io
from decimal import Decimal
from unittest.mock import patch

import openpyxl
import pytest
from django.test import Client

from apps.contributions.models import (
    Contribution,
    ContributionStatus,
    ContributionType,
    EntryMethod,
    PaymentMode,
    WelfareCoverage,
)
from apps.contributions.services import BulkContributionService
from apps.members.models import Member, MemberPhoneNumber, MemberStatus
from apps.members.services import MemberImportService
from apps.receipts.models import Receipt
from apps.receipts.services import ReceiptPdfService, ReceiptService
from apps.reports.services import ReportService
from apps.requisitions.models import ApprovalDecision, Requisition, RequisitionApproval, RequisitionDisbursement, RequisitionStatus


def test_receipt_pdf_views_serve_stored_pdf_without_weasyprint(seed_data, system_admin):
    """ReceiptPdfView and ReceiptAccessView must serve stored PDF bytes without invoking WeasyPrint."""
    c_type = ContributionType.objects.get(name="Tithe")
    member = Member.objects.create(first_name="Cache", last_name="Tester", status=MemberStatus.ACTIVE)
    contrib = Contribution.objects.create(
        member=member,
        contribution_type=c_type,
        amount=Decimal("200.00"),
        currency="GHS",
        payment_mode=PaymentMode.CASH,
        entry_method=EntryMethod.MANUAL,
        recorded_by=system_admin,
        status=ContributionStatus.CONFIRMED,
    )
    receipt = Receipt.objects.create(
        contribution=contrib,
        generated_by_user=system_admin,
        pdf_storage_key="receipts/cache/test_cached.pdf",
    )

    fake_pdf = b"%PDF-1.4 cached bytes"
    token = ReceiptService.generate_secure_access_token(receipt)

    client = Client()
    client.force_login(system_admin)

    with patch("apps.receipts.views.get_storage_service") as mock_storage_factory, \
         patch.object(ReceiptPdfService, "render_pdf", side_effect=AssertionError("WeasyPrint should not run on cache hit")):
        storage = mock_storage_factory.return_value
        storage.exists.return_value = True
        storage.get.return_value = fake_pdf

        r1 = client.get(f"/receipts/{receipt.id}/pdf/")
        assert r1.status_code == 200
        assert r1.content == fake_pdf

        r2 = client.get(f"/receipts/access/{token}/?download=1")
        assert r2.status_code == 200
        assert r2.content == fake_pdf


def test_logo_base64_is_cached():
    ReceiptPdfService._logo_base64_cache = None
    first = ReceiptPdfService._get_logo_base64()
    with patch("builtins.open", side_effect=AssertionError("Logo file should not be re-read")):
        second = ReceiptPdfService._get_logo_base64()
    assert first == second


def test_member_search_api_bounded_queries(seed_data, system_admin, django_assert_num_queries):
    for i in range(15):
        m = Member.objects.create(first_name=f"Searchable{i}", last_name="Batch", status=MemberStatus.ACTIVE)
        MemberPhoneNumber.objects.create(member=m, phone_number=f"02410000{i:02d}", is_primary=True, is_active=True)

    client = Client()
    client.force_login(system_admin)
    # Query count should stay constant (session + user + admin check + member query + prefetch phones)
    with django_assert_num_queries(5):
        resp = client.get("/contributions/members/search/?q=Searchable")
        assert resp.status_code == 200
        assert len(resp.json()["results"]) == 15


def test_bulk_validation_and_member_import_avoid_n_plus_one(seed_data, system_admin, django_assert_num_queries):
    members = []
    for i in range(12):
        m = Member.objects.create(first_name=f"Bulk{i}", last_name="Tester", status=MemberStatus.ACTIVE)
        MemberPhoneNumber.objects.create(member=m, phone_number=f"02420000{i:02d}", is_primary=True, is_active=True)
        members.append(m)

    # BulkContributionService.parse_and_validate_rows: O(1) queries regardless of 12 rows
    rows = [
        {
            "member_identifier": m.member_number if idx % 2 == 0 else f"02420000{idx:02d}",
            "category": "Tithe",
            "amount": "50.00",
            "payment_mode": "Cash",
        }
        for idx, m in enumerate(members)
    ]
    with django_assert_num_queries(4):
        res = BulkContributionService.parse_and_validate_rows(rows, actor=system_admin)
    assert res["valid_count"] == 12

    # MemberImportService.parse_and_validate_file: O(1) queries regardless of 12 rows
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["First Name", "Last Name", "Phone Number"])
    for i in range(6):
        ws.append([f"Bulk{i}", "Tester", f"02420000{i:02d}"])  # existing phone conflict
    for i in range(6):
        ws.append([f"Bulk{i}", "Tester", ""])  # phoneless name match
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    with django_assert_num_queries(3):
        imp_res = MemberImportService.parse_and_validate_file(buf, actor=system_admin)
    assert imp_res["conflict_count"] == 6
    assert imp_res["review_required_count"] == 6


def test_report_service_bounded_queries(seed_data, system_admin, django_assert_num_queries):
    c_type = ContributionType.objects.get(name="Tithe")
    for i in range(10):
        m = Member.objects.create(first_name=f"Rep{i}", last_name="User", status=MemberStatus.ACTIVE)
        c = Contribution.objects.create(
            member=m,
            contribution_type=c_type,
            amount=Decimal("25.00"),
            currency="GHS",
            payment_mode=PaymentMode.CASH,
            entry_method=EntryMethod.MANUAL,
            recorded_by=system_admin,
            status=ContributionStatus.CONFIRMED,
        )
        Receipt.objects.create(
            contribution=c,
            generated_by_user=system_admin,
            pdf_storage_key=f"receipts/rep/{i}.pdf",
        )
        req = Requisition.objects.create(
            requester_name=f"Requester {i}",
            requester_phone="0249000001",
            purpose=f"Purpose {i}",
            description=f"Details for purpose {i}",
            amount_requested=Decimal("100.00"),
            status=RequisitionStatus.APPROVED,
        )
        RequisitionApproval.objects.create(
            requisition=req,
            approver=system_admin,
            decision=ApprovalDecision.APPROVED,
            approved_amount=Decimal("80.00"),
        )
        RequisitionDisbursement.objects.create(
            requisition=req,
            processed_by=system_admin,
            recipient_name=f"Requester {i}",
            amount=Decimal("40.00"),
            method="CASH",
        )

    with django_assert_num_queries(1):
        _, c_rows = ReportService.generate_contribution_report()
    assert len(c_rows) == 10

    with django_assert_num_queries(1):
        _, r_rows = ReportService.generate_receipt_report()
    assert len(r_rows) == 10

    with django_assert_num_queries(1):
        _, q_rows = ReportService.generate_requisition_report()
    assert len(q_rows) == 10
    assert q_rows[0][6] == Decimal("80.00")
    assert q_rows[0][7] == Decimal("40.00")


def test_welfare_overview_sql_totals_match(seed_data, system_admin):
    welfare = ContributionType.objects.get(name="Welfare")
    m = Member.objects.create(first_name="Wel", last_name="Fare", status=MemberStatus.ACTIVE)
    c = Contribution.objects.create(
        member=m,
        contribution_type=welfare,
        amount=Decimal("120.00"),
        currency="GHS",
        payment_mode=PaymentMode.CASH,
        entry_method=EntryMethod.MANUAL,
        recorded_by=system_admin,
        status=ContributionStatus.CONFIRMED,
    )
    for month in (1, 2, 3):
        WelfareCoverage.objects.create(contribution=c, year=2026, month=month)

    client = Client()
    client.force_login(system_admin)
    resp = client.get("/contributions/welfare/?year=2026")
    assert resp.status_code == 200
    # 120.00 counted ONCE even though it covers 3 months
    assert resp.context["total_welfare_amount"] == Decimal("120.00")
    assert resp.context["transactions_count"] == 1
    assert resp.context["unique_members_count"] == 1
    assert resp.context["covered_slots_count"] == 3
    assert resp.context["member_coverage_rows"][0]["total_covered_months"] == 3
