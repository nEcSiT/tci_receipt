import json
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.utils import timezone

from apps.contributions.models import (
    Contribution,
    ContributionBatch,
    ContributionBatchStatus,
    ContributionStatus,
    ContributionType,
    EntryMethod,
    PaymentMode,
)
from apps.contributions.tasks import execute_bulk_contribution_batch_task
from apps.members.models import Member, MemberStatus
from apps.notifications.models import (
    ManualAction,
    ManualActionStatus,
    ManualActionType,
    Notification,
    NotificationStatus,
    NotificationType,
)
from apps.notifications.providers.factory import set_sms_provider_instance
from apps.notifications.providers.mock import MockSmsProvider
from apps.notifications.tasks import retry_notification_task
from apps.receipts.models import Receipt
from apps.receipts.services import ReceiptPdfService
from apps.receipts.tasks import generate_receipt_pdf_task


def test_generate_receipt_pdf_task_idempotent_and_escalates(seed_data, system_admin):
    c_type = ContributionType.objects.get(name="Tithe")
    member = Member.objects.create(first_name="Celery", last_name="Pdf", status=MemberStatus.ACTIVE)
    contrib = Contribution.objects.create(
        member=member,
        contribution_type=c_type,
        amount=Decimal("50.00"),
        currency="GHS",
        payment_mode=PaymentMode.CASH,
        entry_method=EntryMethod.MANUAL,
        recorded_by=system_admin,
        status=ContributionStatus.CONFIRMED,
    )
    receipt = Receipt.objects.create(
        contribution=contrib,
        generated_by_user=system_admin,
        pdf_storage_key="receipts/celery/test.pdf",
    )

    # JSON-serializable payload check
    json.dumps({"receipt_id": str(receipt.id), "force": False})

    # When stored PDF already exists, task skips rendering
    with patch("apps.receipts.tasks.get_storage_service") as mock_storage_factory, \
         patch.object(ReceiptPdfService, "generate_and_store_pdf", side_effect=AssertionError("Should skip")):
        mock_storage_factory.return_value.exists.return_value = True
        res = generate_receipt_pdf_task.apply(args=[str(receipt.id)]).get()
        assert res["status"] == "ALREADY_EXISTS"

    # When PDF generation keeps failing past max_retries, creates ManualAction
    with patch("apps.receipts.tasks.get_storage_service") as mock_storage_factory, \
         patch.object(ReceiptPdfService, "generate_and_store_pdf", side_effect=RuntimeError("WeasyPrint crash")):
        mock_storage_factory.return_value.exists.return_value = False
        res = generate_receipt_pdf_task.apply(args=[str(receipt.id)], retries=3).get()
        assert res["status"] == "FAILED_ESCALATED"
        assert ManualAction.objects.filter(
            action_type=ManualActionType.RECEIPT_GENERATION_FAILED,
            related_record_type="Receipt",
            related_record_id=receipt.id,
            status=ManualActionStatus.OPEN,
        ).exists()


def test_retry_notification_task_idempotent_and_escalates(seed_data):
    import uuid

    mock_sms = MockSmsProvider()
    set_sms_provider_instance(mock_sms)
    try:
        sent_notif = Notification.objects.create(
            notification_type=NotificationType.THANK_YOU,
            recipient_phone="0241112222",
            message="Already delivered",
            status=NotificationStatus.DELIVERED,
            attempt_count=1,
            related_record_type="Contribution",
            related_record_id=uuid.uuid4(),
        )
        res_sent = retry_notification_task.apply(args=[str(sent_notif.id)]).get()
        assert res_sent["status"] == "ALREADY_SENT"
        assert len(mock_sms.sent_messages) == 0

        # Failing notification escalates on 3rd attempt
        fail_phone = "0243334444"
        mock_sms.fail_next_n_times_for_phone(fail_phone, 5)
        failing_notif = Notification.objects.create(
            notification_type=NotificationType.THANK_YOU,
            recipient_phone=fail_phone,
            message="Retry me",
            status=NotificationStatus.FAILED,
            attempt_count=2,
            related_record_type="Contribution",
            related_record_id=uuid.uuid4(),
        )
        res_fail = retry_notification_task.apply(args=[str(failing_notif.id)]).get()
        assert res_fail["status"] == "MANUAL_ACTION_REQUIRED"
        failing_notif.refresh_from_db()
        assert failing_notif.status == NotificationStatus.MANUAL_ACTION_REQUIRED
        assert ManualAction.objects.filter(
            related_record_type="Notification",
            related_record_id=failing_notif.id,
            status=ManualActionStatus.OPEN,
        ).exists()
    finally:
        set_sms_provider_instance(None)


def test_execute_bulk_contribution_batch_task_idempotent(seed_data, system_admin):
    c_type = ContributionType.objects.get(name="Tithe")
    member = Member.objects.create(first_name="Batch", last_name="Async", status=MemberStatus.ACTIVE)

    batch = ContributionBatch.objects.create(
        submission_token="celery-batch-token-001",
        created_by=system_admin,
        status=ContributionBatchStatus.PENDING,
        total_amount=Decimal("100.00"),
        row_count=1,
        preview_data=[{
            "row_index": 1,
            "status": "READY",
            "member_id": str(member.id),
            "member_number": member.member_number,
            "member_name": member.full_name,
            "category_id": str(c_type.id),
            "category_name": c_type.name,
            "amount": "100.00",
            "currency": "GHS",
            "payment_mode": PaymentMode.CASH,
            "payment_date": timezone.localdate().isoformat(),
            "reference_number": "CELERY-REF-1",
            "custom_type_description": "",
            "coverage_year": None,
            "coverage_months": [],
        }],
    )

    first = execute_bulk_contribution_batch_task.apply(args=[batch.submission_token, str(system_admin.id)]).get()
    assert first["status"] == "COMPLETED"
    assert first["count"] == 1
    assert Contribution.objects.filter(reference_number="CELERY-REF-1").count() == 1

    # Replay must not create duplicate contributions
    second = execute_bulk_contribution_batch_task.apply(args=[batch.submission_token, str(system_admin.id)]).get()
    assert second["status"] == "REPLAY"
    assert Contribution.objects.filter(reference_number="CELERY-REF-1").count() == 1
