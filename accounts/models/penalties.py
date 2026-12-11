from __future__ import annotations

from django.db import models
from django.db.models import Q
from django.utils import timezone

from .main import User, Business
from accounts.services.profiles import (
    PROFILE_CUSTOMER,
    PROFILE_DRIVER,
    PROFILE_BUSINESS_ADMIN,
    PROFILE_BUSINESS_STAFF,
    PROFILE_APP_ADMIN,
    normalize_profile_type,
)

ROLE_ACCOUNT = "all"

PENALTY_ROLE_CHOICES = [
    (PROFILE_CUSTOMER, "Customer"),
    (PROFILE_DRIVER, "Driver"),
    (PROFILE_BUSINESS_ADMIN, "Business Admin"),
    (PROFILE_BUSINESS_STAFF, "Business Staff"),
    (PROFILE_APP_ADMIN, "App Admin"),
    (ROLE_ACCOUNT, "Account-Wide"),
]

_PENALTY_ROLE_ALIASES = {
    "business_admin": PROFILE_BUSINESS_ADMIN,
    "business_owner": PROFILE_BUSINESS_ADMIN,
    "business_staff": PROFILE_BUSINESS_STAFF,
    "app_admin": PROFILE_APP_ADMIN,
}


def normalize_penalty_role(role: str | None) -> str:
    if not role:
        return ""
    raw = str(role).strip().lower()
    if raw == ROLE_ACCOUNT:
        return ROLE_ACCOUNT
    raw = _PENALTY_ROLE_ALIASES.get(raw, raw)
    return normalize_profile_type(raw) or raw


class BanCluster(models.Model):
    """
    Groups multi-account / cross-identity bans together so admins can trace,
    audit, or lift all linked accounts and identity blocks as a unit.
    """

    reason = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    lifted_at = models.DateTimeField(null=True, blank=True)
    lifted_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"BanCluster#{self.pk} ({'active' if self.is_active else 'lifted'})"


class IdentityBan(models.Model):
    """
    Cross-account identifier denylist (phone, email, hashed BVN/NIN/bank account, device).
    Prevents banned actors from evading bans by registering new accounts.
    """

    TYPE_PHONE = "phone"
    TYPE_EMAIL = "email"
    TYPE_BVN_HASH = "bvn_hash"
    TYPE_NIN_HASH = "nin_hash"
    TYPE_BANK_ACCOUNT_HASH = "bank_account_hash"
    TYPE_DEVICE_ID = "device_id"

    IDENTIFIER_TYPE_CHOICES = [
        (TYPE_PHONE, "Phone Number"),
        (TYPE_EMAIL, "Email Address"),
        (TYPE_BVN_HASH, "BVN (Hashed)"),
        (TYPE_NIN_HASH, "NIN (Hashed)"),
        (TYPE_BANK_ACCOUNT_HASH, "Bank Account (Hashed)"),
        (TYPE_DEVICE_ID, "Device ID"),
    ]

    cluster = models.ForeignKey(
        BanCluster,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="identity_bans",
    )
    identifier_type = models.CharField(
        max_length=32, choices=IDENTIFIER_TYPE_CHOICES, db_index=True
    )
    identifier_value = models.CharField(max_length=255, db_index=True)
    reason = models.TextField(blank=True, default="")
    issued_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    is_active = models.BooleanField(default=True, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    lifted_at = models.DateTimeField(null=True, blank=True)
    lifted_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["identifier_type", "identifier_value", "is_active"],
                name="idx_idban_type_val_active",
            ),
        ]

    @property
    def is_currently_active(self) -> bool:
        if not self.is_active or self.lifted_at is not None:
            return False
        if self.expires_at is not None and self.expires_at <= timezone.now():
            return False
        return True

    def __str__(self):
        return f"IdentityBan({self.identifier_type}, active={self.is_active})"


