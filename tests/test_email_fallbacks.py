from decimal import Decimal
import pytest
from django.utils import timezone

from apps.accounts.models import Role, UserRole
from apps.audit.models import AuditLog
from apps.contributions.models import Contribution, ContributionStatus, ContributionType, EntryMethod, PaymentMode
from apps.members.models import Member
from apps.notifications.models import ManualAction, Notification, NotificationStatus, NotificationType
from apps.notifications.providers.factory import set_sms_provider_instance
from apps.notifications.providers.mock import MockSmsProvider
from apps.notifications.services import NotificationRetryService
from apps.receipts.models import Receipt
from apps.receipts.services import ReceiptDeliveryService, ReceiptService


@pytest.mark.django_db
def test_automatic_receipt_without_phone_sends_email_fallback_once(seed_data, mailoutbox):
    c_type = ContributionType.objects.get(name="Tithe")
    member = Member.objects.create(
        first_name="Akosua",
        last_name="Owusu",
        email="akosua@tcihlc.org",
    )
    contrib = Contribution.objects.create(
        member=member,
        contribution_type=c_type,
        amount=Decimal("250.00"),
        currency="GHS",
        payment_mode=PaymentMode.CASH,
        entry_method=EntryMethod.MANUAL,
        contribution_date=timezone.localdate(),
        status=ContributionStatus.CONFIRMED,
    )
    receipt = Receipt.objects.create(
        contribution=contrib,
        generated_by_system=True,
        pdf_storage_key="receipts/test_auto.pdf",
    )

    delivery = ReceiptDeliveryService.dispatch_automatic_receipt(receipt)
    assert delivery.status == "FAILED"
    assert len(mailoutbox) == 1
    msg = mailoutbox[0]
    assert msg.to == ["akosua@tcihlc.org"]
    assert receipt.receipt_number in msg.body
    assert "250.00 GHS" in msg.body
    assert "UNKNOWN" not in msg.body

    # Calling again is deduplicated via AuditLog
    sent_again = ReceiptService.send_receipt_email_fallback(receipt)
    assert sent_again is False
    assert len(mailoutbox) == 1
    assert AuditLog.objects.filter(action="RECEIPT_EMAIL_SENT", entity_type="Receipt", entity_id=receipt.id).count() == 1


@pytest.mark.django_db
def test_sms_escalation_sends_admin_alert_and_receipt_email_fallback(seed_data, system_admin, mailoutbox, settings):
    settings.SYSTEM_ADMIN_RECOVERY_EMAIL = "recovery-ops@tcihlc.org"
    settings.PUBLIC_APP_URL = "https://tcireceipt.example"

    c_type = ContributionType.objects.get(name="Offering")
    member = Member.objects.create(
        first_name="Yaw",
        last_name="Boateng",
        email="yaw@tcihlc.org",
    )
    contrib = Contribution.objects.create(
        member=member,
        contribution_type=c_type,
        amount=Decimal("100.00"),
        currency="GHS",
        payment_mode=PaymentMode.CASH,
        entry_method=EntryMethod.MANUAL,
        contribution_date=timezone.localdate(),
        status=ContributionStatus.CONFIRMED,
    )
    receipt = Receipt.objects.create(
        contribution=contrib,
        generated_by_system=True,
        pdf_storage_key="receipts/test_auto.pdf",
    )
    notification = Notification.objects.create(
        notification_type=NotificationType.THANK_YOU,
        recipient_name=member.full_name,
        recipient_phone="0551112222",
        related_record_type="Contribution",
        related_record_id=contrib.id,
        channel="SMS",
        message="Thank you Yaw!",
        status=NotificationStatus.FAILED,
        attempt_count=2,
        failure_reason="Gateway timeout",
    )

    mock_sms = MockSmsProvider()
    mock_sms.should_fail = True
    set_sms_provider_instance(mock_sms)
    try:
        NotificationRetryService.retry_notification(notification, max_attempts=3)
    finally:
        set_sms_provider_instance(None)

    notification.refresh_from_db()
    assert notification.status == NotificationStatus.MANUAL_ACTION_REQUIRED
    action = ManualAction.objects.get(related_record_type="Notification", related_record_id=notification.id)

    assert len(mailoutbox) == 2
    subjects = [m.subject for m in mailoutbox]
    alert_mail = next(m for m in mailoutbox if "Alert" in m.subject)
    receipt_mail = next(m for m in mailoutbox if receipt.receipt_number in m.subject)

    assert set(alert_mail.to) == {system_admin.email, "recovery-ops@tcihlc.org"}
    assert f"/notifications/manual-actions/{action.id}/" in alert_mail.body
    assert "0551112222" in alert_mail.body

    assert receipt_mail.to == ["yaw@tcihlc.org"]
    assert receipt.receipt_number in receipt_mail.body
    assert "0551112222" not in receipt_mail.body
    assert subjects


@pytest.mark.django_db
def test_requisition_sms_escalation_alerts_admin_without_receipt_email(seed_data, system_admin, mailoutbox, settings):
    settings.SYSTEM_ADMIN_RECOVERY_EMAIL = system_admin.email
    notification = Notification.objects.create(
        notification_type=NotificationType.REQUISITION_APPROVED,
        recipient_phone="0559998888",
        related_record_type="Requisition",
        message="Your requisition was approved.",
        status=NotificationStatus.FAILED,
        attempt_count=2,
        failure_reason="Carrier rejected",
    )

    mock_sms = MockSmsProvider()
    mock_sms.should_fail = True
    set_sms_provider_instance(mock_sms)
    try:
        NotificationRetryService.retry_notification(notification, max_attempts=3)
    finally:
        set_sms_provider_instance(None)

    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == [system_admin.email]
    assert "Alert" in mailoutbox[0].subject
