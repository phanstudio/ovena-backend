"""
payments/services/base.py - shared bank/recipient helpers via provider factory
"""
from payments.integrations.client import get_payment_client
from payments.models import AbstractPayoutAccount


def ensure_transfer_recipient(bank_account: AbstractPayoutAccount):
    recipient_code = _ensure_transfer_recipient(bank_account.bank_account_name, bank_account.bank_account_number, bank_account.bank_code)
    return recipient_code or ""


def _ensure_transfer_recipient(bank_account_name: str, bank_account_number: str, bank_code: str) -> str:
    payload = {
        "type": "nuban",
        "name": bank_account_name,
        "account_number": bank_account_number,
        "bank_code": bank_code,
        "currency": "NGN",
    }
    recipient = get_payment_client("paystack").create_transfer_recipient(payload).get("data", {})
    return recipient.get("recipient_code")


def ensure_valid_cred(bank_account_number: str, bank_code: str, provider: str = "paystack") -> str:
    payload = {
        "account_number": bank_account_number,
        "bank_code": bank_code,
    }
    recipient = get_payment_client(provider).verify_account(payload).get("data", {})
    return recipient.get("account_name")