class Penalty(models.Model):
    ISSUER_SUPPORT = "support"
    ISSUER_SYSTEM = "system"
    ISSUER_ADMIN = "admin"
    ISSUER_CHOICES = [
        (ISSUER_SUPPORT, "Support"),
        (ISSUER_SYSTEM, "System"),
        (ISSUER_ADMIN, "Admin"),
    ]

    CATEGORY_REFUND_FAULT = "refund_fault"
    CATEGORY_LATE_DELIVERY = "late_delivery"
    CATEGORY_ORDER_CANCELLATION = "order_cancellation"
    CATEGORY_FRAUD = "fraud"
    CATEGORY_ABUSE = "abuse"
    CATEGORY_POLICY_VIOLATION = "policy_violation"
    CATEGORY_OTHER = "other"
    CATEGORY_CHOICES = [
        (CATEGORY_REFUND_FAULT, "Refund Fault"),
        (CATEGORY_LATE_DELIVERY, "Late Delivery"),
        (CATEGORY_ORDER_CANCELLATION, "Order Cancellation"),
        (CATEGORY_FRAUD, "Fraud"),
        (CATEGORY_ABUSE, "Abuse / Misconduct"),
        (CATEGORY_POLICY_VIOLATION, "Policy Violation"),
        (CATEGORY_OTHER, "Other"),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="penalties")
    role = models.CharField(max_length=20, choices=PENALTY_ROLE_CHOICES, db_index=True)
    business = models.ForeignKey(
        Business,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="penalties",
    )
    category = models.CharField(
        max_length=32, choices=CATEGORY_CHOICES, default=CATEGORY_OTHER
    )
    points = models.PositiveSmallIntegerField(default=1)
    reason = models.TextField()
    source_type = models.CharField(max_length=40, blank=True, default="")
    source_id = models.CharField(max_length=80, blank=True, default="")
    evidence_assets = models.ManyToManyField(
        "image.ImageAsset", blank=True, related_name="penalties"
    )
    is_active = models.BooleanField(default=True, db_index=True)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    void_reason = models.TextField(blank=True, default="")
    expires_at = models.DateTimeField(null=True, blank=True)
    issued_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    issuer_type = models.CharField(
        max_length=20, choices=ISSUER_CHOICES, default=ISSUER_SUPPORT
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "role", "is_active"], name="idx_pen_user_role_act"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "role", "source_type", "source_id"],
                condition=~Q(source_type="") & ~Q(source_id=""),
                name="uniq_penalty_source_per_user_role",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.role:
            self.role = normalize_penalty_role(self.role)
        super().save(*args, **kwargs)

    @property
    def is_effective(self) -> bool:
        if not self.is_active:
            return False
        if self.expires_at is not None and self.expires_at <= timezone.now():
            return False
        return True

    def __str__(self):
        return f"Penalty#{self.pk} user={self.user_id} role={self.role} pts={self.points}"


