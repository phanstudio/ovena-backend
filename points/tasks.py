"""
points/tasks.py

Celery tasks for awarding points and finalizing monthly leaderboards.

Monthly finalization is scheduled via CELERY_BEAT_SCHEDULE in core/settings.py
(1st of each month at 00:05 UTC), or can be triggered manually via:

    python manage.py finalize_leaderboard [--period YYYY-MM]
"""

from datetime import date
import logging
import random

from celery import shared_task
from django.contrib.auth import get_user_model
from django.db import transaction

from points import leaderboard_service, service

logger = logging.getLogger(__name__)
User = get_user_model()

# Shared retry policy for the award tasks. acks_late means the broker only
# marks a task done once it actually finishes -- if a worker dies mid-task,
# the message is redelivered. That makes "at least once" delivery the norm,
# which is exactly why every award_* call requires an idempotency_key: a
# redelivered/retried task must be safe to run twice.
_AWARD_TASK_KWARGS = dict(
    bind=True,
    max_retries=5,
    retry_backoff=True,      # exponential backoff between retries
    retry_backoff_max=600,   # cap backoff at 10 minutes
    retry_jitter=True,
    acks_late=True,
)


@shared_task(**_AWARD_TASK_KWARGS)
def award_referral_success_task(self, referrer_id: str, referred_user_id: str, idempotency_key: str):
    try:
        referrer = User.objects.get(id=referrer_id)
        referred_user = User.objects.get(id=referred_user_id)
    except User.DoesNotExist:
        # The referenced row is gone -- retrying won't fix that, so don't loop.
        return
    try:
        service.award_referral_success(
            referrer=referrer, referred_user=referred_user, idempotency_key=idempotency_key
        )
    except Exception as exc:
        raise self.retry(exc=exc)


@shared_task(**_AWARD_TASK_KWARGS)
def award_referred_first_order_task(self, referred_id: str, sale_id: str, idempotency_key: str):
    from payments.models import Sale  # local import avoids a hard app-loading-order dependency
    from referrals.models import ProfileReferral

    try:
        referral = (
            ProfileReferral.objects.select_related("referrer_user")
            .filter(referee_user_id=referred_id)
            .first()
        )
        if not referral:
            return
        referrer = referral.referrer_user
        sale = Sale.objects.get(id=sale_id)
    except (User.DoesNotExist, Sale.DoesNotExist) as exc:
        logger.warning(
            "award_referred_first_order_task: missing record (referred_id=%s, sale_id=%s): %s",
            referred_id,
            sale_id,
            exc,
        )
        return
    try:
        service.award_referred_first_order(referrer=referrer, sale=sale, idempotency_key=idempotency_key)
    except Exception as exc:
        logger.exception("award_referred_first_order_task failed for sale_id=%s", sale_id)
        raise self.retry(exc=exc)


@shared_task(**_AWARD_TASK_KWARGS)
def award_order_streak_task(self, user_id: str, sale_id: str, streak_count: int, idempotency_key: str):
    from payments.models import Sale

    try:
        user = User.objects.get(id=user_id)
        sale = Sale.objects.get(id=sale_id)
    except (User.DoesNotExist, Sale.DoesNotExist):
        return
    try:
        service.award_order_streak(
            user=user, sale=sale, streak_count=streak_count, idempotency_key=idempotency_key
        )
    except Exception as exc:
        raise self.retry(exc=exc)


@shared_task(**_AWARD_TASK_KWARGS)
def award_order_milestone_scratch_card_task(
    self, user_id: str, sale_id: str, order_number: int, scratched_points: int, idempotency_key: str
):
    from payments.models import Sale

    try:
        user = User.objects.get(id=user_id)
        sale = Sale.objects.get(id=sale_id)
    except (User.DoesNotExist, Sale.DoesNotExist):
        return
    try:
        service.award_order_milestone_scratch_card(
            user=user,
            sale=sale,
            order_number=order_number,
            scratched_points=scratched_points,
            idempotency_key=idempotency_key,
        )
    except ValueError:
        # Bad input (out-of-range points, wrong order_number) -- retrying
        # with the same bad args will never succeed, so don't retry.
        raise
    except Exception as exc:
        raise self.retry(exc=exc)


def _fetch_branch_rating(user_id: str, rating_id: str):
    from ratings.models import BranchRating

    try:
        user = User.objects.get(id=user_id)
        rating = BranchRating.objects.get(id=rating_id)
        return (user, rating)
    except (User.DoesNotExist, BranchRating.DoesNotExist):
        return None


