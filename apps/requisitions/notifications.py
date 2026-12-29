"""Durable workflow notifications; delivery occurs only after the decision commits."""
import logging
from django.db import transaction
from apps.notifications.models import Notification, NotificationStatus, NotificationAttempt
from apps.notifications.services import NotificationRetryService

logger = logging.getLogger(__name__)


def dispatch(notification_id):
    # Lock the notification, never the financial record. Retrying cannot replay a
    # decision. A transport failure is retained for the existing retry mechanism.
    with transaction.atomic():
        item = Notification.objects.select_for_update().get(pk=notification_id)
        try:
            with transaction.atomic():
                NotificationRetryService.retry_notification(item)
        except Exception:
            item.refresh_from_db()
            item.status = NotificationStatus.FAILED
            item.attempt_count += 1
            item.failure_reason = 'SMS transport failed; retry required.'
            item.save(update_fields=['status', 'attempt_count', 'failure_reason', 'updated_at'])
            NotificationAttempt.objects.create(notification=item, attempt_number=item.attempt_count,
                status=NotificationStatus.FAILED, failure_reason=item.failure_reason)
            if item.attempt_count >= NotificationRetryService.MAX_ATTEMPTS:
                NotificationRetryService._escalate_to_manual_action(item)
            logger.warning('Requisition notification transport failed: %s', item.pk)


def queue_decision(req, decision, actor):
    if decision == 'APPROVED':
        message = f'{req.requisition_number} approved for GHS {req.approved_amount:.2f}. Awaiting disbursement.'
    else:
        message = f'{req.requisition_number} rejected. Reason: {req.latest_approval.reason}'
    item = Notification.objects.create(notification_type='REQUISITION_' + decision,
        recipient_phone=req.requester_phone, recipient_name=req.requester_name,
        related_record_type='Requisition', related_record_id=req.pk,
        message=message, status=NotificationStatus.PENDING)
    transaction.on_commit(lambda: dispatch(item.pk), robust=True)
    return item


def _build_requisition_short_url(req):
    if not req.short_code:
        return ''
    from django.conf import settings
    from django.urls import reverse
    base = (getattr(settings, 'PUBLIC_APP_URL', '') or 'https://portal.tcihlc.org').strip().rstrip('/')
    if not base.startswith('http://') and not base.startswith('https://'):
        base = f'https://{base}'
    if not getattr(settings, 'DEBUG', False) and base.startswith('http://'):
        base = 'https://' + base[len('http://'):]
    return f"{base}{reverse('requisition_short_link', args=[req.short_code])}"


def queue_disbursement(req, disbursement, actor):
    from .models import DisbursementMethod

    short_url = _build_requisition_short_url(req)
    if disbursement.method == DisbursementMethod.CASH:
        collector = (disbursement.cash_collector_name or '').strip()
        if not collector and disbursement.processed_by_id:
            collector = (disbursement.processed_by.full_name or disbursement.processed_by.email or '').strip()
        if collector:
            phone_part = f' ({disbursement.cash_collector_phone})' if disbursement.cash_collector_phone else ''
            location_part = f' at {disbursement.collection_location}' if disbursement.collection_location else ''
            pickup_part = f' Please collect the cash from {collector}{phone_part}{location_part}.'
        else:
            pickup_part = ' Please contact the finance office to collect the cash.'
        link_part = f' After use, upload receipt/proof here: {short_url}' if short_url else ''
        message = (
            f'{req.requisition_number}: GHS {disbursement.amount:.2f} cash is ready for collection.'
            f'{pickup_part}{link_part}'
        )
    elif disbursement.method in (DisbursementMethod.MOBILE_MONEY, DisbursementMethod.BANK_TRANSFER):
        ref = f' Ref: {disbursement.transaction_reference}.' if disbursement.transaction_reference else ''
        link_part = f' After use, upload receipt/proof here: {short_url}' if short_url else ''
        message = (
            f'{req.requisition_number}: GHS {disbursement.amount:.2f} has been sent directly '
            f'via {disbursement.get_method_display()} to {disbursement.recipient_name}.{ref}{link_part}'
        )
    else:
        ref = f' Ref: {disbursement.transaction_reference}.' if disbursement.transaction_reference else ''
        link_part = f' Submit receipt/proof of payment after use: {short_url}' if short_url else ''
        message = (
            f'{req.requisition_number} disbursed: GHS {disbursement.amount:.2f} '
            f'via {disbursement.get_method_display()} to {disbursement.recipient_name}.{ref}{link_part}'
        )
    item = Notification.objects.create(
        notification_type='REQUISITION_DISBURSED',
        recipient_phone=disbursement.recipient_phone or req.requester_phone,
        recipient_name=disbursement.recipient_name or req.requester_name,
        related_record_type='Requisition',
        related_record_id=req.pk,
        message=message,
        status=NotificationStatus.PENDING,
    )
    transaction.on_commit(lambda: dispatch(item.pk), robust=True)
    return item


def queue_evidence_decision(req, decision, remarks, actor):
    clean_remarks = (remarks or '').strip()
    if decision == 'ACCEPTED':
        note_part = f' Note: {clean_remarks}' if clean_remarks else ''
        message = (
            f'{req.requisition_number}: Your receipt/proof of payment has been accepted '
            f'and this requisition is now closed/completed.{note_part} Thank you.'
        )
        notification_type = 'EVIDENCE_ACCEPTED'
    else:
        short_url = _build_requisition_short_url(req)
        link_part = f' Please upload a valid receipt/proof here: {short_url}' if short_url else ''
        reason_part = f' Reason: {clean_remarks}.' if clean_remarks else ''
        message = (
            f'{req.requisition_number}: Your receipt/proof of payment was rejected.'
            f'{reason_part}{link_part}'
        )
        notification_type = 'EVIDENCE_REJECTED'

    item = Notification.objects.create(
        notification_type=notification_type,
        recipient_phone=req.requester_phone,
        recipient_name=req.requester_name,
        related_record_type='Requisition',
        related_record_id=req.pk,
        message=message,
        status=NotificationStatus.PENDING,
    )
    transaction.on_commit(lambda: dispatch(item.pk), robust=True)
    return item
