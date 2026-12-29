import uuid
from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, FileResponse
from io import BytesIO
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_http_methods
from apps.audit.services import AuditService
from apps.core.utils.security import get_client_ip, is_rate_limited
from .forms import DraftForm
from .models import (
    DisbursementMethod,
    EVIDENCE_PHASE_STATUSES,
    EVIDENCE_UPLOAD_ALLOWED_STATUSES,
    EvidenceStatus,
    Requisition,
    RequisitionConfig,
    RequisitionStatus,
)
from .services import RequesterService, StaffService
from .uploads import (
    add_attachments,
    add_attachments_by_short_code,
    add_evidence,
    add_evidence_by_short_code,
    private_storage,
)
from django.core.paginator import Paginator
from django.db.models import Q
from django.contrib.auth.decorators import login_required
from django.contrib import messages


def private_response(response):
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'same-origin'
    response['X-Robots-Tag'] = 'noindex, nofollow'
    return response


def _build_short_url(request, req):
    if not req.short_code:
        return ''
    return request.build_absolute_uri(reverse('requisition_short_link', args=[req.short_code]))


def _serve_private_file(file_obj, inline=False):
    if not file_obj:
        raise Http404
    try:
        content = private_storage().get(file_obj.storage_key)
    except FileNotFoundError:
        raise Http404
    if inline:
        content_type = file_obj.file_type or 'application/octet-stream'
        if content_type == 'text/plain':
            content_type = 'text/plain; charset=utf-8'
        response = FileResponse(
            BytesIO(content),
            as_attachment=False,
            filename=file_obj.file_name,
            content_type=content_type,
        )
    else:
        response = FileResponse(
            BytesIO(content),
            as_attachment=True,
            filename=file_obj.file_name,
            content_type='application/octet-stream',
        )
    response['X-Content-Type-Options'] = 'nosniff'
    return private_response(response)


def _file_preview_meta(file_obj, download_url):
    mime = (file_obj.file_type or '').lower()
    name = (file_obj.file_name or '').lower()
    ext = name.rsplit('.', 1)[-1] if '.' in name else ''
    is_image = mime.startswith('image/') or ext in ('jpg', 'jpeg', 'png')
    is_pdf = mime == 'application/pdf' or ext == 'pdf'
    return {
        'id': file_obj.id,
        'file_name': file_obj.file_name,
        'file_type': file_obj.file_type,
        'file_size': file_obj.file_size,
        'created_at': file_obj.created_at,
        'download_url': download_url,
        'inline_url': f'{download_url}?inline=1',
        'is_image': is_image,
        'is_pdf': is_pdf,
    }


def _phase_context(status):
    if status in (RequisitionStatus.SUBMITTED, RequisitionStatus.PENDING_REVIEW):
        active_index = 0
        active_phase = 'review'
    elif status in (RequisitionStatus.UNDER_REVIEW, RequisitionStatus.REJECTED):
        active_index = 1
        active_phase = 'approval'
    elif status in (RequisitionStatus.APPROVED, RequisitionStatus.PENDING_DISBURSEMENT):
        active_index = 2
        active_phase = 'disbursement'
    else:
        active_index = 3
        active_phase = 'proof'

    is_rejected = status == RequisitionStatus.REJECTED
    is_completed = status == RequisitionStatus.COMPLETED

    def _state(idx):
        if is_rejected:
            if idx < 1:
                return 'done'
            if idx == 1:
                return 'rejected'
            return 'disabled'
        if is_completed:
            return 'done'
        if idx < active_index:
            return 'done'
        if idx == active_index:
            return 'active'
        return 'upcoming'

    phases = [
        {'key': 'review', 'number': 1, 'title': 'Request & Review', 'state': _state(0)},
        {'key': 'approval', 'number': 2, 'title': 'Approval Decision', 'state': _state(1)},
        {'key': 'disbursement', 'number': 3, 'title': 'Disbursement', 'state': _state(2)},
        {'key': 'proof', 'number': 4, 'title': 'Proof & Completion', 'state': _state(3)},
    ]
    return active_phase, phases


