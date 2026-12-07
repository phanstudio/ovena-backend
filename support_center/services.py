from enum import Enum
import logging

from django.db import transaction

from accounts.models import User
from driver_api.models import SupportFAQItem
from image.models import ImageAsset
from image.sync import register_asset_for_field
from notifications.models import Notification
from notifications.services import notify_user
from support_center.models import (
    SupportTicket,
    SupportTicketAttachment,
    SupportTicketMessage,
)

logger = logging.getLogger(__name__)


class RoleError(ValueError):
    """Role error"""


class Role(Enum):
    OWNER_DRIVER = "driver"
    OWNER_BUSINESS_STAFF = "business_staff"
    OWNER_CUSTOMER = "customer"
    OWNER_BUSINESS_ADMIN = "business_admin"
    UNKNOWN = "UNKNOWN"


class SenderRole(Enum):
    SENDER_SUPPORT = "support"
    SENDER_SYSTEM = "system"


def resolve_user_support_role(user: User, *, default: Role | None = None) -> Role:
    """Resolve the best matching support owner Role for a User."""
    if getattr(user, "driver_profile", None):
        return Role.OWNER_DRIVER
    if getattr(user, "business_admin", None):
        return Role.OWNER_BUSINESS_ADMIN
    if getattr(user, "primary_agent", None):
        return Role.OWNER_BUSINESS_STAFF
    if getattr(user, "customer_profile", None):
        return Role.OWNER_CUSTOMER
    if default is not None:
        return default
    raise RoleError(f"User {user.id} has no supported profile role")


def _safe_notify(
    *,
    user: User | None,
    title: str,
    body: str,
    notification_type: str = Notification.TYPE_SYSTEM,
    payload: dict | None = None,
) -> None:
    if not user:
        return
    try:
        notify_user(
            user=user,
            title=title,
            body=body,
            notification_type=notification_type,
            payload=payload or {},
        )
    except Exception as exc:
        logger.warning("Support notification dispatch failed for user=%s: %s", getattr(user, "id", None), exc)


def get_active_faq_queryset():
    return SupportFAQItem.objects.filter(
        is_active=True, category__is_active=True
    ).select_related("category")


def get_driver_open_ticket_count(driver) -> int:
    """Return open/in-progress ticket count for a DriverProfile or User."""
    owner_id = getattr(driver, "user_id", None) or driver.id
    return SupportTicket.objects.filter(
        owner_id=owner_id,
        owner_role=SupportTicket.OWNER_DRIVER,
        status__in=[SupportTicket.STATUS_OPEN, SupportTicket.STATUS_IN_PROGRESS],
    ).count()


def create_ticket_attachments(
    message: SupportTicketMessage,
    files: list,
    *,
    uploaded_by: User | None = None,
):
    # Saved individually (not bulk_create) so each FileField actually gets
    # written to storage via the normal save-time pre_save hook.
    attachments = []
    for f in files:
        attachment = SupportTicketAttachment(
            message=message,
            file=f,
            original_filename=getattr(f, "name", ""),
            content_type=getattr(f, "content_type", ""),
            file_size=getattr(f, "size", 0),
            uploaded_by=uploaded_by,
        )
        attachment.save()
        register_asset_for_field(
            attachment,
            "file",
            purpose=ImageAsset.PURPOSE_SUPPORT_ATTACHMENT,
            storage_alias=ImageAsset.STORAGE_PRIVATE,
            uploaded_by=uploaded_by,
            content_type=getattr(f, "content_type", "") or "",
            file_size=getattr(f, "size", 0) or 0,
            original_filename=getattr(f, "name", "") or "",
        )
        attachments.append(attachment)
    return attachments


@transaction.atomic
def create_support_ticket_message(
    role: SenderRole | Role,
    ticket: SupportTicket,
    *,
    message: str,
    user: User | None = None,
    attachment_files: list | None = None,
    notify: bool = False,
):
    if not isinstance(role, (Role, SenderRole)):
        raise RoleError(f"role must be a Role or SenderRole enum, got {type(role).__name__}")

    ticket_message = SupportTicketMessage.objects.create(
        ticket=ticket,
        sender=user,
        sender_type=role.value,
        message=message,
    )

    if attachment_files:
        create_ticket_attachments(ticket_message, attachment_files, uploaded_by=user)

    if notify:
        if role == SenderRole.SENDER_SUPPORT:
            recipient = ticket.owner
            title = f"New reply on ticket: {ticket.subject}"
        elif role != SenderRole.SENDER_SYSTEM:
            recipient = ticket.assigned_to
            title = f"Customer replied on ticket: {ticket.subject}"
        else:
            recipient = None
            title = ""

        if recipient and (user is None or recipient.id != user.id):
            transaction.on_commit(
                lambda r=recipient, t=title, m=message, tid=str(ticket.id), mid=str(ticket_message.id): _safe_notify(
                    user=r,
                    title=t,
                    body=m[:200],
                    notification_type=Notification.TYPE_SYSTEM,
                    payload={"ticket_id": tid, "message_id": mid, "event": "support_reply"},
                )
            )

    return ticket_message


