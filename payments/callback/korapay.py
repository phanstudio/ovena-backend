from django.shortcuts import redirect

from payments.integrations.client import get_payment_client


def korapay_callback(request):
    reference = request.GET.get("reference")

    if not reference:
        return redirect("/payment-error/")

    try:
        korapay_client = get_payment_client("korapay")
        data = korapay_client.verify_transaction(reference)
    except Exception:
        return redirect("/payment-processing/")

    payment_status = ((data.get("data") or {}).get("status") or "").lower().strip()

    if payment_status == "success":
        return redirect("/payment-success/")

    if payment_status == "failed":
        return redirect("/payment-failed/")

    return redirect("/payment-processing/")
