import io
from unittest.mock import patch

import pytest
from PIL import Image
from django.core.files.storage import storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import CustomerProfile, DriverProfile, User
from admin_api.models import AppAdmin
from image.models import ImageAsset
from notifications.models import Notification
from payments.eligibility.base import DriverWithdrawalEligibility
from support_center.models import (
    SupportTicket,
    SupportTicketAttachment,
    SupportTicketMessage,
)
from support_center.permissions import IsSupportAppAdmin
from support_center.services import (
    Role,
    SenderRole,
    create_support_ticket,
    create_system_support_ticket,
    get_driver_open_ticket_count,
    resolve_user_support_role,
)
from support_center.tasks import assign, auto_assign_ticket, create_system_ticket


def _make_image(name="proof.png", fmt="PNG", content_type="image/png"):
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (10, 20, 30)).save(buf, format=fmt)
    return SimpleUploadedFile(name, buf.getvalue(), content_type=content_type)


@pytest.fixture(autouse=True)
def _in_memory_private_storage(settings):
    settings.STORAGES = {
        "default": {
            "BACKEND": "django.core.files.storage.InMemoryStorage",
            "OPTIONS": {"base_url": "/media/"},
        },
        "private": {
            "BACKEND": "django.core.files.storage.InMemoryStorage",
            "OPTIONS": {"base_url": "/private/"},
        },
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
    field = SupportTicketAttachment._meta.get_field("file")
    orig = field.storage
    field.storage = storages["private"]
    yield storages["private"]
    field.storage = orig


@pytest.fixture
def customer_user(db):
    user = User.objects.create_user(
        email="cust_support@test.com",
        phone_number="+2348011111111",
        password="Password123!",
    )
    CustomerProfile.objects.create(user=user, first_name="Jane", last_name="Doe")
    return user


@pytest.fixture
def driver_user(db):
    user = User.objects.create_user(
        email="driver_support@test.com",
        phone_number="+2348022222222",
        password="Password123!",
    )
    DriverProfile.objects.create(user=user, first_name="John", last_name="Rider")
    return user


@pytest.fixture
def support_admin(db):
    user = User.objects.create_user(
        email="support_agent@test.com",
        phone_number="+2348033333333",
        password="Password123!",
    )
    AppAdmin.objects.create(user=user, name="Support Agent", role=AppAdmin.Role.SUPPORT)
    return user


@pytest.fixture
def marketing_admin(db):
    user = User.objects.create_user(
        email="marketing_admin@test.com",
        phone_number="+2348044444444",
        password="Password123!",
    )
    AppAdmin.objects.create(user=user, name="Marketing", role=AppAdmin.Role.MARKETING)
    return user


@pytest.mark.django_db
def test_create_support_ticket_default_priority_and_sender(customer_user):
    ticket = create_support_ticket(
        user=customer_user,
        role=Role.OWNER_CUSTOMER,
        subject="Missing item",
        message="Fries were missing",
        description="Fries were missing",
        priority=None,
    )
    assert ticket.priority == SupportTicket.PRIORITY_MEDIUM
    assert ticket.created_by_type == SupportTicket.CREATED_BY_USER
    msg = ticket.messages.first()
    assert msg is not None
    assert msg.sender_id == customer_user.id
    assert msg.sender_type == SupportTicketMessage.SENDER_CUSTOMER


@pytest.mark.django_db
def test_create_system_support_ticket_initial_message_attribution(customer_user, support_admin):
    ticket = create_system_support_ticket(
        owner=customer_user,
        role=Role.OWNER_CUSTOMER,
        created_by_type=SenderRole.SENDER_SUPPORT,
        created_by=support_admin,
        subject="Proactive outreach",
        message="We noticed an issue with your order",
        description="We noticed an issue with your order",
        is_blocking=True,
    )
    assert ticket.is_blocking is True
    assert ticket.assigned_to_id == support_admin.id
    msg = ticket.messages.first()
    assert msg.sender_id == support_admin.id
    assert msg.sender_type == SupportTicketMessage.SENDER_SUPPORT


@pytest.mark.django_db
def test_create_system_ticket_task_serializable_and_assigns(driver_user, support_admin):
    with patch("notifications.services.send_push_to_user"):
        ticket_id = create_system_ticket(
            user_id=driver_user.id,
            role=Role.OWNER_DRIVER.value,
            subject="Failed Order",
            message="You failed to deliver on time",
            category="order",
            is_blocking=True,
        )

    ticket = SupportTicket.objects.get(id=ticket_id)
    assert ticket.owner_id == driver_user.id
    assert ticket.owner_role == SupportTicket.OWNER_DRIVER
    assert ticket.created_by_type == SupportTicket.CREATED_BY_SYSTEM
    assert ticket.is_blocking is True
    assert ticket.assigned_to_id == support_admin.id
    assert ticket.status == SupportTicket.STATUS_IN_PROGRESS
    assert ticket.messages.first().sender_type == SupportTicketMessage.SENDER_SYSTEM
    assert Notification.objects.filter(user=driver_user).exists()


@pytest.mark.django_db
def test_auto_assign_picks_least_loaded_support_agent(customer_user, support_admin):
    second_agent = User.objects.create_user(
        email="support_agent2@test.com",
        phone_number="+2348055555555",
        password="Password123!",
    )
    AppAdmin.objects.create(user=second_agent, name="Agent 2", role=AppAdmin.Role.SUPPORT)

    # Give support_admin 1 active ticket
    SupportTicket.objects.create(
        owner=customer_user,
        owner_role=SupportTicket.OWNER_CUSTOMER,
        subject="Existing",
        description="Existing",
        status=SupportTicket.STATUS_IN_PROGRESS,
        assigned_to=support_admin,
    )

    new_ticket = SupportTicket.objects.create(
        owner=customer_user,
        owner_role=SupportTicket.OWNER_CUSTOMER,
        subject="New ticket",
        description="Needs agent",
        status=SupportTicket.STATUS_OPEN,
    )

    with patch("notifications.services.send_push_to_user"):
        assigned = auto_assign_ticket(str(new_ticket.id))

    new_ticket.refresh_from_db()
    assert assigned.id == second_agent.id
    assert new_ticket.assigned_to_id == second_agent.id

    # Re-running assign should not overwrite an already assigned ticket
    assert assign(new_ticket) is None


@pytest.mark.django_db
def test_get_driver_open_ticket_count_accepts_user_and_profile(driver_user):
    SupportTicket.objects.create(
        owner=driver_user,
        owner_role=SupportTicket.OWNER_DRIVER,
        subject="Open",
        description="Open",
        status=SupportTicket.STATUS_OPEN,
    )
    assert get_driver_open_ticket_count(driver_user) == 1
    assert get_driver_open_ticket_count(driver_user.driver_profile) == 1


@pytest.mark.django_db
def test_resolve_user_support_role(customer_user, driver_user):
    assert resolve_user_support_role(customer_user) == Role.OWNER_CUSTOMER
    assert resolve_user_support_role(driver_user) == Role.OWNER_DRIVER
    bare = User.objects.create_user(email="bare@test.com", password="x")
    assert resolve_user_support_role(bare, default=Role.OWNER_CUSTOMER) == Role.OWNER_CUSTOMER


@pytest.mark.django_db
def test_blocking_ticket_blocks_driver_withdrawal_and_fails_closed(driver_user):
    checker = DriverWithdrawalEligibility(driver_user)
    assert checker._check_no_blocking_ticket() is True

    SupportTicket.objects.create(
        owner=driver_user,
        owner_role=SupportTicket.OWNER_DRIVER,
        subject="Blocking",
        description="Blocked",
        status=SupportTicket.STATUS_OPEN,
        is_blocking=True,
    )
    assert checker._check_no_blocking_ticket() is False

    with patch("support_center.models.SupportTicket.objects.filter", side_effect=RuntimeError("DB down")):
        assert checker._check_no_blocking_ticket() is False


@pytest.mark.django_db
def test_customer_ticket_lifecycle_and_system_close_protection(customer_user):
    client = APIClient()
    client.force_authenticate(user=customer_user, token={"active_profile": "customer"})

    with patch("support_center.views.auto_assign_ticket.delay"):
        resp = client.post(
            "/api/customer/support/tickets/",
            {
                "subject": "Order delayed",
                "description": "Waiting 1 hour",
                "attachments": [_make_image()],
            },
            format="multipart",
        )
    assert resp.status_code == 201
    ticket_id = resp.data["data"]["id"]
    assert resp.data["data"]["priority"] == SupportTicket.PRIORITY_MEDIUM
    assert ImageAsset.objects.filter(
        purpose=ImageAsset.PURPOSE_SUPPORT_ATTACHMENT,
        storage_alias=ImageAsset.STORAGE_PRIVATE,
    ).exists()

    # Reject HEIC upload
    heic = SimpleUploadedFile("photo.heic", b"fake-heic", content_type="image/heic")
    resp_heic = client.post(
        f"/api/customer/support/tickets/{ticket_id}/messages/",
        {"message": "HEIC file", "attachments": [heic]},
        format="multipart",
    )
    assert resp_heic.status_code == 400

    # Close ticket
    resp_close = client.post(f"/api/customer/support/tickets/{ticket_id}/close/")
    assert resp_close.status_code == 200
    assert resp_close.data["data"]["status"] == SupportTicket.STATUS_CLOSED

    # Cannot post message to closed ticket
    resp_msg = client.post(
        f"/api/customer/support/tickets/{ticket_id}/messages/",
        {"message": "Still closed"},
        format="json",
    )
    assert resp_msg.status_code == 400

    # Reopen closed ticket -> STATUS_OPEN since unassigned
    resp_reopen = client.post(f"/api/customer/support/tickets/{ticket_id}/reopen/")
    assert resp_reopen.status_code == 200
    assert resp_reopen.data["data"]["status"] == SupportTicket.STATUS_OPEN

    # System-created ticket cannot be closed by user
    sys_ticket = SupportTicket.objects.create(
        owner=customer_user,
        owner_role=SupportTicket.OWNER_CUSTOMER,
        subject="System block",
        description="System",
        created_by_type=SupportTicket.CREATED_BY_SYSTEM,
        is_blocking=True,
    )
    resp_sys_close = client.post(f"/api/customer/support/tickets/{sys_ticket.id}/close/")
    assert resp_sys_close.status_code == 403


@pytest.mark.django_db
def test_admin_create_assign_resolve_and_extensible_rbac(
    customer_user, support_admin, marketing_admin
):
    # All admins have access by default (including marketing_admin)
    client = APIClient()
    client.force_authenticate(user=marketing_admin, token={"active_profile": "app_admin"})

    resp = client.post(
        "/api/admin/support/tickets/",
        {
            "user_id": customer_user.id,
            "role": "customer",
            "subject": "Admin created",
            "description": "Checking in",
        },
        format="json",
    )
    assert resp.status_code == 201
    ticket_id = resp.data["data"]["id"]
    assert resp.data["data"]["created_by_type"] == SupportTicket.CREATED_BY_SUPPORT

    # Assign via ULID route to another admin
    assign_url = reverse("app-admin-ticket-assign", kwargs={"pk": ticket_id})
    with patch("notifications.services.send_push_to_user"):
        resp_assign = client.post(assign_url, {"user_id": support_admin.id}, format="json")
    assert resp_assign.status_code == 200
    assert resp_assign.data["data"]["assigned_to"] == support_admin.id

    # Self-assign with empty body
    with patch("notifications.services.send_push_to_user"):
        resp_self = client.post(assign_url, {}, format="json")
    assert resp_self.status_code == 200
    assert resp_self.data["data"]["assigned_to"] == marketing_admin.id

    # Resolve ticket
    with patch("notifications.services.send_push_to_user"):
        resp_resolve = client.post(f"/api/admin/support/tickets/{ticket_id}/resolve/")
    assert resp_resolve.status_code == 200
    assert resp_resolve.data["data"]["status"] == SupportTicket.STATUS_RESOLVED

    # Extensible RBAC hook: restricting allowed_roles blocks marketing_admin
    perm = IsSupportAppAdmin()
    perm.allowed_roles = (AppAdmin.Role.SUPPORT,)
    req = type("Req", (), {"user": marketing_admin, "auth": {"active_profile": "app_admin"}})()
    view = type("View", (), {})()
    assert perm.has_permission(req, view) is False
