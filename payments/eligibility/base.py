from __future__ import annotations

import logging
from datetime import timedelta

logger = logging.getLogger(__name__)

from django.db.models import Sum
from django.utils import timezone

from payments.models import Withdrawal
# from payments.models import UserAccount
from payments.services.split_calculator import get_ledger_balance

# These are read from services.py to stay DRY
from payments.payouts.helper import (
    _pending_total,
    _normalize_ledger_role,
)
from payments.payouts.constants import (
    DAILY_WITHDRAWAL_LIMIT_AMOUNT,
    DAILY_WITHDRAWAL_LIMIT_COUNT,
    WITHDRAWAL_COOLDOWN_HOURS,
    MINIMUM_BY_ROLE
)
from payments.payouts.bridge import resolve_payout_account
from dataclasses import dataclass
from payments.integrations.config import get_active_payout_provider


@dataclass
class WithdrawalDecision:
    eligible: bool
    checks: dict
    minimum_amount_kobo: int
    available_balance_kobo: int


# ---------------------------------------------------------------------------
# Base evaluator
# ---------------------------------------------------------------------------

class WithdrawalEligibilityEvaluator:
    """
    Base eligibility evaluator. Performs all shared checks:
      - recipient ready
      - minimum amount
      - sufficient balance
      - cooldown
      - daily count
      - daily amount

    Subclasses call super().evaluate() and then layer on role-specific logic.
    """

    role: str  # must be set by subclass __init__

    def __init__(self, user, amount_kobo: int, role: str):
        self.user = user
        self.amount_kobo = amount_kobo
        self.role = _normalize_ledger_role(role)
        self.now = timezone.now()

    # ------------------------------------------------------------------
    # Overridable data accessors
    # ------------------------------------------------------------------

    def get_balance(self) -> int:
        return get_ledger_balance(self.user)

    def get_pending(self) -> int:
        return _pending_total(self.user)

    def get_payout_account(self):
        """
        Resolve the concrete payout account for this actor.
        Subclasses override to point at the right model.
        Default: UserAccount (individuals).
        """
        return resolve_payout_account(self.user, self.role)

    def get_minimum(self) -> int:
        return MINIMUM_BY_ROLE.get(self.role, 0)

    # ------------------------------------------------------------------
    # Individual check methods (overridable)
    # ------------------------------------------------------------------

    def check_recipient_ready(self, account) -> bool:
        if not account:
            return False

        provider = get_active_payout_provider()
        if provider == "korapay":
            return bool(
                getattr(account, "bank_code", "")
                and getattr(account, "bank_account_number", "")
                and getattr(account, "bank_account_name", "")
            )
        return bool(account.get_recipient_code())

    def check_cooldown(self) -> bool:
        last = (
            Withdrawal.objects
            .filter(user=self.user, status="complete")
            .order_by("-completed_at")
            .first()
        )
        if not last or not last.completed_at:
            return True
        return (self.now - last.completed_at) >= timedelta(hours=WITHDRAWAL_COOLDOWN_HOURS)

    def check_daily_limits(self):
        today_start = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        today_qs = Withdrawal.objects.filter(
            user=self.user,
            status__in=["pending_batch", "processing", "complete"],
            requested_at__gte=today_start,
        )
        count = today_qs.count()
        amount = today_qs.aggregate(total=Sum("amount"))["total"] or 0
        return (
            count < DAILY_WITHDRAWAL_LIMIT_COUNT,
            amount + self.amount_kobo <= DAILY_WITHDRAWAL_LIMIT_AMOUNT,
        )

    # ------------------------------------------------------------------
    # Core evaluate — subclasses call super() then extend checks dict
    # ------------------------------------------------------------------

    def evaluate(self) -> WithdrawalDecision:
        balance = self.get_balance()
        # Withdrawal requests create a ledger debit hold immediately, so the ledger
        # balance is already the available balance (do not subtract pending twice).
        available = max(0, balance)
        minimum = self.get_minimum()
        account = self.get_payout_account()

        daily_count_ok, daily_amount_ok = self.check_daily_limits()

        checks = {
            "recipient_ready": self.check_recipient_ready(account),
            "role_eligible": self.role in MINIMUM_BY_ROLE,
            "minimum_amount": self.amount_kobo >= minimum,
            "sufficient_balance": available >= self.amount_kobo,
            "cooldown_ok": self.check_cooldown(),
            "daily_count_ok": daily_count_ok,
            "daily_amount_ok": daily_amount_ok,
        }

        return WithdrawalDecision(
            eligible=all(checks.values()),
            checks=checks,
            minimum_amount_kobo=minimum,
            available_balance_kobo=available,
        )


