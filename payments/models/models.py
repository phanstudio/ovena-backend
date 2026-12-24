import hashlib
import os
import uuid
from django.core.exceptions import ValidationError
from django.db import models
from accounts.models import User
from authflow.services.model import ULIDField
from .accounts import AbstractPayoutAccount
from django.contrib.auth.hashers import check_password, make_password
from django.utils import timezone

class UserAccount(AbstractPayoutAccount):
    """
    Payment-specific extension of the core User model.
    Used for individual actors: drivers, referral users, etc.
    """

    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name="payment_account",
    )

    transaction_pin_hash = models.CharField(max_length=128, blank=True, default="")
    bank_name = models.CharField(max_length=120)
    last_bank_change_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "payments_user_account"

    @property
    def has_transaction_pin(self) -> bool:
        return bool(self.transaction_pin_hash)

    def set_transaction_pin(self, raw_pin: str) -> None:
        self.transaction_pin_hash = make_password(raw_pin)

    def check_transaction_pin(self, raw_pin: str) -> bool:
        if not self.transaction_pin_hash:
            return False
        return check_password(raw_pin, self.transaction_pin_hash)
    
    def get_recipient_code(self) -> str:
        return self.paystack_recipient_code or ""

    def __str__(self) -> str:
        return f"{self.bank_account_name} ({self.bank_code})"


class PlatformConfig(models.Model):
    key = models.CharField(max_length=100, unique=True)
    value = models.TextField()
    description = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def get(cls, key, default=None):
        try:
            return cls.objects.get(key=key).value
        except cls.DoesNotExist:
            return default

    def __str__(self):
        return f"{self.key} = {self.value}"

    class Meta:
        verbose_name_plural = "Platform Configs"


class Bank(models.Model):
    country = models.CharField(max_length=50)  # ISO 3166-1 alpha-2, e.g. "NG"
    code = models.CharField(max_length=20)
    korapay_code = models.CharField(max_length=20, blank=True, default="")
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=50)
    supports_transfer = models.BooleanField(default=True)
    active = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["country", "code"],
                name="unique_bank_per_country",
            )
        ]

    def get_code_for_provider(self, provider: str) -> str:
        normalized = (provider or "").strip().lower()
        provider_specific = getattr(self, f"{normalized}_code", "") if normalized else ""
        return provider_specific or self.code

    def __str__(self):
        return self.name


class PaymentIdempotencyKey(models.Model):
    scope = models.CharField(max_length=64)
    actor_id = models.CharField(max_length=64)
    key = models.CharField(max_length=128)
    request_hash = models.CharField(max_length=64)
    response_snapshot = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["scope", "actor_id", "key"], name="uniq_payment_idempotency_scope_actor_key"),
        ]


class ResponsibleParty(models.TextChoices):
    BUSINESS = "business", "Business"
    DRIVER = "driver", "Driver"
    PLATFORM = "platform", "Platform"


