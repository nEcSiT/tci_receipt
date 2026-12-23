import uuid

import pytest
from django.test import Client

from apps.accounts.models import Role, User, UserRole
from apps.audit.models import AuditLog
from apps.notifications.models import (
    ManualAction,
    ManualActionPriority,
    ManualActionStatus,
    ManualActionType,
    Notification,
    NotificationStatus,
    NotificationType,
)
from apps.notifications.providers.factory import set_sms_provider_instance
from apps.notifications.providers.mock import MockSmsProvider


@pytest.fixture
def plain_user(db):
    user = User.objects.create_user(
        email="plain_ma@tcihlc.org",
        password="ValidPassword123!",
        first_name="Plain",
        last_name="Staff",
    )
    role = Role.objects.create(name="Plain MA Role")
    UserRole.objects.create(user=user, role=role)
    return user


def test_manual_action_queue_permissions_and_dashboard_count(seed_data, system_admin, plain_user):
    action = ManualAction.objects.create(
        action_type=ManualActionType.MERCHANT_TRANSACTION,
        description="Merchant transaction awaiting manual review",
        priority=ManualActionPriority.HIGH,
        status=ManualActionStatus.OPEN,
    )

    client = Client()
    client.force_login(plain_user)
    assert client.get("/notifications/manual-actions/").status_code == 403
    assert client.get(f"/notifications/manual-actions/{action.id}/").status_code == 403
    assert client.post(f"/notifications/manual-actions/{action.id}/resolve/", {"resolution_notes": "nope"}).status_code == 403

    client.force_login(system_admin)
    list_resp = client.get("/notifications/manual-actions/")
    assert list_resp.status_code == 200
    assert list_resp.context["open_count"] >= 1
    assert "Merchant transaction awaiting manual review" in list_resp.content.decode()

    dash = client.get("/dashboard/")
    assert dash.status_code == 200
    assert dash.context["manual_actions_count"] >= 1


def test_manual_action_resolve_requires_notes_and_logs_audit(seed_data, system_admin):
    action = ManualAction.objects.create(
        action_type=ManualActionType.DUPLICATE_TRANSACTION_REVIEW,
        description="Duplicate ref conflict",
        priority=ManualActionPriority.HIGH,
        status=ManualActionStatus.OPEN,
    )

    client = Client()
    client.force_login(system_admin)

    # Empty notes rejected without resolving
    client.post(f"/notifications/manual-actions/{action.id}/resolve/", {"resolution_notes": "   "})
    action.refresh_from_db()
    assert action.status == ManualActionStatus.OPEN

    # Valid notes resolve and emit audit log
    resp = client.post(
        f"/notifications/manual-actions/{action.id}/resolve/",
        {"resolution_notes": "Verified with treasury ledger."},
    )
    assert resp.status_code == 302
    action.refresh_from_db()
    assert action.status == ManualActionStatus.RESOLVED
    assert action.resolved_by == system_admin
    assert action.resolution_notes == "Verified with treasury ledger."
    assert AuditLog.objects.filter(action="MANUAL_ACTION_RESOLVED", entity_id=action.id).exists()


def test_manual_action_retry_resolves_notification(seed_data, system_admin):
    mock_sms = MockSmsProvider()
    set_sms_provider_instance(mock_sms)
    try:
        notif = Notification.objects.create(
            notification_type=NotificationType.THANK_YOU,
            recipient_phone="0249990001",
            message="Thank you!",
            status=NotificationStatus.MANUAL_ACTION_REQUIRED,
            attempt_count=3,
            related_record_type="Contribution",
            related_record_id=uuid.uuid4(),
        )
        action = ManualAction.objects.create(
            action_type=ManualActionType.THANK_YOU_NOTIFICATION_FAILED,
            related_record_type="Notification",
            related_record_id=notif.id,
            description="SMS failed after 3 attempts",
            attempt_count=3,
            status=ManualActionStatus.OPEN,
        )

        client = Client()
        client.force_login(system_admin)
        resp = client.post(f"/notifications/manual-actions/{action.id}/retry/")
        assert resp.status_code == 302
        action.refresh_from_db()
        notif.refresh_from_db()
        assert notif.status in (NotificationStatus.SENT, NotificationStatus.DELIVERED)
        assert action.status == ManualActionStatus.RESOLVED
        assert AuditLog.objects.filter(action="MANUAL_ACTION_RETRY_TRIGGERED", entity_id=action.id).exists()
    finally:
        set_sms_provider_instance(None)
