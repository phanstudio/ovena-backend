from __future__ import annotations

from datetime import date

from django.db.models import Q

from payments.integrations.client import get_payment_client
from payments.integrations.korapay.client import naira_to_kobo
from payments.models import ReconciliationLog, Withdrawal


SEVERITY_BY_ISSUE = {
    "amount_mismatch": "high",
    "recipient_mismatch": "critical",
    "status_mismatch": "critical",
    "provider_fetch_error": "high",
}


def _severity(issue: str) -> str:
    return SEVERITY_BY_ISSUE.get(issue, "medium")


def _local_vs_provider_status(local_status: str, provider_status: str) -> bool:
    normalized = (provider_status or "").lower().strip()
    if local_status == "complete":
        return normalized == "success"
    if local_status == "failed":
        return normalized in {"failed", "reversed"}
    if local_status == "processing":
        return normalized in {"pending", "otp", "processing", "queued"}
    return True


def _collect_candidates(run_date: date):
    return (
        Withdrawal.objects.select_related("user")
        .filter(
            Q(batch_date=run_date)
            | Q(strategy=Withdrawal.STRATEGY_REALTIME, processed_at__date=run_date)
        )
        .filter(
            ~Q(paystack_transfer_code="")
            | ~Q(provider_transfer_code="")
            | (Q(provider_transfer_ref__isnull=False) & ~Q(provider_transfer_ref=""))
        )
    )


def run_reconciliation(*, run_date: date, alert_callback=None) -> dict:
    mismatches: list[dict] = []
    checked = 0

    for withdrawal in _collect_candidates(run_date):
        provider = withdrawal.provider or Withdrawal.PROVIDER_PAYSTACK
        try:
            gateway_client = get_payment_client(provider)
            if provider == Withdrawal.PROVIDER_KORAPAY:
                lookup = withdrawal.provider_transfer_ref or withdrawal.provider_transfer_code
                ps = gateway_client.verify_transfer(lookup).get("data", {})
            else:
                lookup = withdrawal.paystack_transfer_code or withdrawal.paystack_transfer_ref
                ps = gateway_client.fetch_transfer(lookup).get("data", {})
            checked += 1
        except Exception as exc:
            mismatches.append(
                {
                    "severity": _severity("provider_fetch_error"),
                    "issue": "provider_fetch_error",
                    "provider": provider,
                    "withdrawal_id": str(withdrawal.id),
                    "user_id": str(withdrawal.user_id),
                    "error": str(exc),
                }
            )
            continue

        if provider == Withdrawal.PROVIDER_KORAPAY:
            provider_amount_kobo = ps.get("amount_kobo")
            if provider_amount_kobo is None:
                provider_amount_kobo = naira_to_kobo(ps.get("amount"))
        else:
            provider_amount_kobo = ps.get("amount")

        if provider_amount_kobo != withdrawal.amount:
            mismatches.append(
                {
                    "severity": _severity("amount_mismatch"),
                    "issue": "amount_mismatch",
                    "provider": provider,
                    "withdrawal_id": str(withdrawal.id),
                    "user_id": str(withdrawal.user_id),
                    "local_amount": withdrawal.amount,
                    "provider_amount": provider_amount_kobo,
                }
            )

        if provider == Withdrawal.PROVIDER_KORAPAY:
            dest = ps.get("destination") or ps.get("bank_account") or {}
            bank_acct = dest.get("bank_account") if isinstance(dest.get("bank_account"), dict) else dest
            ps_account = (bank_acct.get("account_number") or bank_acct.get("account") or "").strip()
            if withdrawal.destination_account_number and ps_account and ps_account != withdrawal.destination_account_number:
                mismatches.append(
                    {
                        "severity": _severity("recipient_mismatch"),
                        "issue": "recipient_mismatch",
                        "provider": provider,
                        "withdrawal_id": str(withdrawal.id),
                        "user_id": str(withdrawal.user_id),
                        "local_recipient": withdrawal.destination_account_number,
                        "provider_recipient": ps_account,
                    }
                )
        else:
            ps_recipient = ps.get("recipient", {}).get("recipient_code", "")
            if ps_recipient != withdrawal.paystack_recipient_code:
                mismatches.append(
                    {
                        "severity": _severity("recipient_mismatch"),
                        "issue": "recipient_mismatch",
                        "provider": provider,
                        "withdrawal_id": str(withdrawal.id),
                        "user_id": str(withdrawal.user_id),
                        "local_recipient": withdrawal.paystack_recipient_code,
                        "paystack_recipient": ps_recipient,
                    }
                )

        ps_status = ps.get("status", "")
        if not _local_vs_provider_status(withdrawal.status, ps_status):
            mismatches.append(
                {
                    "severity": _severity("status_mismatch"),
                    "issue": "status_mismatch",
                    "provider": provider,
                    "withdrawal_id": str(withdrawal.id),
                    "user_id": str(withdrawal.user_id),
                    "local_status": withdrawal.status,
                    "provider_status": ps_status,
                }
            )

    status = "clean" if not mismatches else "mismatches_found"
    log = ReconciliationLog.objects.create(
        run_date=run_date,
        status=status,
        total_checked=checked,
        mismatches=len(mismatches),
        mismatch_details=mismatches,
    )

    summary = {
        "run_date": str(run_date),
        "status": status,
        "checked": checked,
        "mismatches": len(mismatches),
        "log_id": str(log.id),
    }

    if mismatches and alert_callback:
        alert_callback(summary, mismatches)

    return summary