class Sale(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"),
        ("paid", "Paid"),
        ("in_escrow", "In Escrow"),
        ("completed", "Completed"),
        ("refunded", "Refunded"),
        ("disputed", "Disputed"),
    ]

    ResponsibleParty = ResponsibleParty

    RESPONSIBLE_BUSINESS = ResponsibleParty.BUSINESS.value
    RESPONSIBLE_DRIVER = ResponsibleParty.DRIVER.value
    RESPONSIBLE_PLATFORM = ResponsibleParty.PLATFORM.value

    RESPONSIBLE_PARTY_CHOICES = ResponsibleParty.choices

    SOURCE_POINTS = "points"
    SOURCE_PAYSTACK = "paystack"
    SOURCE_KORAPAY = "korapay"

    PAYMENT_SOURCE_CHOICES = [
        (SOURCE_POINTS, "Points"),
        (SOURCE_PAYSTACK, "Paystack"),
        (SOURCE_KORAPAY, "Korapay"),
    ]

    # id = ULIDField(primary_key=True, editable=False)
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    reference = models.CharField(max_length=100, unique=True)
    paystack_reference = models.CharField(max_length=100, unique=True, null=True, blank=True)
    provider_reference = models.CharField(max_length=100, unique=True, null=True, blank=True)
    paystack_access_code = models.CharField(max_length=100, blank=True)
    payment_source = models.CharField(max_length=100, choices=PAYMENT_SOURCE_CHOICES, default=SOURCE_PAYSTACK)

    payer = models.ForeignKey(User, on_delete=models.PROTECT, related_name="purchases")
    driver = models.ForeignKey(User, on_delete=models.PROTECT, related_name="driven_sales", null=True, blank=True)
    business_owner = models.ForeignKey(User, on_delete=models.PROTECT, related_name="business_sales")
    referral_user = models.ForeignKey(User, on_delete=models.SET_NULL, related_name="referral_sales", null=True, blank=True)

    total_amount = models.BigIntegerField()
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default="pending")
    split_snapshot = models.JSONField(default=dict)
    metadata = models.JSONField(default=dict)

    service_completed_at = models.DateTimeField(null=True, blank=True)
    refunded_at = models.DateTimeField(null=True, blank=True)
    refund_reason = models.TextField(blank=True)

    responsible_party = models.CharField(max_length=30, choices=RESPONSIBLE_PARTY_CHOICES, blank=True)
    responsible_party_reason = models.TextField(blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def gateway_reference(self) -> str:
        return self.provider_reference or self.paystack_reference or self.reference

    def __str__(self):
        return f"Sale {self.reference} - NGN {self.total_amount / 100:.2f}"


class LedgerEntry(models.Model):
    ROLES = [
        ("driver", "Driver"),
        ("business_owner", "Business Owner"),
        ("referral", "Referral"),
        ("platform", "Platform"),
        ("customer", "Customer"),
    ]
    TYPES = [
        ("credit", "Credit"),
        ("debit", "Debit"),
        ("reversal", "Reversal"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name="ledger_entries")
    sale = models.ForeignKey(Sale, on_delete=models.PROTECT, related_name="ledger_entries", null=True, blank=True)
    role = models.CharField(max_length=50, choices=ROLES)
    type = models.CharField(max_length=50, choices=TYPES)
    amount = models.BigIntegerField()
    balance_after = models.BigIntegerField()
    seq = models.BigIntegerField(default=1, db_index=True)
    hash_version = models.PositiveSmallIntegerField(default=2)
    previous_hash = models.CharField(max_length=64, default="GENESIS")
    row_hash = models.CharField(max_length=64)
    notes = models.TextField(blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["sale", "user", "role", "type"],
                condition=models.Q(type__in=["credit", "reversal"]),
                name="uniq_ledger_credit_reversal_per_sale_user_role",
            ),
            models.UniqueConstraint(
                fields=["user", "seq"],
                name="uniq_ledger_entry_user_seq",
            ),
        ]
        indexes = [
            models.Index(fields=["user", "seq"]),
        ]

    def save(self, *args, **kwargs):
        if self.pk and LedgerEntry.objects.filter(pk=self.pk).exists():
            raise ValidationError("LedgerEntry rows are immutable.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("LedgerEntry rows cannot be deleted.")

    def verify_hash(self):
        return self.row_hash == LedgerEntry.generate_hash(
            sale_id=str(self.sale_id) if self.sale_id else "withdrawal",
            user_id=str(self.user_id),
            amount=self.amount,
            balance_after=self.balance_after,
            entry_type=self.type,
            role=self.role,
            created_at=self.created_at.isoformat(),
            previous_hash=self.previous_hash or "GENESIS",
            seq=self.seq,
            version=self.hash_version,
        )

    @staticmethod
    def generate_hash(
        sale_id,
        user_id,
        amount,
        balance_after=0,
        entry_type="",
        role="",
        created_at="",
        previous_hash="GENESIS",
        seq=1,
        version=2,
    ):
        salt = os.environ.get("LEDGER_HASH_SALT", "")
        if not salt:
            raise ValueError("LEDGER_HASH_SALT env variable not set")
        if version == 1:
            payload = f"{sale_id}|{user_id}|{amount}|{entry_type}|{role}|{created_at}|{salt}"
        else:
            prev = previous_hash or "GENESIS"
            payload = f"{sale_id}|{user_id}|{amount}|{balance_after}|{seq}|{entry_type}|{role}|{created_at}|{prev}|{salt}"
        return hashlib.sha256(payload.encode()).hexdigest()

    def __str__(self):
        return f"{self.type} NGN {abs(self.amount)/100:.2f} - {self.user} ({self.role}) seq={self.seq}"


class Withdrawal(models.Model):
    STATUS_CHOICES = [
        ("pending_batch", "Pending Batch"),
        ("processing", "Processing"),
        ("complete", "Complete"),
        ("failed", "Failed"),
        ("cancelled", "Cancelled"),
        ("reversed", "Reversed"),
    ]
    STRATEGY_BATCH = "batch"
    STRATEGY_REALTIME = "realtime"
    STRATEGY_CHOICES = [
        (STRATEGY_BATCH, "Batch"),
        (STRATEGY_REALTIME, "Realtime"),
    ]
    PROVIDER_PAYSTACK = "paystack"
    PROVIDER_KORAPAY = "korapay"
    PROVIDER_CHOICES = [
        (PROVIDER_PAYSTACK, "Paystack"),
        (PROVIDER_KORAPAY, "Korapay"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.PROTECT, related_name="withdrawals")
    amount = models.BigIntegerField()
    status = models.CharField(max_length=50, choices=STATUS_CHOICES, default="pending_batch")
    strategy = models.CharField(max_length=20, choices=STRATEGY_CHOICES, default=STRATEGY_BATCH)
    provider = models.CharField(max_length=30, choices=PROVIDER_CHOICES, default=PROVIDER_PAYSTACK, db_index=True)

    idempotency_key = models.CharField(max_length=128, blank=True)

    batch_date = models.DateField(null=True, blank=True)
    retry_count = models.IntegerField(default=0)
    max_retries = models.IntegerField(default=3)

    paystack_transfer_code = models.CharField(max_length=100, blank=True)
    paystack_transfer_ref = models.CharField(max_length=100, unique=True, null=True, blank=True)
    paystack_recipient_code = models.CharField(max_length=100, blank=True, default="")

    provider_transfer_code = models.CharField(max_length=100, blank=True, default="")
    provider_transfer_ref = models.CharField(max_length=100, unique=True, null=True, blank=True)

    destination_bank_code = models.CharField(max_length=20, blank=True, default="")
    destination_account_number = models.CharField(max_length=20, blank=True, default="")
    destination_account_name = models.CharField(max_length=255, blank=True, default="")

    ledger_entry = models.OneToOneField(LedgerEntry, on_delete=models.PROTECT, null=True, blank=True)
    refund_ledger_entry = models.OneToOneField(LedgerEntry, on_delete=models.PROTECT, null=True, blank=True, related_name="refunded_withdrawal")
    failure_reason = models.TextField(blank=True)

    requested_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    is_flagged = models.BooleanField(default=False, db_index=True)
    flag_reason = models.CharField(max_length=255, blank=True)
    flagged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "idempotency_key"], condition=~models.Q(idempotency_key=""), name="uniq_withdrawal_user_idem"),
        ]

    @property
    def transfer_reference(self) -> str:
        return (
            self.provider_transfer_ref
            or self.paystack_transfer_ref
            or self.provider_transfer_code
            or self.paystack_transfer_code
            or ""
        )

    def __str__(self):
        return f"Withdrawal NGN {self.amount/100:.2f} - {self.user} [{self.status}]"