def _handle_requester_view(request, req, *, is_short, token=None, short_code=None):
    form = DraftForm(instance=req)
    error = None
    is_evidence_mode = req.status in EVIDENCE_PHASE_STATUSES
    can_upload_evidence = req.status in EVIDENCE_UPLOAD_ALLOWED_STATUSES

    if request.method == 'POST':
        action = request.POST.get('action', '')
        try:
            if action == 'upload_evidence':
                if is_short:
                    add_evidence_by_short_code(short_code, request.FILES.getlist('evidence_files'))
                else:
                    add_evidence(token, request.FILES.getlist('evidence_files'))
                messages.success(request, 'Receipt / proof of payment submitted successfully.')
            elif is_evidence_mode:
                raise ValidationError('This requisition is approved. Only receipt or proof of payment submissions are accepted here.')
            elif action == 'upload':
                if is_short:
                    add_attachments_by_short_code(short_code, request.FILES.getlist('documents'))
                else:
                    add_attachments(token, request.FILES.getlist('documents'))
            else:
                uploaded_docs = request.FILES.getlist('documents')
                is_submit = action == 'submit'
                if uploaded_docs and req.status == RequisitionStatus.DRAFT:
                    # Validate form fields first before storing uploaded files.
                    check_form = DraftForm(request.POST, instance=req, submitting=is_submit)
                    if not check_form.is_valid():
                        raise ValidationError(dict(check_form.errors))
                    if is_short:
                        RequesterService.save_by_short_code(short_code, request.POST, submit=False)
                        add_attachments_by_short_code(short_code, uploaded_docs)
                        if is_submit:
                            RequesterService.save_by_short_code(short_code, request.POST, submit=True)
                    else:
                        RequesterService.save(token, request.POST, submit=False)
                        add_attachments(token, uploaded_docs)
                        if is_submit:
                            RequesterService.save(token, request.POST, submit=True)
                else:
                    if is_short:
                        RequesterService.save_by_short_code(short_code, request.POST, submit=is_submit)
                    else:
                        RequesterService.save(token, request.POST, submit=is_submit)
            if is_short:
                return private_response(redirect('requisition_short_link', code=short_code))
            return private_response(redirect('requisitions:requester', token=token))
        except ValidationError as exc:
            error = list(exc.messages)
            if request.FILES.getlist('documents') and action != 'upload_evidence':
                error.append('If you had selected supporting document(s), please re-select them before saving or submitting again.')
            req.refresh_from_db()
            is_evidence_mode = req.status in EVIDENCE_PHASE_STATUSES
            can_upload_evidence = req.status in EVIDENCE_UPLOAD_ALLOWED_STATUSES
            if not is_evidence_mode:
                form = DraftForm(request.POST, instance=req, submitting=action == 'submit')
                form.is_valid()

    max_bytes = settings.REQUISITION_UPLOAD_MAX_BYTES
    max_mb = max_bytes / (1024 * 1024)
    max_file_mb_display = f"{int(max_mb)} MB" if max_mb.is_integer() else f"{max_mb:.1f} MB"

    attachment_items = [
        _file_preview_meta(
            file,
            reverse('requisition_short_attachment', args=[short_code, file.id])
            if is_short
            else reverse('requisitions:attachment', args=[token, file.id]),
        )
        for file in req.attachments.all()
    ]
    evidence_items = [
        {
            **_file_preview_meta(
                ev,
                reverse('requisition_short_evidence', args=[short_code, ev.id])
                if is_short
                else reverse('requisitions:evidence_file', args=[token, ev.id]),
            ),
            'status': ev.status,
            'status_display': ev.get_status_display(),
            'review_remarks': ev.review_remarks or '',
        }
        for ev in req.evidence_files.all()
    ]

    latest_rejected_evidence = (
        req.evidence_files.filter(status=EvidenceStatus.REJECTED)
        .order_by('-reviewed_at', '-created_at')
        .first()
        if is_evidence_mode
        else None
    )
    is_evidence_rejected = bool(can_upload_evidence and latest_rejected_evidence)
    latest_rejected_reason = (
        (latest_rejected_evidence.review_remarks or '').strip()
        if latest_rejected_evidence
        else ''
    )

    share_url = _build_short_url(request, req) or request.build_absolute_uri()
    return private_response(render(request, 'requisitions/requester.html', {
        'requisition': req,
        'form': form,
        'error': error,
        'is_draft': req.status == RequisitionStatus.DRAFT,
        'is_evidence_mode': is_evidence_mode,
        'can_upload_evidence': can_upload_evidence,
        'is_evidence_rejected': is_evidence_rejected,
        'latest_rejected_reason': latest_rejected_reason,
        'show_reopen_form': bool(is_evidence_rejected and error),
        'latest_disbursement': req.latest_disbursement if is_evidence_mode else None,
        'resume_url': share_url,
        'access_days': settings.REQUISITION_ACCESS_MAX_AGE // 86400,
        'attachments': attachment_items,
        'evidence_items': evidence_items,
        'is_short_link': is_short,
        'token': token,
        'max_file_bytes': max_bytes,
        'max_file_mb_display': max_file_mb_display,
        'max_file_count': settings.REQUISITION_UPLOAD_MAX_COUNT,
    }, status=400 if error else 200))