class Suspension(models.Model):
    SCOPE_PROFILE = "profile"
    SCOPE_ACCOUNT = "account"
    SCOPE_BUSINESS = "business"
    SCOPE_CHOICES = [
        (SCOPE_PROFILE, "Single Profile"),
        (SCOPE_ACCOUNT, "Account-Wide (All Profiles)"),
        (SCOPE_BUSINESS, "Business-Wide"),
    ]

    LEVEL_RESTRICTED = "restricted"
    LEVEL_TEMPORARY = "temporary"
    LEVEL_PERMANENT = "permanent"
    LEVEL_CHOICES = [
        (LEVEL_RESTRICTED, "Restricted"),
        (LEVEL_TEMPORARY, "Temporary"),
        (LEVEL_PERMANENT, "Permanent"),
    ]

    TRIGGER_STRIKE = "strike_threshold"
    TRIGGER_MANUAL = "manual_admin"
    TRIGGER_IDENTITY = "identity_match"
    TRIGGER_FRAUD = "fraud_auto"
    TRIGGER_CHOICES = [
        (TRIGGER_STRIKE, "Strike Threshold"),
        (TRIGGER_MANUAL, "Manual Admin Action"),
        (TRIGGER_IDENTITY, "Linked Identity Ban"),
        (TRIGGER_FRAUD, "Automated Fraud Detection"),
    ]

    RESTRICTION_FULL_LOCK = "full_lock"
    RESTRICTION_NO_ORDERS = "no_orders"
    RESTRICTION_NO_DISPATCH = "no_dispatch"
    RESTRICTION_NO_WITHDRAWALS = "no_withdrawals"

    scope = models.CharField(
        max_length=20, choices=SCOPE_CHOICES, default=SCOPE_PROFILE, db_index=True
    )
    user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="suspensions",
    )
    role = models.CharField(
        max_length=20,
        choices=PENALTY_ROLE_CHOICES,
        blank=True,
        default="",
        db_index=True,
    )
    business = models.ForeignKey(
        Business,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="suspensions",
    )
    ban_cluster = models.ForeignKey(
        BanCluster,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="suspensions",
    )
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES, db_index=True)
    restrictions = models.JSONField(default=list, blank=True)
    reason = models.TextField(blank=True, default="")
    trigger_type = models.CharField(
        max_length=24, choices=TRIGGER_CHOICES, default=TRIGGER_MANUAL
    )
    issued_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    starts_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    lifted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    lifted_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    lift_reason = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["user", "scope", "role", "lifted_at"],
                name="idx_susp_user_scope_role",
            ),
            models.Index(
                fields=["business", "scope", "lifted_at"],
                name="idx_susp_biz_scope",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.role:
            self.role = normalize_penalty_role(self.role)
        if self.scope == self.SCOPE_ACCOUNT and not self.role:
            self.role = ROLE_ACCOUNT
        super().save(*args, **kwargs)

    @property
    def is_currently_active(self) -> bool:
        now = timezone.now()
        if self.lifted_at is not None:
            return False
        if self.starts_at and self.starts_at > now:
            return False
        if self.expires_at is not None and self.expires_at <= now:
            return False
        return True

    def __str__(self):
        target = f"business={self.business_id}" if self.scope == self.SCOPE_BUSINESS else f"user={self.user_id}:{self.role or self.scope}"
        return f"Suspension#{self.pk} [{self.scope}/{self.level}] {target}"


class Appeal(models.Model):
    STATUS_PENDING = "pending"
    STATUS_UNDER_REVIEW = "under_review"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_WITHDRAWN = "withdrawn"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_UNDER_REVIEW, "Under Review"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_REJECTED, "Rejected"),
        (STATUS_WITHDRAWN, "Withdrawn"),
    ]

    appellant = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="appeals",
    )
    suspension = models.ForeignKey(
        Suspension,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="appeals",
    )
    penalty = models.ForeignKey(
        Penalty,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="appeals",
    )
    reason = models.TextField(blank=True, default="")
    evidence_assets = models.ManyToManyField(
        "image.ImageAsset", blank=True, related_name="appeals"
    )
    submitted_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    status = models.CharField(
        max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True
    )
    reviewed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    resolution_notes = models.TextField(blank=True, default="")
    void_linked_penalties = models.BooleanField(default=False)

    class Meta:
        ordering = ["-submitted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["suspension"],
                condition=Q(
                    suspension__isnull=False,
                    status__in=["pending", "under_review"],
                ),
                name="uniq_open_appeal_per_suspension",
            ),
            models.UniqueConstraint(
                fields=["penalty"],
                condition=Q(
                    penalty__isnull=False,
                    status__in=["pending", "under_review"],
                ),
                name="uniq_open_appeal_per_penalty",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.appellant_id:
            if self.suspension_id and self.suspension.user_id:
                self.appellant_id = self.suspension.user_id
            elif self.penalty_id and self.penalty.user_id:
                self.appellant_id = self.penalty.user_id
        super().save(*args, **kwargs)

    def approve(self, reviewer, notes: str = "", void_penalties: bool = False):
        from accounts.services.penalties import review_appeal

        return review_appeal(
            appeal=self,
            reviewer=reviewer,
            decision=self.STATUS_APPROVED,
            notes=notes,
            void_penalties=void_penalties,
        )

    def reject(self, reviewer, notes: str = ""):
        from accounts.services.penalties import review_appeal

        return review_appeal(
            appeal=self,
            reviewer=reviewer,
            decision=self.STATUS_REJECTED,
            notes=notes,
        )

    def __str__(self):
        target = f"suspension={self.suspension_id}" if self.suspension_id else f"penalty={self.penalty_id}"
        return f"Appeal#{self.pk} ({self.status}) {target}"