def _fetch_driver_rating(user_id: str, rating_id: str):
    from ratings.models import DriverRating

    try:
        user = User.objects.get(id=user_id)
        rating = DriverRating.objects.get(id=rating_id)
        return (user, rating)
    except (User.DoesNotExist, DriverRating.DoesNotExist):
        return None


@shared_task(**_AWARD_TASK_KWARGS)
def award_order_rated_task(self, user_id: str, rating_id: str, idempotency_key: str, rating_type: str):
    if rating_type == "branch":
        result = _fetch_branch_rating(user_id, rating_id)
    elif rating_type == "driver":
        result = _fetch_driver_rating(user_id, rating_id)
    else:
        logger.warning("award_order_rated_task: invalid rating_type=%r", rating_type)
        return

    if not result:
        return
    user, rating = result
    try:
        service.award_order_rated(user=user, rating=rating, idempotency_key=idempotency_key)
    except Exception as exc:
        raise self.retry(exc=exc)


@shared_task(bind=True, max_retries=3, default_retry_delay=300)
def finalize_leaderboard_task(self, period_str: str | None = None):
    period = None
    if period_str:
        year, month = (int(p) for p in period_str.split("-"))
        period = date(year, month, 1)

    try:
        snapshot = leaderboard_service.finalize_leaderboard_for_period(period)
    except ValueError:
        # Do not retry invalid/unfinished period requests.
        raise
    except Exception as exc:  # transient DB issues etc.
        raise self.retry(exc=exc)

    return {"period": str(snapshot.period_start), "entry_count": snapshot.entries.count()}


def schedule_referral_success_points(referral) -> None:
    """
    Schedule referral_success points for a clean referral via transaction.on_commit().
    Called on customer referral application and on driver first completed delivery.
    """
    from referrals.constants import FRAUD_STATUS_CLEAN

    if not referral or referral.fraud_status != FRAUD_STATUS_CLEAN:
        return

    idempotency_key = f"referral-success:{referral.id}:{referral.referee_user_id}"
    referrer_id = str(referral.referrer_user_id)
    referee_id = str(referral.referee_user_id)
    transaction.on_commit(
        lambda: award_referral_success_task.delay(
            referrer_id=referrer_id,
            referred_user_id=referee_id,
            idempotency_key=idempotency_key,
        )
    )


def trigger_order_completion_points(order) -> None:
    """
    Evaluate and schedule streak (5 consecutive delivered orders without a
    cancellation) and 5th-order milestone scratch-card rewards upon order
    completion. Enqueues via transaction.on_commit().
    """
    from menu.models import Order, OrderStatus

    if not order or not getattr(order, "orderer", None) or not getattr(order, "sale_id", None):
        return
    user_id = getattr(order.orderer, "user_id", None)
    if not user_id:
        return

    # 1. Consecutive delivered-order streak (stops at the latest cancelled order)
    recent_statuses = (
        Order.objects.filter(
            orderer=order.orderer,
            status__in=(OrderStatus.DELIVERED, OrderStatus.CANCELLED),
        )
        .order_by("-created_at")
        .values_list("status", flat=True)
    )
    streak_count = 0
    for st in recent_statuses:
        if st == OrderStatus.DELIVERED:
            streak_count += 1
        else:
            break

    sale_id_str = str(order.sale_id)
    user_id_str = str(user_id)

    if streak_count > 0 and streak_count % 5 == 0:
        streak_key = f"order-streak:{order.id}:{user_id_str}"
        transaction.on_commit(
            lambda: award_order_streak_task.delay(
                user_id=user_id_str,
                sale_id=sale_id_str,
                streak_count=streak_count,
                idempotency_key=streak_key,
            )
        )

    # 2. Every 5th total delivered order milestone (scratch card)
    delivered_count = Order.objects.filter(
        orderer=order.orderer,
        status=OrderStatus.DELIVERED,
    ).count()
    if delivered_count > 0 and delivered_count % 5 == 0:
        bounds = service.get_milestone_scratch_card_range()
        if bounds is not None:
            lo, hi = bounds
            scratched_points = random.randint(lo, hi)
            milestone_key = f"order-milestone:{order.id}:{user_id_str}"
            transaction.on_commit(
                lambda: award_order_milestone_scratch_card_task.delay(
                    user_id=user_id_str,
                    sale_id=sale_id_str,
                    order_number=delivered_count,
                    scratched_points=scratched_points,
                    idempotency_key=milestone_key,
                )
            )
