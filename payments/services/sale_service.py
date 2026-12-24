"""
sale_service.py - initialize payment, complete service, process refund
"""
import logging
import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from payments.models import Sale, User, ResponsibleParty
from payments.services.split_calculator import (
    calculate_split,
    credit_all_parties,
    load_split_config,
    reverse_ledger_entries,
)
from payments.integrations.client import get_payment_client
from payments.integrations.config import (
    SUPPORTED_PROVIDERS,
    get_active_checkout_provider,
    is_provider_configured,
)
from referrals.services import referred_by
from accounts.services.penalties import record_sales_penalty

logger = logging.getLogger(__name__)


@transaction.atomic
def initialize_sale(
    payer_id,
    driver_id,
    business_owner_id,
    amount_kobo,
    metadata=None,
    provider: str | None = None,
):
    """
    STEP 1: User is about to pay.
    Creates gateway payment link (Paystack or Korapay) + pending Sale record.
    Returns payment URL to redirect the user to.
    """
    active_provider = (provider or get_active_checkout_provider()).strip().lower()
    if active_provider not in SUPPORTED_PROVIDERS:
        raise ValueError(f"Unsupported payment provider: {active_provider}")
    if not is_provider_configured(active_provider):
        raise ValueError(f"Payment provider '{active_provider}' is not configured.")

    payer = User.objects.get(id=payer_id)
    driver = User.objects.get(id=driver_id) if driver_id else None
    business_owner = User.objects.get(id=business_owner_id)
    referral = referred_by(payer)
    referral_user = referral.referrer_user if referral else None

    config = load_split_config() #remove
    split = calculate_split(amount_kobo, bool(referral_user), config, metadata=metadata or {})

    sale_ref = f"SALE_{uuid.uuid4().hex[:12].upper()}"

    callback_url = (
        getattr(settings, "KORAPAY_CALLBACK_URL", "")
        if active_provider == "korapay"
        else getattr(
            settings,
            "PAYSTACK_CALLBACK_URL",
            "https://ovena-backend-production.up.railway.app/api/payments/paystack/callback/",
        )
    )

    payload = {
        "email": payer.email,
        "amount": amount_kobo,
        "reference": sale_ref,
        "metadata": {
            "sale_reference": sale_ref,
            "driver_id": str(driver.id) if driver else None,
            "business_owner_id": str(business_owner.id),
            "referral_user_id": str(referral_user.id) if referral_user else None,
            "split_breakdown": split,
            **(metadata or {}),
        },
        "callback_url": callback_url,
    }
    gateway_client = get_payment_client(active_provider)
    data = gateway_client.initialize_transaction(payload).get("data", {})

    gateway_ref = data.get("reference", sale_ref)

    metadata_snapshot = {
        **(metadata or {}),
        "payment_provider": active_provider,
        "split_inputs": split.get("inputs", {}),
        "split_policy": split.get("policy", {}),
        "split_amounts": split.get("amounts", {}),
        "split_total_kobo": split.get("total"),
        "split_has_referral": split.get("has_referral"),
        "split_mismatch_kobo": split.get("mismatch_kobo", 0),
    }

    sale = Sale.objects.create(
        reference=sale_ref,
        paystack_reference=gateway_ref if active_provider == Sale.SOURCE_PAYSTACK else None,
        provider_reference=gateway_ref,
        paystack_access_code=data.get("access_code", ""),
        payer=payer,
        driver=driver,
        business_owner=business_owner,
        referral_user=referral_user,
        total_amount=amount_kobo,
        status="pending",
        split_snapshot=split,
        metadata=metadata_snapshot,
        payment_source=active_provider,
    )

    return {
        "sale_id": str(sale.id),
        "reference": sale_ref,
        "provider": active_provider,
        "payment_url": data.get("authorization_url") or data.get("checkout_url", ""),
        "amount_ngn": amount_kobo / 100,
        "split_preview": {k: f"NGN {v/100:.2f}" for k, v in split["amounts"].items()},
    }

@transaction.atomic
def initialize_points_sale(payer_id, driver_id, business_owner_id, amount_kobo, metadata=None):
    """
    Same split logic and Sale shape as initialize_sale. Diverges only in
    that there's no Paystack round trip -- points are debited synchronously
    by the caller, so this Sale is created already captured (status="paid")
    instead of "pending" awaiting a webhook.
    """
    payer = User.objects.get(id=payer_id)
    driver = User.objects.get(id=driver_id) if driver_id else None
    business_owner = User.objects.get(id=business_owner_id)
    referral = referred_by(payer)
    referral_user = referral.referrer_user if referral else None

    config = load_split_config()
    split = calculate_split(amount_kobo, bool(referral_user), config, metadata=metadata or {})

    sale_ref = f"PTS_{uuid.uuid4().hex[:12].upper()}" #SALE_

    metadata_snapshot = {
        **(metadata or {}),
        "payment_source": "points",
        "split_inputs": split.get("inputs", {}),
        "split_policy": split.get("policy", {}),
        "split_amounts": split.get("amounts", {}),
        "split_total_kobo": split.get("total"),
        "split_has_referral": split.get("has_referral"),
        "split_mismatch_kobo": split.get("mismatch_kobo", 0),
    }

    sale = Sale.objects.create(
        reference=sale_ref,
        payer=payer,
        driver=driver,
        business_owner=business_owner,
        referral_user=referral_user,
        total_amount=amount_kobo,
        status="in_escrow",
        split_snapshot=split,
        metadata=metadata_snapshot,
        payment_source=Sale.SOURCE_POINTS,
    )

    return {"sale_id": str(sale.id), "reference": sale_ref}

