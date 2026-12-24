from django.conf import settings
from django.core.validators import validate_email
from django.core.exceptions import ValidationError

from payments.integrations.client import client
from payments.integrations.korapay.classify import classify_korapay_error
from payments.integrations.korapay.errors import KorapayClientError
from payments.integrations.paystack.errors import PaystackClientError
from payments.integrations.paystack.classify import classify_paystack_error
from payments.services.sale_service import initialize_sale


paystack_client = client


def initialize_paystack_transaction(amount, email):
    """
    Initialize a Paystack transaction using the unified PaystackClient.
    """
    payload = {
        "amount": round(amount * 100),  # amount in kobo (5000 = ₦50.00)
        "email": check_email_with_default(email),
    }
    return paystack_client.initialize_transaction(payload)


def initialize_order_sale(order, provider: str | None = None):
    """
    Initialize a Sale for a menu order and return the gateway payment URL + reference.
    """
    branch = order.branch
    if not branch:
        raise ValueError("Order has no branch")

    business_owner_id = None
    business = getattr(branch, "business", None)
    admin = getattr(business, "admin", None) if business else None
    if admin and admin.user_id:
        business_owner_id = str(admin.user_id)

    if not business_owner_id:
        raise ValueError("Branch has no business owner user")

    total_ngn = max(order.grand_total, 500)
    amount_kobo = int(total_ngn * 100)

    items_total_kobo = int(order.subtotal * 100)
    delivery_fee_kobo = int(order.delivery_price * 100)
    platform_fee_percent = float(order.ovena_commission or 5)

    try:
        result = initialize_sale(
            payer_id=str(order.orderer.user_id),
            driver_id=str(order.driver.user_id) if order.driver_id else None,
            business_owner_id=business_owner_id,
            amount_kobo=amount_kobo,
            provider=provider,
            metadata={
                "order_id": str(order.id),
                "order_number": order.order_number,
                "split_rule": "order_v1",
                "items_total_kobo": items_total_kobo,
                "delivery_fee_kobo": delivery_fee_kobo,
                "platform_fee_type": "percent",
                "platform_fee_percent": platform_fee_percent,
                "platform_fee_fixed_kobo": 500 * 100,
            },
        )
    except PaystackClientError as exc:
        raise classify_paystack_error(exc) from exc
    except KorapayClientError as exc:
        raise classify_korapay_error(exc) from exc

    return result


def check_email_with_default(email: str) -> str:
    try:
        validate_email(email)
        return email
    except ValidationError:
        return settings.DEFAULT_PAYMENT_EMAIL
