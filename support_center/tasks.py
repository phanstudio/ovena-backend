import logging

from celery import shared_task
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Q

from admin_api.models import AppAdmin
from notifications.models import Notification
from notifications.services import notify_user
from support_center.models import SupportTicket
from support_center.services import (
    Role,
    SenderRole,
    create_system_support_ticket,
    notify_ticket_assigned,
)

User = get_user_model()
logger = logging.getLogger(__name__)


@shared_task
def auto_assign_ticket(ticket_id: str):
    with transaction.atomic():
        ticket = (
            SupportTicket.objects.select_for_update()
            .filter(id=ticket_id)
            .first()
        )
        if not ticket:
            return None
        return assign(ticket)


def assign(ticket: SupportTicket):
    """Assign an unassigned open ticket to the least-loaded active support agent."""
    if ticket.assigned_to_id is not None:
        return None
    if ticket.status in (SupportTicket.STATUS_CLOSED, SupportTicket.STATUS_RESOLVED):
        return None

    agent = (
        User.objects.filter(
            is_active=True,
            app_admin__role=AppAdmin.Role.SUPPORT,
        )
        .annotate(
            active_ticket_count=Count(
                "assigned_support_tickets_central",
                filter=Q(
                    assigned_support_tickets_central__status__in=[
                        SupportTicket.STATUS_OPEN,
                        SupportTicket.STATUS_IN_PROGRESS,
                    ]
                ),
            )
        )
        .order_by("active_ticket_count", "id")
        .first()
    )

    if not agent:
        return None

    ticket.assigned_to = agent
    ticket.status = SupportTicket.STATUS_IN_PROGRESS
    ticket.save(update_fields=["assigned_to", "status", "updated_at"])

    transaction.on_commit(lambda t=ticket: notify_ticket_assigned(t))
    return agent


@shared_task
def create_system_ticket(
    user_id: int,
    role: str,
    *,
    subject: str,
    message: str,
    description: str = "",
    category: str = "system",
    is_blocking: bool = False,
    priority: str = SupportTicket.PRIORITY_HIGH,
):
    user = User.objects.filter(pk=user_id).first()
    if not user:
        logger.warning("create_system_ticket skipped: user_id=%s not found", user_id)
        return None

    resolved_role = Role(role)

    with transaction.atomic():
        ticket = create_system_support_ticket(
            owner=user,
            role=resolved_role,
            created_by_type=SenderRole.SENDER_SYSTEM,
            created_by=None,
            subject=subject,
            message=message,
            category=category,
            priority=priority,
            is_blocking=is_blocking,
            description=description or message,
        )

        assign(ticket)

        transaction.on_commit(
            lambda: _notify_system_ticket_created(user, ticket, subject, message)
        )

    return str(ticket.id)


def _notify_system_ticket_created(user, ticket: SupportTicket, subject: str, message: str) -> None:
    try:
        notify_user(
            user=user,
            title=f"{subject} (support ticket)",
            body=message[:200],
            notification_type=Notification.TYPE_SYSTEM,
            payload={
                "ticket_id": str(ticket.id),
                "message": "Support ticket created.",
                "is_blocking": ticket.is_blocking,
            },
        )
    except Exception as exc:
        logger.warning("Failed to notify user=%s for system ticket=%s: %s", user.id, ticket.id, exc)
