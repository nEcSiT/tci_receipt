"""Requester operations. Every mutation revalidates access and input in a transaction."""
import uuid
from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone
from apps.audit.models import AuditLog
from .forms import DraftForm
from .models import Requisition, RequisitionStatus
from .models import (
    RequisitionAssignment,
    RequisitionApproval,
    ApprovalDecision,
    RequisitionConfig,
    RequisitionDisbursement,
    DisbursementMethod,
    EvidenceStatus,
)
from apps.accounts.models import User
from apps.audit.services import AuditService
from apps.core.models import BusinessSequence


class RequesterService:
    SALT = 'requisitions.requester.v1'

    @classmethod
    def token(cls, req):
        return signing.dumps({'id': str(req.pk), 'version': str(req.access_version),
                              'purpose': 'draft-status'}, salt=cls.SALT)

    @classmethod
    def resolve(cls, token, lock=False):
        try:
            payload = signing.loads(token, salt=cls.SALT,
                                    max_age=settings.REQUISITION_ACCESS_MAX_AGE)
            if payload['purpose'] != 'draft-status':
                raise ValueError()
            qs = Requisition.objects.select_for_update() if lock else Requisition.objects
            return qs.get(pk=payload['id'], access_version=payload['version'])
        except (signing.BadSignature, KeyError, TypeError, ValueError, ValidationError, Requisition.DoesNotExist):
            raise PermissionDenied('This access link is invalid, expired or revoked.')

    @classmethod
    def resolve_by_short_code(cls, code, lock=False):
        clean_code = (code or '').strip()
        if not clean_code or len(clean_code) > 16 or not clean_code.isalnum():
            raise PermissionDenied('This access link is invalid, expired or revoked.')
        try:
            qs = Requisition.objects.select_for_update() if lock else Requisition.objects
            return qs.get(short_code=clean_code)
        except (Requisition.DoesNotExist, ValidationError):
            raise PermissionDenied('This access link is invalid, expired or revoked.')

    @staticmethod
    def audit(req, action):
        # Explicitly anonymous: AuditService otherwise infers any staff browser
        # session, which would misattribute an external requester event.
        AuditLog.objects.create(action=action, entity_type='Requisition', entity_id=req.pk,
                                actor_type='REQUESTER', user=None,
                                new_values={'status': req.status})

    @classmethod
    @transaction.atomic
    def create(cls, creation_key):
        key = uuid.UUID(str(creation_key))
        # Serialize creation with the existing ID sequence lock so a simultaneous
        # retry cannot fail model-level uniqueness validation before get_or_create
        # can recover from a database unique-key race.
        BusinessSequence.objects.select_for_update().get_or_create(
            sequence_type='REQUISITION_NUMBER', defaults={'last_value': 0})
        req, created = Requisition.objects.get_or_create(creation_key=key)
        if created:
            cls.audit(req, 'REQUISITION_DRAFT_CREATED')
        return req


    @classmethod
    def _save_locked(cls, req, data, submit=False):
        if req.status != RequisitionStatus.DRAFT:
            if submit and req.status in (RequisitionStatus.SUBMITTED, RequisitionStatus.PENDING_REVIEW):
                return req  # Retry of successful submission; never edit its fields.
            raise ValidationError('Submitted requests cannot be edited.')
        form = DraftForm(data, instance=req, submitting=submit)
        if not form.is_valid():
            raise ValidationError(dict(form.errors))
        req = form.save(commit=False)
        if submit:
            req.status = RequisitionStatus.SUBMITTED
            req.submitted_at = timezone.now()
        req.save()
        cls.audit(req, 'REQUISITION_SUBMITTED' if submit else 'REQUISITION_DRAFT_SAVED')
        return req

    @classmethod
    @transaction.atomic
    def save(cls, token, data, submit=False):
        req = cls.resolve(token, lock=True)
        return cls._save_locked(req, data, submit=submit)

    @classmethod
    @transaction.atomic
    def save_by_short_code(cls, code, data, submit=False):
        req = cls.resolve_by_short_code(code, lock=True)
        return cls._save_locked(req, data, submit=submit)