@require_http_methods(['GET', 'POST'])
def portal(request):
    if not settings.REQUISITION_PORTAL_ENABLED:
        raise Http404
    if request.method == 'POST':
        client_ip = get_client_ip(request)
        if is_rate_limited(f"req-portal-create:{client_ip}", limit=20, timeout=600):
            return private_response(render(request, 'requisitions/start.html',
                {'error': 'Too many requests. Please wait a few minutes before creating another requisition.'}, status=429))
        try:
            key = signing.loads(request.POST.get('creation_key', ''),
                                salt='requisitions.create', max_age=3600)
        except signing.BadSignature:
            return private_response(render(request, 'requisitions/start.html',
                {'error': 'This form expired. Reload the page to begin again.'}, status=400))
        req = RequesterService.create(key)
        return private_response(redirect('requisition_short_link', code=req.short_code))
    key = signing.dumps(str(uuid.uuid4()), salt='requisitions.create')
    return private_response(render(request, 'requisitions/start.html', {'creation_key': key}))


@require_http_methods(['GET', 'POST'])
def requester(request, token):
    if not settings.REQUISITION_PORTAL_ENABLED:
        raise Http404
    req = RequesterService.resolve(token)
    return _handle_requester_view(request, req, is_short=False, token=token)


@require_http_methods(['GET', 'POST'])
def short_requester(request, code):
    if not settings.REQUISITION_PORTAL_ENABLED:
        raise Http404
    client_ip = get_client_ip(request)
    if is_rate_limited(f"req-short-access:{client_ip}", limit=60, timeout=300):
        return private_response(render(request, 'requisitions/start.html',
            {'error': 'Too many requests. Please wait a moment and try again.'}, status=429))
    req = RequesterService.resolve_by_short_code(code)
    return _handle_requester_view(request, req, is_short=True, short_code=req.short_code)


@xframe_options_sameorigin
@require_http_methods(['GET'])
def attachment(request, token, file_id):
    if not settings.REQUISITION_PORTAL_ENABLED:
        raise Http404
    req = RequesterService.resolve(token)
    return _serve_private_file(req.attachments.filter(pk=file_id).first(), inline=request.GET.get('inline') == '1')


@xframe_options_sameorigin
@require_http_methods(['GET'])
def short_attachment(request, code, file_id):
    if not settings.REQUISITION_PORTAL_ENABLED:
        raise Http404
    req = RequesterService.resolve_by_short_code(code)
    return _serve_private_file(req.attachments.filter(pk=file_id).first(), inline=request.GET.get('inline') == '1')


@xframe_options_sameorigin
@require_http_methods(['GET'])
def evidence_file(request, token, file_id):
    if not settings.REQUISITION_PORTAL_ENABLED:
        raise Http404
    req = RequesterService.resolve(token)
    return _serve_private_file(req.evidence_files.filter(pk=file_id).first(), inline=request.GET.get('inline') == '1')


@xframe_options_sameorigin
@require_http_methods(['GET'])
def short_evidence(request, code, file_id):
    if not settings.REQUISITION_PORTAL_ENABLED:
        raise Http404
    req = RequesterService.resolve_by_short_code(code)
    return _serve_private_file(req.evidence_files.filter(pk=file_id).first(), inline=request.GET.get('inline') == '1')