class PaystackWebhookLog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    provider = models.CharField(max_length=30, default="paystack", db_index=True)
    event_type = models.CharField(max_length=100)
    event_id = models.CharField(max_length=100, blank=True)
    event_hash = models.CharField(max_length=64, db_index=True)
    paystack_reference = models.CharField(max_length=100, blank=True)
    payload = models.JSONField()
    signature_valid = models.BooleanField(default=False)
    processed = models.BooleanField(default=False)
    processed_at = models.DateTimeField(null=True, blank=True)
    error_reason = models.TextField(blank=True)
    received_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        if self.pk and PaystackWebhookLog.objects.filter(pk=self.pk).exists():
            original = PaystackWebhookLog.objects.get(pk=self.pk)
            immutable_fields = ["provider", "event_type", "event_id", "event_hash", "paystack_reference", "payload", "signature_valid", "received_at"]
            for field in immutable_fields:
                if getattr(original, field) != getattr(self, field):
                    raise ValidationError("Webhook payload fields are immutable after insert.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("WebhookLog rows cannot be deleted.")

    class Meta:
        verbose_name = "Paystack Webhook Log"
        constraints = [
            models.UniqueConstraint(fields=["event_hash"], name="uniq_paystack_event_hash"),
            models.UniqueConstraint(fields=["event_id"], condition=~models.Q(event_id=""), name="uniq_paystack_event_id"),
        ]


class ReconciliationLog(models.Model):
    STATUS_CHOICES = [
        ("clean", "Clean"),
        ("mismatches_found", "Mismatches Found"),
        ("error", "Error"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    run_date = models.DateField()
    status = models.CharField(max_length=50, choices=STATUS_CHOICES)
    total_checked = models.IntegerField(default=0)
    mismatches = models.IntegerField(default=0)
    mismatch_details = models.JSONField(default=list)
    error_message = models.TextField(blank=True)
    ran_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Reconciliation {self.run_date} - {self.status}"
