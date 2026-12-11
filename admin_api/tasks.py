from celery import shared_task
import logging

logger = logging.getLogger(__name__)


@shared_task(name="accounts.lift_expired_suspensions")
def lift_expired_suspensions_task():
    """
    Periodic task to auto-lift temporary suspensions whose expires_at has elapsed,
    bump penalty epochs, and notify users.
    """
    from accounts.services.penalties import lift_expired_suspensions

    lifted = lift_expired_suspensions()
    if lifted:
        logger.info("Auto-lifted %d expired suspension(s).", lifted)
    return lifted