@login_required
@require_http_methods(['GET', 'POST'])
def queue(request):
    StaffService.authorize(request.user, 'requisition.view')
    if request.method == 'POST':
        if not request.user.has_admin_permission:
            raise PermissionDenied('Admin permission is required to update the requisition threshold.')
        from django import forms
        from decimal import Decimal
        try:
            raw_threshold = request.POST.get('ordinary_amount_threshold', '')
            amount = forms.DecimalField(
                max_digits=12,
                decimal_places=2,
                min_value=Decimal('0.00'),
            ).clean(raw_threshold)
            cfg = RequisitionConfig.set_ordinary_threshold(amount, actor=request.user)
            AuditService.log(
                action='REQUISITION_THRESHOLD_UPDATED',
                entity_type='RequisitionConfig',
                entity_id=cfg.pk,
                user=request.user,
                new_values={'ordinary_amount_threshold': str(amount)},
            )
            messages.success(request, f'Ordinary requisition threshold updated to GHS {amount:.2f}.')
        except ValidationError as exc:
            messages.error(request, ' '.join(exc.messages))
        return redirect('requisitions:queue')

    qs = Requisition.objects.exclude(status=RequisitionStatus.DRAFT).prefetch_related('assignments__assigned_to')
    query = request.GET.get('q', '').strip()
    if query:
        qs = qs.filter(
            Q(requester_name__icontains=query)
            | Q(requisition_number__icontains=query)
            | Q(purpose__icontains=query)
            | Q(ministry__icontains=query)
            | Q(department__icontains=query)
        )
    status = request.GET.get('status')
    if status in RequisitionStatus.values:
        qs = qs.filter(status=status)
    if request.GET.get('work') == 'mine':
        qs = qs.filter(assignments__is_current=True, assignments__assigned_to=request.user)
    elif request.GET.get('work') == 'unassigned':
        qs = qs.exclude(assignments__is_current=True)
    from django import forms
    date_field = forms.DateField(required=False)
    error = None
    try:
        for param, lookup in [('from', 'submitted_at__date__gte'), ('to', 'submitted_at__date__lte')]:
            date = date_field.clean(request.GET.get(param))
            if date:
                qs = qs.filter(**{lookup: date})
    except ValidationError:
        error = 'Enter valid dates.'
        qs = qs.none()
    page = Paginator(qs, 25).get_page(request.GET.get('page'))
    for item in page:
        assignment = item.current_assignment
        if not assignment or assignment.assigned_to_id == request.user.id:
            item.share_url = _build_short_url(request, item)
        else:
            item.share_url = ''
    return render(request, 'requisitions/queue.html', {
        'page': page,
        'statuses': RequisitionStatus.choices,
        'error': error,
        'ordinary_threshold': RequisitionConfig.get_ordinary_threshold(),
    })


