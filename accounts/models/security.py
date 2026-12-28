from django.conf import settings
from django.db import models
from django.utils import timezone


class BusinessPinResetRequest(models.Model):
    """
    2-step admin-verified transaction PIN reset request for a BusinessAdmin.

    Flow:
    1. BusinessAdmin submits a request (status=pending). Both the BusinessAdmin
       (security alert) and AppAdmins (with contact_phone + verification prompt)
       are notified immediately.
    2. AppAdmin contacts the BusinessAdmin on `contact_phone`, confirms identity
       (`contact_confirmed=True`), and approves (status=approved, 24h expiry,
       24h withdrawal cooldown applied).
    3. BusinessAdmin sets a new transaction PIN (status=completed, 24h withdrawal
       cooldown refreshed).
    """

    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_COMPLETED = "completed"
    STATUS_EXPIRED = "expired"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_REJECTED, "Rejected"),
        (STATUS_COMPLETED, "Completed"),
        (STATUS_EXPIRED, "Expired"),
    ]

    business_admin = models.ForeignKey(
        "accounts.BusinessAdmin",
        on_delete=models.CASCADE,
        related_name="pin_reset_requests",
    )
    business = models.ForeignKey(
        "accounts.Business",
        on_delete=models.CASCADE,
        related_name="pin_reset_requests",
    )
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default=STATUS_PENDING,
        db_index=True,
    )
    reason = models.TextField(blank=True, default="")
    contact_phone = models.CharField(max_length=32, blank=True, default="")
    contact_confirmed = models.BooleanField(default=False)

    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reviewed_business_pin_resets",
    )
    reviewer_note = models.TextField(blank=True, default="")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["business_admin", "status"]),
            models.Index(fields=["business", "status"]),
        ]

    @property
    def is_approval_valid(self) -> bool:
        if self.status != self.STATUS_APPROVED:
            return False
        if self.expires_at and timezone.now() >= self.expires_at:
            return False
        return True

    def __str__(self) -> str:
        return f"BusinessPinResetRequest#{self.pk} ({self.business_id}) [{self.status}]"
