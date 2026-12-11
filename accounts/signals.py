from __future__ import annotations

from django.db.models.signals import pre_save, post_save
from django.dispatch import receiver

from accounts.services.suspensions import clear_suspension_cache
from accounts.models.business import BusinessPayoutAccount
from accounts.models.driver import DriverBankAccount
from accounts.models import Suspension, Penalty
from payments.payouts.tasks import ensure_paystack_recipient_for_driver
from payments.payouts.tasks import ensure_paystack_recipient_for_business_admin


@receiver(pre_save, sender=DriverBankAccount)
def _cache_previous_bank_state(sender, instance: DriverBankAccount, **kwargs):
    if not instance.pk:
        instance._was_verified = False
        return
    prev = DriverBankAccount.objects.filter(pk=instance.pk).values_list("is_verified", flat=True).first()
    instance._was_verified = bool(prev)


@receiver(post_save, sender=DriverBankAccount)
def _create_paystack_recipient_on_verified(sender, instance: DriverBankAccount, created: bool, **kwargs):
    if not instance.is_verified:
        return
    if getattr(instance, "_was_verified", False):
        return

    if not instance.paystack_recipient_code:
        ensure_paystack_recipient_for_driver.delay(instance.driver_id)


@receiver(post_save, sender=BusinessPayoutAccount)
def _sync_business_admin_paystack_recipient(sender, instance: BusinessPayoutAccount, created: bool, **kwargs):
    admin = getattr(instance.business, "admin", None)
    if not admin:
        return
    if not instance.bank_code or not instance.bank_account_number or not instance.bank_account_name:
        return
    if not instance.paystack_recipient_code:
        ensure_paystack_recipient_for_business_admin.delay(admin.id)


@receiver(post_save, sender=Penalty)
def check_penalty_threshold(sender, instance, created, **kwargs):
    if not created:
        return  # a strike, once issued, doesn't get re-evaluated on edits
    if getattr(instance, "_skip_threshold_signal", False):
        return  # handled atomically inside accounts.services.penalties.issue_penalty

    from accounts.services.penalties import _evaluate_strike_thresholds
    from accounts.services.suspensions import bump_penalty_version

    _evaluate_strike_thresholds(instance.user, instance.role, business=instance.business)
    bump_penalty_version(
        user_id=instance.user_id,
        role=instance.role,
        business_id=instance.business_id,
    )