# ---------------------------------------------------------------------------
# Business evaluator
# ---------------------------------------------------------------------------

class BusinessWithdrawalEvaluator(WithdrawalEligibilityEvaluator):
    """
    Eligibility evaluator for business_owner role.

    Resolves the payout account from BusinessPayoutAccount (via business
    entity) rather than UserAccount. Adds a check that the business has
    completed KYC onboarding before any withdrawal is allowed.
    """

    def __init__(self, user, amount_kobo: int):
        super().__init__(user, amount_kobo, role="business_owner")

    def get_payout_account(self):
        # Bridge resolves BusinessPayoutAccount for this role
        return resolve_payout_account(self.user, self.role)

    def _check_kyc_complete(self) -> bool:
        try:
            admin = self.user.business_admin
            status = admin.cerd  # BusinessOnboardStatus
            return status.is_onboarding_complete
        except Exception:
            # If onboarding model doesn't exist yet, don't hard-block —
            # fail open here and tighten once onboarding is enforced.
            return True

    def _check_not_withdrawal_restricted(self) -> bool:
        from accounts.services.suspensions import is_restricted, resolve_business_id_for_user
        from accounts.services.profiles import PROFILE_BUSINESS_ADMIN

        biz_id = resolve_business_id_for_user(self.user, PROFILE_BUSINESS_ADMIN)
        return not is_restricted(
            self.user.id,
            role=PROFILE_BUSINESS_ADMIN,
            restriction="no_withdrawals",
            business_id=biz_id,
        )

    def evaluate(self) -> WithdrawalDecision:
        decision = super().evaluate()

        extra = {
            "kyc_complete": self._check_kyc_complete(),
            "not_withdrawal_restricted": self._check_not_withdrawal_restricted(),
        }

        merged_checks = {**decision.checks, **extra}
        return WithdrawalDecision(
            eligible=all(merged_checks.values()),
            checks=merged_checks,
            minimum_amount_kobo=decision.minimum_amount_kobo,
            available_balance_kobo=decision.available_balance_kobo,
        )


# ---------------------------------------------------------------------------
# Driver evaluator
# ---------------------------------------------------------------------------

class DriverWithdrawalEvaluator(WithdrawalEligibilityEvaluator):
    """
    Eligibility evaluator for driver role.

    Resolves payout account from UserAccount (personal account).
    Hook point for future driver-specific checks: active ride lock,
    vehicle document status, suspension flags, etc.
    """

    def __init__(self, user, amount_kobo: int):
        super().__init__(user, amount_kobo, role="driver")

    def get_payout_account(self):
        return resolve_payout_account(self.user, self.role)

    def _check_driver_active(self) -> bool:
        """
        Guard: don't allow withdrawal if driver has a withdrawal restriction
        (e.g. fraud/permanent/account-wide ban).
        """
        try:
            from accounts.services.suspensions import is_restricted
            from accounts.services.profiles import PROFILE_DRIVER

            return not is_restricted(
                self.user.id,
                role=PROFILE_DRIVER,
                restriction="no_withdrawals",
            )
        except Exception:
            return True

    def _check_bank_verified(self) -> bool:
        try:
            profile = getattr(self.user, "driver_profile", None)
            if profile and hasattr(profile, "bank_account") and profile.bank_account:
                return bool(profile.bank_account.is_verified)
            account = self.get_payout_account()
            if account:
                if getattr(account, "paystack_recipient_code", None):
                    return True
                return bool(getattr(account, "is_verified", False))
            return False
        except Exception:
            return False

    def _check_no_blocking_ticket(self) -> bool:
        try:
            from support_center.models import SupportTicket

            return not SupportTicket.objects.filter(
                owner_id=self.user_id if hasattr(self, "user_id") else self.user.id,
                owner_role=SupportTicket.OWNER_DRIVER,
                status__in=[SupportTicket.STATUS_OPEN, SupportTicket.STATUS_IN_PROGRESS],
                is_blocking=True,
            ).exists()
        except Exception:
            logger.exception(
                "Failed to evaluate blocking support tickets for user=%s; failing closed.",
                self.user_id if hasattr(self, "user_id") else getattr(self.user, "id", None),
            )
            return False

    def evaluate(self) -> WithdrawalDecision:
        decision = super().evaluate()

        extra = {
            "driver_active": self._check_driver_active(),
            "bank_verified": self._check_bank_verified(),
            "no_blocking_ticket": self._check_no_blocking_ticket(),
        }

        merged_checks = {**decision.checks, **extra}
        return WithdrawalDecision(
            eligible=all(merged_checks.values()),
            checks=merged_checks,
            minimum_amount_kobo=decision.minimum_amount_kobo,
            available_balance_kobo=decision.available_balance_kobo,
        )


