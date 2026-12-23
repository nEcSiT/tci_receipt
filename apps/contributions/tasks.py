import logging
from celery import shared_task

from apps.accounts.models import User

logger = logging.getLogger(__name__)


@shared_task(bind=True, max_retries=1, default_retry_delay=10)
def execute_bulk_contribution_batch_task(self, submission_token: str, actor_id: str) -> dict:
    """
    Executes a validated ContributionBatch asynchronously on the Celery worker.
    Idempotent via ContributionBatch.submission_token row locking and status replay.
    """
    from apps.contributions.services import BulkContributionService

    actor = User.objects.filter(id=actor_id, is_active=True).first()
    if not actor:
        logger.error("Cannot execute bulk batch %s: actor %s not found or inactive.", submission_token, actor_id)
        return {"status": "ACTOR_MISSING", "submission_token": submission_token}

    result = BulkContributionService.execute_batch(
        actor=actor,
        submission_token=submission_token,
    )
    return {
        "status": "REPLAY" if result.get("is_replay") else "COMPLETED",
        "submission_token": submission_token,
        "count": result.get("count", 0),
        "total_amount": str(result.get("total_amount", "0.00")),
    }