def assign_driver(order, driver_id):
    Sale.objects.filter(id=order.sale_id).update(driver_id=driver_id)

@transaction.atomic
def complete_service(sale_id, picked_up: bool= False):
    """
    STEP 2: Service is done. Credit all parties from the frozen split snapshot.
    """
    sale = Sale.objects.select_for_update().get(id=sale_id)

    if sale.status != "in_escrow":
        raise ValueError(f"Cannot complete sale with status: {sale.status}")

    split = sale.split_snapshot
    credit_all_parties(sale, split, picked_up)

    sale.status = "completed"
    sale.service_completed_at = timezone.now()
    sale.save()

    return {
        "success": True,
        "sale_reference": sale.reference,
        "credits_issued": {k: v / 100 for k, v in split["amounts"].items()},
    }


@transaction.atomic
def process_refund(
    sale_id,
    reason,
    responsible_party: str | ResponsibleParty = ResponsibleParty.BUSINESS,
    responsible_party_reason: str = "",
):
    """
    STEP 3 (if needed): Refund the user.
    Reverses ledger entries (based on responsible party fault),
    awards compensation points to the customer, and penalizes the responsible party.
    """
    from points.service import award_refund_compensation

    if isinstance(responsible_party, str):
        responsible_party = ResponsibleParty(responsible_party.lower().strip())
    elif not isinstance(responsible_party, ResponsibleParty):
        raise ValueError(f"Invalid responsible_party: {responsible_party!r}")

    sale = Sale.objects.select_for_update().get(id=sale_id)

    if sale.status == "refunded":
        raise ValueError("Already refunded")
    if sale.status not in ("paid", "in_escrow", "completed"):
        raise ValueError(f"Cannot refund sale with status: {sale.status}")

    if sale.status == "completed":
        reverse_ledger_entries(sale, reason, responsible_party=responsible_party)

    try:
        award_refund_compensation(
            user=sale.payer,
            sale=sale,
            idempotency_key=f"refund_comp:{sale.id}",
            points=int(sale.total_amount // 100),
        )
    except Exception as e:
        logger.error(f"Failed to award refund compensation points for sale {sale.id}: {e}")

    sale.status = "refunded"
    sale.refunded_at = timezone.now()
    sale.refund_reason = reason
    sale.responsible_party = responsible_party.value
    sale.responsible_party_reason = responsible_party_reason
    sale.save()

    if responsible_party in (ResponsibleParty.BUSINESS, ResponsibleParty.DRIVER):
        try:
            record_sales_penalty(sale, sale.order)
        except Exception as e:
            logger.error(f"Failed to record penalty for sale {sale.id}: {e}")

    return {
        "success": True,
        "amount_refunded": sale.total_amount / 100,
        "responsible_party": responsible_party.value,
    }


@transaction.atomic
def cancel_sale(
    sale_id,
    reason,
    responsible_party: str | ResponsibleParty = ResponsibleParty.PLATFORM,
    responsible_party_reason: str = "",
):
    """
    Entry point for order cancellations. Post-delivery disputes should keep
    calling process_refund directly.
    """
    if isinstance(responsible_party, str):
        responsible_party = ResponsibleParty(responsible_party.lower().strip())
    elif not isinstance(responsible_party, ResponsibleParty):
        raise ValueError(f"Invalid responsible_party: {responsible_party!r}")

    sale = Sale.objects.select_for_update().select_related("order").get(id=sale_id)

    if sale.status == "refunded":
        return {"success": True, "already_cancelled": True}

    if sale.status == "pending":
        sale.status = "refunded"
        sale.refunded_at = timezone.now()
        sale.refund_reason = reason
        sale.responsible_party = responsible_party.value
        sale.responsible_party_reason = responsible_party_reason
        sale.save()

        if responsible_party in (ResponsibleParty.BUSINESS, ResponsibleParty.DRIVER):
            try:
                record_sales_penalty(sale, sale.order)
            except Exception as e:
                logger.error(f"Failed to record penalty for sale {sale.id}: {e}")

        return {"success": True, "amount_refunded": 0, "responsible_party": responsible_party.value}

    if sale.status in ("paid", "in_escrow"):
        return process_refund(
            sale_id,
            reason,
            responsible_party=responsible_party,
            responsible_party_reason=responsible_party_reason,
        )

    raise ValueError(
        f"Cannot cancel sale with status: {sale.status}. "
        f"Completed sales need a dispute review -- call process_refund directly."
    )
