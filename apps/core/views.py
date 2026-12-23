import logging
from decimal import Decimal
from django.db import connection
from django.db.models import Sum
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import render, redirect
from django.urls import reverse
from django.utils import timezone
from django.views import View

from apps.accounts.models import User
from apps.audit.models import AuditLog
from apps.contributions.models import Contribution, ContributionStatus
from apps.notifications.models import ManualAction, ManualActionStatus
from apps.receipts.models import Receipt
from apps.requisitions.models import Requisition, RequisitionStatus

logger = logging.getLogger(__name__)


def health_check(request):
    """
    Readiness and liveness probe checking:
    1. Application process
    2. Database connectivity
    3. Cache/Redis connectivity
    """
    status = {"status": "healthy", "components": {}}
    http_status = 200

    # 1. Database check
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1;")
            row = cursor.fetchone()
            if row and row[0] == 1:
                status["components"]["database"] = "healthy"
            else:
                status["components"]["database"] = "unhealthy"
                http_status = 503
    except Exception as e:
        logger.error(f"Healthcheck database error: {e}")
        status["components"]["database"] = f"unhealthy: {str(e)}"
        http_status = 503

    # 2. Cache / Redis check (graceful)
    try:
        cache.set("healthcheck_test_key", "ok", 10)
        cached_val = cache.get("healthcheck_test_key")
        if cached_val == "ok":
            status["components"]["cache"] = "healthy"
        else:
            status["components"]["cache"] = "degraded"
    except Exception as e:
        status["components"]["cache"] = f"unhealthy: {str(e)}"

    if http_status != 200:
        status["status"] = "unhealthy"

    return JsonResponse(status, status=http_status)


def index_view(request):
    """Landing redirector: sends authenticated users to dashboard and guests to login."""
    if request.user.is_authenticated:
        return redirect("core:dashboard")
    return redirect("accounts:login")


def permission_denied_view(request, exception=None):
    """Friendly branded 403 page with a meaningful reason instead of raw error output."""
    message = str(exception).strip() if exception else ""
    # Hide internal/generic Python exception strings if empty or unhelpful
    if message in {"", "PermissionDenied"}:
        message = ""
    return render(
        request,
        "403.html",
        {"exception": message},
        status=403,
    )


def page_not_found_view(request, exception=None):
    """Friendly branded 404 page when a record or route cannot be found."""
    return render(
        request,
        "404.html",
        {},
        status=404,
    )


class DashboardView(View):
    """Primary operational dashboard overview matching TCI Design System (Section 15)."""

    def get(self, request):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")

        today_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
        is_admin = request.user.is_system_administrator
        can_view_contributions = is_admin or request.user.has_permission("contribution.view") or request.user.has_permission("report.view")
        can_view_receipts = is_admin or can_view_contributions or request.user.has_permission("receipt.view_own")
        can_view_requisitions = is_admin or request.user.has_permission("requisition.view")
        can_view_manual_actions = is_admin or request.user.has_permission("notification.view") or request.user.has_permission("contribution.view")
        can_view_audit = is_admin or request.user.has_permission("audit.view")

        # 1. Metric: Today's Contributions
        today_contrib_count = 0
        today_contrib_total = Decimal("0.00")
        if can_view_contributions:
            today_contributions = Contribution.objects.filter(
                created_at__gte=today_start,
                status=ContributionStatus.CONFIRMED,
            )
            today_contrib_count = today_contributions.count()
            today_contrib_total = today_contributions.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")

        # 2. Metric: Receipts Generated
        receipts_count = 0
        if can_view_receipts:
            if is_admin or can_view_contributions:
                receipts_count = Receipt.objects.count()
            else:
                receipts_count = Receipt.objects.filter(generated_by_user=request.user).count()

        # 3. Metric: Pending Requisitions
        pending_req_count = 0
        pending_requisitions = []
        manual_actions_count = 0
        if can_view_requisitions:
            pending_requisitions_qs = Requisition.objects.filter(
                status__in=[
                    RequisitionStatus.SUBMITTED,
                    RequisitionStatus.PENDING_REVIEW,
                    RequisitionStatus.UNDER_REVIEW,
                    RequisitionStatus.APPROVED,
                    RequisitionStatus.PENDING_DISBURSEMENT,
                ]
            )
            pending_req_count = pending_requisitions_qs.count()
            pending_requisitions = list(
                pending_requisitions_qs.prefetch_related("assignments__assigned_to")
                .order_by("-submitted_at", "-created_at")[:5]
            )
            for req in pending_requisitions:
                assignment = req.current_assignment
                if req.short_code and (not assignment or assignment.assigned_to_id == request.user.id):
                    req.share_url = request.build_absolute_uri(
                        reverse("requisition_short_link", args=[req.short_code])
                    )
                else:
                    req.share_url = ""
            # 4. Metric: Manual Actions / Attention items (evidence + open ManualAction queue)
            manual_actions_count = Requisition.objects.filter(
                status__in=[RequisitionStatus.EVIDENCE_SUBMITTED, RequisitionStatus.UNDER_VERIFICATION]
            ).count()
        if can_view_manual_actions:
            manual_actions_count += ManualAction.objects.filter(
                status__in=[ManualActionStatus.OPEN, ManualActionStatus.IN_PROGRESS]
            ).count()

        # 5. Recent Activity Feed (Audit Log)
        recent_activities = AuditLog.objects.select_related("user").all()[:8] if can_view_audit else []

        # Greeting logic
        current_hour = timezone.now().hour
        if current_hour < 12:
            greeting = "Good morning"
        elif current_hour < 17:
            greeting = "Good afternoon"
        else:
            greeting = "Good evening"

        return render(request, "dashboard/index.html", {
            "greeting": greeting,
            "today_contrib_count": today_contrib_count,
            "today_contrib_total": today_contrib_total,
            "receipts_count": receipts_count,
            "pending_req_count": pending_req_count,
            "manual_actions_count": manual_actions_count,
            "recent_activities": recent_activities,
            "pending_requisitions": pending_requisitions,
            "can_view_contributions": can_view_contributions,
            "can_view_receipts": can_view_receipts,
            "can_view_requisitions": can_view_requisitions,
            "can_view_manual_actions": can_view_manual_actions,
            "can_view_audit": can_view_audit,
        })
