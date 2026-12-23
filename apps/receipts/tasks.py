import logging
from celery import shared_task
from django.db import transaction

from apps.core.services.storage import get_storage_service
from apps.notifications.models import (
    ManualAction,
    ManualActionPriority,
    ManualActionStatus,
    ManualActionType,
)
from apps.receipts.models import Receipt, ReceiptStatus

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=3, default_retry_delay=10)
def generate_receipt_pdf_task(self, receipt_id: str, force: bool = False) -> dict:
    """
    Renders and stores the PDF for a Receipt asynchronously.
    Idempotent: skips rendering when the stored PDF already exists unless force=True.
    Escalates to a ManualAction after exhausting retries.
    """
    from apps.receipts.services import ReceiptPdfService

    receipt = (
        Receipt.all_objects.select_related(
            "contribution",
            "contribution__member",
            "contribution__temporary_contributor",
            "contribution__contribution_type",
        )
        .filter(id=receipt_id)
        .first()
    )
    if not receipt:
        return {"status": "MISSING", "receipt_id": receipt_id}

    if receipt.status == ReceiptStatus.DELETED and not force:
        return {"status": "SKIPPED_DELETED", "receipt_id": receipt_id}

    storage = get_storage_service()
    if receipt.pdf_storage_key and not force and storage.exists(receipt.pdf_storage_key):
        return {"status": "ALREADY_EXISTS", "receipt_id": receipt_id, "storage_key": receipt.pdf_storage_key}

    try:
        storage_key = ReceiptPdfService.generate_and_store_pdf(receipt)
        if receipt.pdf_storage_key != storage_key:
            receipt.pdf_storage_key = storage_key
            receipt.save(update_fields=["pdf_storage_key", "updated_at"])
        return {"status": "GENERATED", "receipt_id": receipt_id, "storage_key": storage_key}
    except Exception as exc:
        logger.exception("PDF generation task failed for receipt %s (attempt %s)", receipt_id, self.request.retries + 1)
        if self.request.retries >= self.max_retries:
            ManualAction.objects.get_or_create(
                action_type=ManualActionType.RECEIPT_GENERATION_FAILED,
                related_record_type="Receipt",
                related_record_id=receipt.id,
                defaults={
                    "description": f"PDF generation for receipt {receipt.receipt_number} failed after {self.request.retries + 1} attempts: {exc}",
                    "attempt_count": self.request.retries + 1,
                    "priority": ManualActionPriority.HIGH,
                    "status": ManualActionStatus.OPEN,
                },
            )
            return {"status": "FAILED_ESCALATED", "receipt_id": receipt_id, "error": str(exc)}
        countdown = (2 ** self.request.retries) * 10
        raise self.retry(exc=exc, countdown=countdown)


def enqueue_receipt_pdf_generation(receipt_id, force: bool = False) -> None:
    """Schedules PDF generation after the surrounding DB transaction commits."""
    rid = str(receipt_id)
    transaction.on_commit(lambda: generate_receipt_pdf_task.delay(rid, force=force))