@transaction.atomic
def create_support_ticket_obj(
    *,
    owner: User,
    role: Role,
    subject: str,
    message: str,
    description: str = "",
    category: str = "general",
    status: str = SupportTicket.STATUS_OPEN,
    priority: str | None = SupportTicket.PRIORITY_MEDIUM,
    is_blocking: bool = False,
    created_by: User | None = None,
    created_by_type: str = SupportTicket.CREATED_BY_USER,
    assigned_to: User | None = None,
    attachment_files: list | None = None,
):
    if not isinstance(role, Role) or role == Role.UNKNOWN:
        raise RoleError(f"role must be a valid Role enum, got {role!r}")

    check_user_role(owner, role)

    effective_priority = priority or SupportTicket.PRIORITY_MEDIUM
    effective_category = category or "general"

    ticket = SupportTicket.objects.create(
        owner=owner,
        owner_role=role.value,
        subject=subject,
        description=description,
        category=effective_category,
        status=status,
        priority=effective_priority,
        is_blocking=is_blocking,
        created_by=created_by,
        created_by_type=created_by_type,
        assigned_to=assigned_to,
    )

    if created_by_type == SupportTicket.CREATED_BY_SUPPORT:
        msg_role: Role | SenderRole = SenderRole.SENDER_SUPPORT
        msg_sender = created_by
    elif created_by_type == SupportTicket.CREATED_BY_SYSTEM:
        msg_role = SenderRole.SENDER_SYSTEM
        msg_sender = None
    else:
        msg_role = role
        msg_sender = owner

    create_support_ticket_message(
        msg_role,
        ticket,
        message=message,
        user=msg_sender,
        attachment_files=attachment_files,
        notify=False,
    )
    return ticket


def create_support_ticket(
    user: User,
    role: Role,
    *,
    subject: str,
    message: str,
    description: str = "",
    category: str = "general",
    priority: str | None = SupportTicket.PRIORITY_MEDIUM,
    attachment_files: list | None = None,
):
    return create_support_ticket_obj(
        owner=user,
        role=role,
        subject=subject,
        message=message,
        description=description,
        category=category,
        priority=priority,
        created_by=user,
        created_by_type=SupportTicket.CREATED_BY_USER,
        attachment_files=attachment_files,
    )


def create_system_support_ticket(
    owner: User,
    role: Role,
    created_by_type: SenderRole,
    *,
    subject: str,
    message: str,
    created_by: User | None = None,
    description: str = "",
    category: str = "general",
    priority: str | None = SupportTicket.PRIORITY_MEDIUM,
    is_blocking: bool = False,
    attachment_files: list | None = None,
):
    if not isinstance(created_by_type, SenderRole):
        raise RoleError(f"created_by_type must be a SenderRole enum, got {type(created_by_type).__name__}")
    if created_by_type == SenderRole.SENDER_SUPPORT and created_by is None:
        raise ValueError("created_by should only be None for system created tickets.")

    return create_support_ticket_obj(
        owner=owner,
        role=role,
        subject=subject,
        message=message,
        description=description,
        category=category,
        priority=priority,
        is_blocking=is_blocking,
        created_by=created_by,
        created_by_type=created_by_type.value,
        assigned_to=created_by,
        attachment_files=attachment_files,
    )


def check_user_role(user: User, role: Role | SenderRole):
    if not isinstance(role, (Role, SenderRole)):
        raise RoleError(f"role must be a Role or SenderRole enum, got {type(role).__name__}")

    if role == Role.OWNER_CUSTOMER and not getattr(
        user, "customer_profile", None
    ):
        raise RoleError("User is not a customer")

    if role == Role.OWNER_DRIVER and not getattr(
        user, "driver_profile", None
    ):
        raise RoleError("User is not a driver")

    if role == Role.OWNER_BUSINESS_ADMIN and not getattr(
        user, "business_admin", None
    ):
        raise RoleError("User is not a business admin")

    if role == Role.OWNER_BUSINESS_STAFF and not getattr(
        user, "primary_agent", None
    ):
        raise RoleError("User is not business staff")

    if isinstance(role, SenderRole):
        return


def create_user_reply(
    user: User, role: Role | SenderRole, ticket: SupportTicket, **kwargs
):
    check_user_role(user, role)
    return create_support_ticket_message(role, ticket, user=user, **kwargs)


def create_system_reply(ticket: SupportTicket, message: str):
    return create_support_ticket_message(
        SenderRole.SENDER_SYSTEM, ticket, message=message
    )


def notify_ticket_status_change(ticket: SupportTicket, *, status_label: str, actor: User | None = None) -> None:
    if actor is None or ticket.owner_id != actor.id:
        _safe_notify(
            user=ticket.owner,
            title=f"Ticket {status_label}: {ticket.subject}",
            body=f"Your support ticket '{ticket.subject}' has been marked as {status_label}.",
            notification_type=Notification.TYPE_SYSTEM,
            payload={"ticket_id": str(ticket.id), "status": ticket.status, "event": "support_status_changed"},
        )
    if ticket.assigned_to and (actor is None or ticket.assigned_to_id != actor.id):
        _safe_notify(
            user=ticket.assigned_to,
            title=f"Ticket {status_label}: {ticket.subject}",
            body=f"Support ticket '{ticket.subject}' is now {status_label}.",
            notification_type=Notification.TYPE_SYSTEM,
            payload={"ticket_id": str(ticket.id), "status": ticket.status, "event": "support_status_changed"},
        )


def notify_ticket_assigned(ticket: SupportTicket, *, actor: User | None = None) -> None:
    if ticket.assigned_to and (actor is None or ticket.assigned_to_id != actor.id):
        _safe_notify(
            user=ticket.assigned_to,
            title=f"Ticket assigned: {ticket.subject}",
            body=f"You have been assigned to support ticket '{ticket.subject}'.",
            notification_type=Notification.TYPE_SYSTEM,
            payload={"ticket_id": str(ticket.id), "event": "support_assigned"},
        )