@login_required
@require_http_methods(['GET', 'POST'])
def detail(request, requisition_id):
    try:
        if request.method == 'POST':
            action = request.POST.get('action', '')
            try:
                if action in ('APPROVED', 'REJECTED'):
                    req = StaffService.decide(request.user, requisition_id, action,
                        amount=request.POST.get('amount'), reason=request.POST.get('reason', ''),
                        remarks=request.POST.get('remarks', ''))
                    if action == 'REJECTED':
                        messages.success(request, 'Requisition rejected.')
                    elif req.status == RequisitionStatus.PENDING_DISBURSEMENT:
                        messages.success(request, 'Requisition approved and moved to Pending Disbursement.')
                    else:
                        messages.success(request, 'Your approval vote has been recorded. Waiting for remaining required approval(s).')
                elif action == 'DISBURSED':
                    StaffService.disburse(
                        request.user,
                        requisition_id,
                        amount=request.POST.get('amount'),
                        method=request.POST.get('method'),
                        recipient_name=request.POST.get('recipient_name', ''),
                        recipient_phone=request.POST.get('recipient_phone', ''),
                        transaction_reference=request.POST.get('transaction_reference', ''),
                        cash_collector_name=request.POST.get('cash_collector_name', ''),
                        cash_collector_phone=request.POST.get('cash_collector_phone', ''),
                        collection_location=request.POST.get('collection_location', ''),
                        remarks=request.POST.get('remarks', ''),
                    )
                    messages.success(request, 'Requisition marked as Disbursed.')
                elif action in ('EVIDENCE_ACCEPTED', 'EVIDENCE_REJECTED'):
                    decision = 'ACCEPTED' if action == 'EVIDENCE_ACCEPTED' else 'REJECTED'
                    StaffService.verify_evidence(
                        request.user,
                        requisition_id,
                        decision,
                        remarks=request.POST.get('evidence_remarks', ''),
                    )
                    if decision == 'ACCEPTED':
                        messages.success(request, 'Proof accepted. Requisition closed and marked as Completed. Confirmation SMS queued.')
                    else:
                        messages.success(request, 'Proof rejected. Requester notified via SMS to upload a corrected receipt/proof.')
                else:
                    StaffService.start_working(request.user, requisition_id)
                    messages.success(request, 'Requisition assigned to you and moved to Under Review.')
            except ValidationError as exc:
                messages.error(request, ' '.join(exc.messages))
            return redirect('requisitions:detail', requisition_id=requisition_id)
        req = StaffService.detail(request.user, requisition_id, allow_admin_view=True)
    except Requisition.DoesNotExist:
        raise Http404
    can_disburse = req.status in (RequisitionStatus.PENDING_DISBURSEMENT, RequisitionStatus.APPROVED)
    remaining_amount = None
    if req.approved_amount is not None:
        remaining_amount = max(req.approved_amount - req.disbursed_amount, 0)
    assignment = req.current_assignment
    is_locked_to_other = bool(assignment and assignment.assigned_to_id != request.user.pk)
    progress = StaffService.approval_progress(req)
    has_user_voted = request.user.pk in progress['voter_ids']
    can_vote = (
        req.status == RequisitionStatus.UNDER_REVIEW
        and request.user.has_admin_permission
        and not has_user_voted
    )
    previous_approved_amount = (
        req.approvals.filter(decision='APPROVED')
        .order_by('-created_at')
        .values_list('approved_amount', flat=True)
        .first()
    )
    active_phase, phases = _phase_context(req.status)
    attachment_items = [
        _file_preview_meta(file, reverse('requisitions:staff_attachment', args=[req.id, file.id]))
        for file in req.attachments.all()
    ]
    evidence_items = [
        {
            **_file_preview_meta(ev, reverse('requisitions:staff_evidence', args=[req.id, ev.id])),
            'status': ev.status,
            'status_display': ev.get_status_display(),
            'uploader_name': ev.uploader_name,
            'review_remarks': ev.review_remarks or '',
        }
        for ev in req.evidence_files.all()
    ]
    can_verify_evidence = (
        req.status in (RequisitionStatus.EVIDENCE_SUBMITTED, RequisitionStatus.UNDER_VERIFICATION)
        and bool(evidence_items)
        and not is_locked_to_other
    )
    return render(request, 'requisitions/detail.html', {
        'requisition': req,
        'pending': req.status in (RequisitionStatus.SUBMITTED, RequisitionStatus.PENDING_REVIEW),
        'can_disburse': can_disburse and not is_locked_to_other,
        'can_verify_evidence': can_verify_evidence,
        'remaining_amount': remaining_amount,
        'disbursement_methods': DisbursementMethod.choices,
        'default_collector_name': request.user.full_name or request.user.email,
        'share_url': _build_short_url(request, req) if not is_locked_to_other else '',
        'attachment_items': attachment_items,
        'evidence_items': evidence_items,
        'evidence_files': req.evidence_files.all(),
        'is_locked_to_other': is_locked_to_other,
        'approval_progress': progress,
        'has_user_voted': has_user_voted,
        'can_vote': can_vote,
        'suggested_approved_amount': previous_approved_amount or req.amount_requested,
        'active_phase': active_phase,
        'phases': phases,
        'latest_disbursement': req.latest_disbursement,
    })


@login_required
@xframe_options_sameorigin
@require_http_methods(['GET'])
def staff_attachment(request, requisition_id, file_id):
    try:
        req = StaffService.detail(request.user, requisition_id, allow_admin_view=True)
    except Requisition.DoesNotExist:
        raise Http404
    return _serve_private_file(req.attachments.filter(pk=file_id).first(), inline=request.GET.get('inline') == '1')


@login_required
@xframe_options_sameorigin
@require_http_methods(['GET'])
def staff_evidence(request, requisition_id, file_id):
    try:
        req = StaffService.detail(request.user, requisition_id, allow_admin_view=True)
    except Requisition.DoesNotExist:
        raise Http404
    return _serve_private_file(req.evidence_files.filter(pk=file_id).first(), inline=request.GET.get('inline') == '1')
