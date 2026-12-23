import logging
from celery import shared_task
from django.db import transaction

from apps.notifications.models import Notification, NotificationStatus

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=3, default_retry_delay=15)
def retry_notification_task(self, notification_id: str) -> dict:
    """
    Retries a persisted Notification asynchronously with exponential backoff.
    Idempotent: returns immediately if already SENT, DELIVERED, or escalated.
    On 3rd failure, NotificationRetryService escalates to a ManualAction.
    """
    from apps.notifications.services import NotificationRetryService

    notification = Notification.objects.filter(id=notification_id).first()
    if not notification:
        return {"status": "MISSING", "notification_id": notification_id}

    if notification.status in (NotificationStatus.SENT, NotificationStatus.DELIVERED):
        return {"status": "ALREADY_SENT", "notification_id": notification_id}

    if notification.status == NotificationStatus.MANUAL_ACTION_REQUIRED:
        return {"status": "MANUAL_ACTION_REQUIRED", "notification_id": notification_id}

    updated = NotificationRetryService.retry_notification(
        notification,
        max_attempts=NotificationRetryService.MAX_ATTEMPTS,
    )

    if updated.status in (NotificationStatus.SENT, NotificationStatus.DELIVERED):
        return {"status": updated.status, "notification_id": notification_id, "attempt_count": updated.attempt_count}

    if updated.status == NotificationStatus.MANUAL_ACTION_REQUIRED or updated.attempt_count >= NotificationRetryService.MAX_ATTEMPTS:
        return {"status": "MANUAL_ACTION_REQUIRED", "notification_id": notification_id, "attempt_count": updated.attempt_count}

    if self.request.retries < self.max_retries:
        countdown = (2 ** self.request.retries) * 15
        raise self.retry(countdown=countdown)

    return {"status": updated.status, "notification_id": notification_id, "attempt_count": updated.attempt_count}


@shared_task(ignore_result=True)
def retry_failed_notifications_task() -> None:
    """Periodic/manual task that retries all eligible failed notifications."""
    from apps.notifications.services import NotificationRetryService

    NotificationRetryService.retry_all_failed_notifications(
        max_attempts=NotificationRetryService.MAX_ATTEMPTS,
    )


def enqueue_notification_retry(notification_id) -> None:
    """Schedules an async notification retry after transaction commit."""
    nid = str(notification_id)
    transaction.on_commit(lambda: retry_notification_task.delay(nid))