class StaffService:
    @staticmethod
    def authorize(actor, permission):
        if not actor or not actor.is_authenticated or not actor.is_active or not actor.has_permission(permission):
            raise PermissionDenied('You do not have permission for this action.')

    @classmethod
    def detail(cls, actor, requisition_id, lock=False, permission='requisition.view', allow_admin_view=False):
        cls.authorize(actor, permission)
        qs = Requisition.objects.select_for_update() if lock else Requisition.objects
        req = qs.get(pk=requisition_id)
        if req.status == RequisitionStatus.DRAFT:
            raise PermissionDenied('Requester drafts are private.')
        assignment = req.current_assignment
        if assignment and assignment.assigned_to_id != actor.pk:
            if allow_admin_view and actor.has_admin_permission:
                return req
            raise PermissionDenied('This request is locked to its current handler.')
        return req

    @classmethod
    def approval_progress(cls, req) -> dict:
        from decimal import Decimal
        threshold = RequisitionConfig.get_ordinary_threshold()
        is_above = (req.amount_requested or Decimal('0.00')) > threshold
        admins = list(User.admin_users().order_by('first_name', 'last_name', 'email'))
        admin_ids = {u.pk for u in admins}
        approved_votes = list(
            req.approvals.filter(decision=ApprovalDecision.APPROVED).select_related('approver')
        )
        voter_ids = {v.approver_id for v in approved_votes if v.approver_id in admin_ids}
        required_count = len(admin_ids) if is_above else 1
        pending_admins = [u.full_name or u.email for u in admins if u.pk not in voter_ids]
        return {
            'threshold': threshold,
            'is_above_threshold': is_above,
            'approved_count': len(voter_ids),
            'required_count': required_count,
            'voter_ids': voter_ids,
            'pending_admins': pending_admins,
        }

    @classmethod
    @transaction.atomic
    def start_working(cls, actor, requisition_id):
        req = cls.detail(actor, requisition_id, lock=True, permission='requisition.review')
        if req.current_assignment and req.status == RequisitionStatus.UNDER_REVIEW:
            return req
        if req.status not in (RequisitionStatus.SUBMITTED, RequisitionStatus.PENDING_REVIEW):
            raise ValidationError('Only pending requests can enter review.')
        RequisitionAssignment.objects.create(requisition=req, assigned_to=actor, assigned_by=actor)
        req.status = RequisitionStatus.UNDER_REVIEW
        req.save()
        AuditService.log(action='REQUISITION_ASSIGNED', entity_type='Requisition', entity_id=req.pk,
                         user=actor, new_values={'handler': str(actor.pk), 'status': req.status})
        return req

    @classmethod
    @transaction.atomic
    def decide(cls, actor, requisition_id, decision, amount=None, reason='', remarks=''):
        from django import forms
        from decimal import Decimal
        from .notifications import queue_decision
        if not actor or not actor.is_authenticated or not actor.is_active or not actor.has_admin_permission:
            raise PermissionDenied('Admin permission is required to approve or reject requisitions.')
        req = cls.detail(actor, requisition_id, lock=True, permission='requisition.view', allow_admin_view=True)
        if decision not in ApprovalDecision.values:
            raise ValidationError('Choose approval or rejection.')
        if req.status != RequisitionStatus.UNDER_REVIEW:
            if req.approvals.filter(approver=actor, decision=decision).exists():
                return req
            if not req.current_assignment and req.status in (RequisitionStatus.SUBMITTED, RequisitionStatus.PENDING_REVIEW):
                raise PermissionDenied('A handler must start working on this request before it can be decided.')
            raise ValidationError('Only a request under review can be decided.')
        if not req.current_assignment:
            raise PermissionDenied('A handler must start working on this request before it can be decided.')
        if decision == ApprovalDecision.APPROVED:
            amount = forms.DecimalField(max_digits=12, decimal_places=2,
                                        min_value=Decimal('0.01')).clean(amount)
            if req.approvals.filter(approver=actor, decision=ApprovalDecision.APPROVED).exists():
                return req
        elif not reason.strip():
            raise ValidationError('A rejection reason is required.')

        RequisitionApproval.objects.create(
            requisition=req,
            approver=actor,
            decision=decision,
            approved_amount=amount if decision == ApprovalDecision.APPROVED else None,
            reason=reason.strip(),
            remarks=remarks.strip(),
        )

        if decision == ApprovalDecision.REJECTED:
            req.status = RequisitionStatus.REJECTED
            req.save()
            if req.current_assignment:
                req.current_assignment.release('Requisition rejected')
            AuditService.log(
                action='REQUISITION_REJECTED',
                entity_type='Requisition',
                entity_id=req.pk,
                user=actor,
                reason=reason.strip(),
                old_values={'status': RequisitionStatus.UNDER_REVIEW},
                new_values={'status': req.status},
            )
            queue_decision(req, decision, actor)
            return req

        progress = cls.approval_progress(req)
        if progress['is_above_threshold']:
            is_final = progress['required_count'] > 0 and progress['approved_count'] >= progress['required_count']
        else:
            is_final = progress['approved_count'] >= 1

        if is_final:
            req.status = RequisitionStatus.PENDING_DISBURSEMENT
            req.save()
            if req.current_assignment:
                req.current_assignment.release('Approval completed')
            AuditService.log(
                action='REQUISITION_APPROVED',
                entity_type='Requisition',
                entity_id=req.pk,
                user=actor,
                reason=reason.strip(),
                old_values={'status': RequisitionStatus.UNDER_REVIEW},
                new_values={'status': req.status, 'approved_amount': str(amount)},
            )
            queue_decision(req, decision, actor)
        else:
            AuditService.log(
                action='REQUISITION_APPROVAL_VOTE',
                entity_type='Requisition',
                entity_id=req.pk,
                user=actor,
                reason=reason.strip(),
                new_values={
                    'approved_amount': str(amount),
                    'votes': f"{progress['approved_count']}/{progress['required_count']}",
                },
            )
        return req

    @classmethod
    @transaction.atomic
    def disburse(
        cls,
        actor,
        requisition_id,
        amount=None,
        method=None,
        recipient_name='',
        recipient_phone='',
        transaction_reference='',
        cash_collector_name='',
        cash_collector_phone='',
        collection_location='',
        remarks='',
    ):
        from django import forms
        from decimal import Decimal
        from .notifications import queue_disbursement

        req = cls.detail(actor, requisition_id, lock=True, permission='requisition.disburse')
        if req.status == RequisitionStatus.DISBURSED:
            return req
        if req.status not in (RequisitionStatus.PENDING_DISBURSEMENT, RequisitionStatus.APPROVED):
            raise ValidationError('Only approved requisitions pending disbursement can be disbursed.')

        approved_amount = req.approved_amount
        if approved_amount is None:
            raise ValidationError('This requisition does not have an approved amount recorded.')

        already_disbursed = req.disbursed_amount
        remaining = approved_amount - already_disbursed
        if remaining <= Decimal('0.00'):
            raise ValidationError('The approved amount has already been fully disbursed.')

        raw_amount = (str(amount).strip() if amount is not None else '') or str(remaining)
        parsed_amount = forms.DecimalField(
            max_digits=12,
            decimal_places=2,
            min_value=Decimal('0.01'),
        ).clean(raw_amount)
        if parsed_amount > remaining:
            raise ValidationError(
                f'Disbursed amount (GHS {parsed_amount:.2f}) cannot exceed the remaining approved balance (GHS {remaining:.2f}).'
            )

        selected_method = (method or req.preferred_disbursement_method or DisbursementMethod.CASH).strip()
        if selected_method not in DisbursementMethod.values:
            raise ValidationError('Select a valid disbursement method.')

        name = (recipient_name or req.requester_name or '').strip()
        if not name:
            raise ValidationError('Recipient name is required to record disbursement.')

        phone = (recipient_phone or req.requester_phone or '').strip()
        tx_ref = (transaction_reference or '').strip() or None
        clean_remarks = (remarks or '').strip() or None

        if selected_method == DisbursementMethod.CASH:
            collector_name = (
                (cash_collector_name or '').strip()
                or (actor.full_name if actor else '')
                or None
            )
            collector_phone = (cash_collector_phone or '').strip() or None
            pickup_location = (collection_location or '').strip() or None
        else:
            collector_name = None
            collector_phone = None
            pickup_location = None

        old_status = req.status
        disbursement = RequisitionDisbursement.objects.create(
            requisition=req,
            amount=parsed_amount,
            method=selected_method,
            recipient_name=name,
            recipient_phone=phone or None,
            transaction_reference=tx_ref,
            cash_collector_name=collector_name,
            cash_collector_phone=collector_phone,
            collection_location=pickup_location,
            processed_by=actor,
            remarks=clean_remarks,
        )
        req.status = RequisitionStatus.DISBURSED
        req.save()

        audit_new_values = {
            'status': req.status,
            'disbursed_amount': str(already_disbursed + parsed_amount),
            'amount': str(parsed_amount),
            'method': selected_method,
            'transaction_reference': tx_ref,
        }
        if selected_method == DisbursementMethod.CASH:
            audit_new_values['cash_collector_name'] = collector_name
            audit_new_values['cash_collector_phone'] = collector_phone
            audit_new_values['collection_location'] = pickup_location

        AuditService.log(
            action='REQUISITION_DISBURSED',
            entity_type='Requisition',
            entity_id=req.pk,
            user=actor,
            old_values={'status': old_status, 'disbursed_amount': str(already_disbursed)},
            new_values=audit_new_values,
        )
        queue_disbursement(req, disbursement, actor)
        return req

    @classmethod
    @transaction.atomic
    def verify_evidence(cls, actor, requisition_id, decision, remarks=''):
        from .notifications import queue_evidence_decision

        req = cls.detail(actor, requisition_id, lock=True, permission='evidence.verify')
        normalized = (decision or '').strip().upper()
        if normalized not in ('ACCEPTED', 'REJECTED'):
            raise ValidationError('Choose whether to accept or reject the submitted proof.')

        clean_remarks = (remarks or '').strip()
        if normalized == 'ACCEPTED' and req.status == RequisitionStatus.COMPLETED:
            return req
        if req.status not in (RequisitionStatus.EVIDENCE_SUBMITTED, RequisitionStatus.UNDER_VERIFICATION):
            raise ValidationError('Proof can only be reviewed after receipt or proof of payment has been submitted.')
        if not req.evidence_files.exists():
            raise ValidationError('No receipt or proof of payment has been submitted yet.')
        if normalized == 'REJECTED' and not clean_remarks:
            raise ValidationError('A reason is required when rejecting the submitted proof/receipt.')

        old_status = req.status
        now = timezone.now()
        pending_qs = req.evidence_files.filter(
            status__in=(EvidenceStatus.UPLOADED, EvidenceStatus.UNDER_REVIEW)
        )
        if not pending_qs.exists():
            pending_qs = req.evidence_files.all()

        target_ev_status = EvidenceStatus.VERIFIED if normalized == 'ACCEPTED' else EvidenceStatus.REJECTED
        reviewed_count = pending_qs.update(
            status=target_ev_status,
            reviewed_by=actor,
            reviewed_at=now,
            review_remarks=clean_remarks or None,
        )

        if normalized == 'ACCEPTED':
            req.status = RequisitionStatus.COMPLETED
            req.save()
            AuditService.log(
                action='REQUISITION_EVIDENCE_ACCEPTED',
                entity_type='Requisition',
                entity_id=req.pk,
                user=actor,
                reason=clean_remarks,
                old_values={'status': old_status},
                new_values={'status': req.status, 'reviewed_files': reviewed_count},
            )
        else:
            req.status = RequisitionStatus.DISBURSED
            req.save()
            AuditService.log(
                action='REQUISITION_EVIDENCE_REJECTED',
                entity_type='Requisition',
                entity_id=req.pk,
                user=actor,
                reason=clean_remarks,
                old_values={'status': old_status},
                new_values={'status': req.status, 'reviewed_files': reviewed_count},
            )

        queue_evidence_decision(req, normalized, clean_remarks, actor)
        return req