# ---------------------------------------------------------------------------
# Referral evaluator (thin — no extra checks yet)
# ---------------------------------------------------------------------------

class ReferralWithdrawalEvaluator(WithdrawalEligibilityEvaluator):
    def __init__(self, user, amount_kobo: int):
        super().__init__(user, amount_kobo, role="referral")

    def get_payout_account(self):
        return resolve_payout_account(self.user, self.role)


# ---------------------------------------------------------------------------
# Dispatcher — replaces the old standalone evaluate_eligibility()
# ---------------------------------------------------------------------------

class CustomerWithdrawalEvaluator(WithdrawalEligibilityEvaluator):
    def __init__(self, user, amount_kobo: int):
        super().__init__(user, amount_kobo, role="customer")

    def get_payout_account(self):
        return resolve_payout_account(self.user, self.role)

    def _check_has_transaction_pin(self) -> bool:
        account = self.get_payout_account()
        return bool(account and getattr(account, "has_transaction_pin", False))

    def _check_security_cooldown(self) -> bool:
        from accounts.services.security_guards import is_security_cooldown_active
        is_active, _ = is_security_cooldown_active(self.user)
        return not is_active

    def _check_not_withdrawal_restricted(self) -> bool:
        from accounts.services.suspensions import is_restricted
        from accounts.services.profiles import PROFILE_CUSTOMER

        return not is_restricted(
            self.user.id,
            role=PROFILE_CUSTOMER,
            restriction="no_withdrawals",
        )

    def evaluate(self) -> WithdrawalDecision:
        decision = super().evaluate()
        extra = {
            "has_transaction_pin": self._check_has_transaction_pin(),
            "security_cooldown_ok": self._check_security_cooldown(),
            "not_withdrawal_restricted": self._check_not_withdrawal_restricted(),
        }
        merged_checks = {**decision.checks, **extra}
        return WithdrawalDecision(
            eligible=all(merged_checks.values()),
            checks=merged_checks,
            minimum_amount_kobo=decision.minimum_amount_kobo,
            available_balance_kobo=decision.available_balance_kobo,
        )


_EVALUATOR_MAP = {
    "business_owner": BusinessWithdrawalEvaluator,
    "driver": DriverWithdrawalEvaluator,
    "referral": ReferralWithdrawalEvaluator,
    "customer": CustomerWithdrawalEvaluator,
}


def evaluate_eligibility(user, amount_kobo: int, role: str | None = None) -> WithdrawalDecision:
    """
    Public entry point. Resolves the right evaluator by role and delegates.
    Backward-compatible replacement for the old standalone function.
    """
    from payments.payouts.services import _infer_ledger_role_for_user

    resolved_role = _normalize_ledger_role(role) or _infer_ledger_role_for_user(user)
    evaluator_cls = _EVALUATOR_MAP.get(resolved_role)

    if evaluator_cls is None:
        return WithdrawalDecision(
            eligible=False,
            checks={"role_eligible": False},
            minimum_amount_kobo=0,
            available_balance_kobo=0,
        )

    return evaluator_cls(user=user, amount_kobo=amount_kobo).evaluate()
