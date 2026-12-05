from django.core.mail import EmailMessage
from django.db.models import Q

from common.mail.services import send_email
from common.phone.services import send_regular_sms
from notifications.services import notify_user


def search_drivers_queryset(qs, query: str | None):
    """Filter DriverProfile queryset by ID, name, email, phone number, or plate number."""
    term = (query or "").strip()
    if not term:
        return qs

    filters = (
        Q(first_name__icontains=term)
        | Q(last_name__icontains=term)
        | Q(user__email__icontains=term)
        | Q(user__phone_number__icontains=term)
        | Q(vehicle_number__icontains=term)
    )
    if term.isdigit():
        filters |= Q(id=int(term)) | Q(user_id=int(term))

    return qs.filter(filters)


def contact_driver(
    *,
    driver,
    admin_user,
    channel: str,
    title: str | None,
    message: str,
    payload: dict | None = None,
) -> dict:
    """
    Contact an individual rider via push notification, SMS, email, or all channels,
    returning delivery statuses alongside the rider's contact details.
    """
    resolved_title = (title or "").strip() or "Message from Ovena Admin"
    phone_number = str(driver.user.phone_number) if driver.user.phone_number else None
    email = driver.user.email or None

    delivery: dict[str, dict] = {}
    channels = ["push", "sms", "email"] if channel == "all" else [channel]

    if "push" in channels:
        try:
            notif = notify_user(
                user=driver.user,
                title=resolved_title,
                body=message,
                notification_type="admin_message",
                payload={
                    **(payload or {}),
                    "admin_id": admin_user.id,
                    "driver_id": driver.id,
                },
                push=True,
            )
            delivery["push"] = {"sent": True, "notification_id": notif.id}
        except Exception as exc:
            delivery["push"] = {"sent": False, "error": str(exc)}

    if "sms" in channels:
        if not phone_number:
            delivery["sms"] = {"sent": False, "error": "Driver has no phone number"}
        else:
            try:
                send_regular_sms(phone_number, message)
                delivery["sms"] = {"sent": True, "phone_number": phone_number}
            except Exception as exc:
                delivery["sms"] = {"sent": False, "error": str(exc)}

    if "email" in channels:
        if not email:
            delivery["email"] = {"sent": False, "error": "Driver has no email address"}
        else:
            try:
                mail = EmailMessage(
                    subject=resolved_title,
                    body=message,
                    to=[email],
                )
                result = send_email(mail)
                sent_ok = bool(result.get("success", True)) if isinstance(result, dict) else True
                delivery["email"] = {
                    "sent": sent_ok,
                    "email": email,
                    **({"error": result.get("error")} if isinstance(result, dict) and not sent_ok else {}),
                }
            except Exception as exc:
                delivery["email"] = {"sent": False, "error": str(exc)}

    return {
        "detail": "Rider contact processed",
        "driver_id": driver.id,
        "user_id": driver.user_id,
        "driver_name": driver.full_name,
        "contact": {
            "phone_number": phone_number,
            "email": email,
        },
        "channel": channel,
        "delivery": delivery,
    }
