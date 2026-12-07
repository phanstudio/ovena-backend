# Support Center App

Centralized support ticket, attachment, and FAQ system for Drivers, Customers, Business Admins, Business Staff, and App Admins.

## Features

- **Multi-role Support Tickets**: Role-scoped workflows for Drivers, Customers, Business Admins, Business Staff, and App Admins.
- **Threaded Messages & Private Attachments**: Image attachments (`jpg`, `jpeg`, `png`, `webp`, max 5MB, up to 5 per message) stored in private R2/S3 storage and tracked via `image.ImageAsset` with 180-day automated retention cleanup.
- **Lifecycle Actions**: Create, list (with filters), retrieve, message, assign (self or to another admin), resolve, close, and reopen, with state guards preventing replies to closed/resolved tickets or user-closure of system/blocking tickets.
- **Blocking Tickets**: System or admin tickets can set `is_blocking=True` (enforced by driver payout eligibility).
- **Load-Balanced Auto-Assignment**: `support_center.tasks.auto_assign_ticket` assigns open unassigned tickets to the least-loaded active `AppAdmin.Role.SUPPORT` agent.
- **Notifications**: Automatic in-app and push notifications on system ticket creation, replies, assignments, and status changes.
- **Extensible Admin RBAC**: `IsSupportAppAdmin` allows all `AppAdmin` roles by default and can be restricted via `ALLOWED_SUPPORT_ADMIN_ROLES` / `ASSIGNABLE_SUPPORT_ADMIN_ROLES` in `support_center/permissions.py`.

## Models

- `SupportTicket` (ULID primary key): `owner`, `owner_role`, `category`, `subject`, `description`, `status` (`open`, `in_progress`, `resolved`, `closed`), `priority` (`low`, `medium`, `high`), `is_blocking`, `assigned_to`, `created_by_type`, `created_by`, `closed_at`, `created_at`, `updated_at`.
- `SupportTicketMessage` (ULID primary key): `ticket`, `sender_type`, `sender`, `message`, `created_at`.
- `SupportTicketAttachment` (ULID primary key): `message`, `file` (private storage), `original_filename`, `content_type`, `file_size`, `uploaded_by`, `created_at`.

## API Mounts

| Portal | Base Path | URL Module |
| --- | --- | --- |
| Driver | `/api/driver/help/tickets/`, `/api/driver/help/faqs/` | `support_center.urls.driver` |
| Customer | `/api/customer/support/tickets/` | `support_center.urls.customer` |
| Business Admin | `/api/business/support/tickets/` | `support_center.urls.business` |
| Business Staff | `/api/business/support/staff/tickets/` | `support_center.urls.business` |
| App Admin | `/api/admin/support/tickets/` | `support_center.urls.admin` |

### Ticket Actions

- `GET/POST .../tickets/` — List (supports `status`, `priority`, `category`, `is_blocking`, plus admin-only `owner_role`, `assigned_to`, `unassigned`) / Create
- `GET .../tickets/{id}/` — Retrieve detail
- `GET/POST .../tickets/{id}/messages/` — List / Send message (supports multipart `attachments`)
- `POST .../tickets/{id}/close/` — Close ticket (blocked for system/blocking tickets on non-admin endpoints)
- `POST .../tickets/{id}/reopen/` — Reopen closed/resolved ticket
- `POST /api/admin/support/tickets/{id}/resolve/` — Mark ticket resolved (admin only)
- `POST /api/admin/support/tickets/{id}/assign/` — Assign ticket to `user_id` (or self if omitted) (admin only)
