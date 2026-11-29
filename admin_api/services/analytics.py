import csv
from collections import defaultdict
from decimal import Decimal

from django.db.models import Avg, Count, Max, Q, Sum
from django.db.models.functions import Coalesce, TruncDay, TruncHour, TruncMonth
from django.http import HttpResponse

from accounts.models import Business, CustomerProfile, DriverProfile
from menu.models import Order, OrderItem, OrderStatus
from payments.models import LedgerEntry, Sale

from .periods import PeriodWindow

KOBO_DIVISOR = Decimal("100")

PENDING_ORDER_STATUSES = [
    OrderStatus.PENDING,
    OrderStatus.PAYMENT_PENDING,
    OrderStatus.AWAITING_PAYMENT_METHOD,
]

IN_PROGRESS_ORDER_STATUSES = [
    OrderStatus.CONFIRMED,
    OrderStatus.PREPARING,
    OrderStatus.READY,
    OrderStatus.DRIVER_ASSIGNED,
    OrderStatus.PICKED_UP,
    OrderStatus.ON_THE_WAY,
]

REVENUE_ELIGIBLE_STATUSES = [
    OrderStatus.DELIVERED,
    OrderStatus.CONFIRMED,
    OrderStatus.PREPARING,
    OrderStatus.READY,
    OrderStatus.DRIVER_ASSIGNED,
    OrderStatus.PICKED_UP,
    OrderStatus.ON_THE_WAY,
]


def _apply_window(queryset, window: PeriodWindow, field: str = "created_at"):
    filters = {f"{field}__lte": window.end}
    if window.start is not None:
        filters[f"{field}__gte"] = window.start
    return queryset.filter(**filters)


def _window_meta(window: PeriodWindow) -> dict:
    return {
        "label": window.label,
        "start": window.start.isoformat() if window.start else None,
        "end": window.end.isoformat(),
        "granularity": window.granularity,
    }


def _trunc_fn(granularity: str):
    if granularity == "hour":
        return TruncHour
    if granularity == "month":
        return TruncMonth
    return TruncDay


def _round_decimal(value: Decimal | None, places: int = 2) -> Decimal:
    val = value if value is not None else Decimal("0")
    return round(Decimal(val), places)


def _kobo_to_ngn(kobo_amount) -> Decimal:
    return _round_decimal(Decimal(kobo_amount or 0) / KOBO_DIVISOR)


def _filtered_orders_queryset(
    window: PeriodWindow,
    branch_id: int | None = None,
    business_id: int | None = None,
):
    qs = _apply_window(Order.objects.all(), window, "created_at")
    if branch_id:
        qs = qs.filter(branch_id=branch_id)
    if business_id:
        qs = qs.filter(branch__business_id=business_id)
    return qs


def get_sales_and_order_statement(
    window: PeriodWindow,
    branch_id: int | None = None,
    business_id: int | None = None,
) -> dict:
    """
    Bank-statement style sales & order analysis over the requested window.
    Includes aggregate financial totals and time-bucketed breakdown rows.
    """
    orders_qs = _filtered_orders_queryset(window, branch_id=branch_id, business_id=business_id)

    order_agg = orders_qs.aggregate(
        total_orders=Count("id", distinct=True),
        delivered_orders=Count("id", filter=Q(status=OrderStatus.DELIVERED), distinct=True),
        cancelled_orders=Count("id", filter=Q(status=OrderStatus.CANCELLED), distinct=True),
        pending_orders=Count("id", filter=Q(status__in=PENDING_ORDER_STATUSES), distinct=True),
        failed_orders=Count(
            "id",
            filter=Q(status=OrderStatus.PAYMENT_INITIALIZATION_FAILED)
            | Q(events__event_type="driver_matching_failed"),
            distinct=True,
        ),
        gross_revenue_ngn=Sum("grand_total", filter=Q(status__in=REVENUE_ELIGIBLE_STATUSES)),
        delivered_revenue_ngn=Sum("grand_total", filter=Q(status=OrderStatus.DELIVERED)),
        items_subtotal_ngn=Sum("items_total", filter=Q(status=OrderStatus.DELIVERED)),
        discount_total_ngn=Sum("discount_total", filter=Q(status=OrderStatus.DELIVERED)),
        delivery_fees_ngn=Sum("delivery_price", filter=Q(status=OrderStatus.DELIVERED)),
        avg_order_value_ngn=Avg("grand_total", filter=Q(status=OrderStatus.DELIVERED)),
    )

    # Platform commissions from delivered orders (items_total * ovena_commission / 100)
    commission_total = Decimal("0")
    for row in orders_qs.filter(status=OrderStatus.DELIVERED).values("items_total", "ovena_commission"):
        items_total = row["items_total"] or Decimal("0")
        rate = row["ovena_commission"] or Decimal("0")
        commission_total += items_total * (rate / Decimal("100"))

    sales_qs = _apply_window(Sale.objects.all(), window, "created_at")
    if branch_id:
        sales_qs = sales_qs.filter(order__branch_id=branch_id)
    if business_id:
        sales_qs = sales_qs.filter(order__branch__business_id=business_id)

    sales_agg = sales_qs.aggregate(
        completed_kobo=Sum("total_amount", filter=Q(status="completed")),
        refunded_kobo=Sum("total_amount", filter=Q(status="refunded")),
    )

    trunc = _trunc_fn(window.granularity)
    breakdown_qs = (
        orders_qs.annotate(bucket=trunc("created_at"))
        .values("bucket")
        .annotate(
            orders_count=Count("id"),
            delivered_count=Count("id", filter=Q(status=OrderStatus.DELIVERED)),
            cancelled_count=Count("id", filter=Q(status=OrderStatus.CANCELLED)),
            gross_revenue_ngn=Coalesce(
                Sum("grand_total", filter=Q(status__in=REVENUE_ELIGIBLE_STATUSES)),
                Decimal("0"),
            ),
            delivery_fees_ngn=Coalesce(
                Sum("delivery_price", filter=Q(status=OrderStatus.DELIVERED)),
                Decimal("0"),
            ),
            discount_total_ngn=Coalesce(
                Sum("discount_total", filter=Q(status=OrderStatus.DELIVERED)),
                Decimal("0"),
            ),
        )
        .order_by("bucket")
    )

    breakdown = [
        {
            "period_start": row["bucket"].isoformat() if row["bucket"] else None,
            "orders_count": row["orders_count"],
            "delivered_count": row["delivered_count"],
            "cancelled_count": row["cancelled_count"],
            "gross_revenue_ngn": _round_decimal(row["gross_revenue_ngn"]),
            "delivery_fees_ngn": _round_decimal(row["delivery_fees_ngn"]),
            "discount_total_ngn": _round_decimal(row["discount_total_ngn"]),
        }
        for row in breakdown_qs
    ]

    return {
        "period": _window_meta(window),
        "summary": {
            "total_orders": order_agg["total_orders"] or 0,
            "delivered_orders": order_agg["delivered_orders"] or 0,
            "cancelled_orders": order_agg["cancelled_orders"] or 0,
            "failed_orders": order_agg["failed_orders"] or 0,
            "pending_orders": order_agg["pending_orders"] or 0,
            "gross_revenue_ngn": _round_decimal(order_agg["gross_revenue_ngn"]),
            "delivered_revenue_ngn": _round_decimal(order_agg["delivered_revenue_ngn"]),
            "items_subtotal_ngn": _round_decimal(order_agg["items_subtotal_ngn"]),
            "discount_total_ngn": _round_decimal(order_agg["discount_total_ngn"]),
            "delivery_fees_ngn": _round_decimal(order_agg["delivery_fees_ngn"]),
            "platform_commission_ngn": _round_decimal(commission_total),
            "average_order_value_ngn": _round_decimal(order_agg["avg_order_value_ngn"]),
            "completed_sales_ngn": _kobo_to_ngn(sales_agg["completed_kobo"]),
            "refunded_sales_ngn": _kobo_to_ngn(sales_agg["refunded_kobo"]),
        },
        "breakdown": breakdown,
    }


def get_sales_statement_entries_queryset(
    window: PeriodWindow,
    branch_id: int | None = None,
    business_id: int | None = None,
    status_filter: str | None = None,
):
    """Ordered queryset of orders for paginated bank-statement lines or CSV export."""
    qs = (
        _filtered_orders_queryset(window, branch_id=branch_id, business_id=business_id)
        .select_related("orderer__user", "branch__business", "driver__user", "sale")
        .order_by("-created_at")
    )
    if status_filter:
        qs = qs.filter(status=status_filter)
    return qs


def export_sales_statement_csv(queryset, window: PeriodWindow) -> HttpResponse:
    """Render a downloadable CSV bank-statement of orders in the requested window."""
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="ovena_sales_statement_{window.label}.csv"'
    )
    writer = csv.writer(response)
    writer.writerow([
        "order_id",
        "order_number",
        "created_at",
        "delivered_at",
        "status",
        "business_name",
        "branch_name",
        "customer_name",
        "driver_name",
        "subtotal_ngn",
        "discount_total_ngn",
        "delivery_price_ngn",
        "grand_total_ngn",
        "sale_reference",
        "sale_status",
    ])
    for order in queryset.iterator(chunk_size=500):
        delivered_at = order.delivered_at or order.delivery_verified_at
        business_name = order.branch.business.business_name if order.branch and order.branch.business else ""
        branch_name = order.branch.name if order.branch else ""
        customer_name = order.orderer.name if order.orderer and order.orderer.name else ""
        driver_name = order.driver.full_name if order.driver else ""
        sale_ref = order.sale.reference if order.sale else ""
        sale_status = order.sale.status if order.sale else ""
        writer.writerow([
            order.id,
            order.order_number,
            order.created_at.isoformat() if order.created_at else "",
            delivered_at.isoformat() if delivered_at else "",
            order.status,
            business_name,
            branch_name,
            customer_name,
            driver_name,
            str(order.subtotal),
            str(order.discount_total),
            str(order.delivery_price),
            str(order.grand_total),
            sale_ref,
            sale_status,
        ])
    return response


def get_most_ordered_food(
    window: PeriodWindow,
    branch_id: int | None = None,
    business_id: int | None = None,
) -> list[dict]:
    """Aggregate most ordered menu items across delivered orders."""
    items_qs = _apply_window(
        OrderItem.objects.filter(order__status=OrderStatus.DELIVERED),
        window,
        "order__created_at",
    )
    if branch_id:
        items_qs = items_qs.filter(order__branch_id=branch_id)
    if business_id:
        items_qs = items_qs.filter(order__branch__business_id=business_id)

    aggregated = (
        items_qs.values(
            "menu_item_id",
            "menu_item__custom_name",
            "menu_item__base_item__name",
            "menu_item__price",
            "menu_item__image",
            "menu_item__base_item__image",
            "menu_item__category__name",
            "menu_item__category__menu__business_id",
            "menu_item__category__menu__business__business_name",
        )
        .annotate(
            total_quantity_ordered=Coalesce(Sum("quantity"), 0),
            order_count=Count("order_id", distinct=True),
            total_revenue_ngn=Coalesce(Sum("line_total"), Decimal("0")),
        )
        .order_by("-total_quantity_ordered", "-total_revenue_ngn")
    )

    return [
        {
            "menu_item_id": row["menu_item_id"],
            "name": row["menu_item__custom_name"] or row["menu_item__base_item__name"],
            "business_id": row["menu_item__category__menu__business_id"],
            "business_name": row["menu_item__category__menu__business__business_name"],
            "category_name": row["menu_item__category__name"],
            "image": row["menu_item__image"] or row["menu_item__base_item__image"],
            "unit_price_ngn": _round_decimal(row["menu_item__price"]),
            "total_quantity_ordered": row["total_quantity_ordered"],
            "order_count": row["order_count"],
            "total_revenue_ngn": _round_decimal(row["total_revenue_ngn"]),
        }
        for row in aggregated
    ]


def _average_seconds(pairs: list[tuple]) -> tuple[float, float, int]:
    """Compute (avg_seconds, avg_minutes, sample_size) from (start, end) datetime pairs."""
    durations = [
        (end - start).total_seconds()
        for start, end in pairs
        if start is not None and end is not None and end >= start
    ]
    if not durations:
        return 0.0, 0.0, 0
    avg_sec = sum(durations) / len(durations)
    return round(avg_sec, 2), round(avg_sec / 60.0, 2), len(durations)


def get_operational_health(window: PeriodWindow) -> dict:
    """
    Numeric operational health metrics only (no order lists):
    average delivery/fulfillment times and cancelled/failed/pending order counts.
    """
    orders_qs = _apply_window(Order.objects.all(), window, "created_at")

    counts = orders_qs.aggregate(
        delivered_orders_count=Count("id", filter=Q(status=OrderStatus.DELIVERED), distinct=True),
        cancelled_orders_count=Count("id", filter=Q(status=OrderStatus.CANCELLED), distinct=True),
        failed_orders_count=Count(
            "id",
            filter=Q(status=OrderStatus.PAYMENT_INITIALIZATION_FAILED)
            | Q(events__event_type="driver_matching_failed"),
            distinct=True,
        ),
        pending_orders_count=Count("id", filter=Q(status__in=PENDING_ORDER_STATUSES), distinct=True),
        in_progress_orders_count=Count("id", filter=Q(status__in=IN_PROGRESS_ORDER_STATUSES), distinct=True),
    )

    delivered_rows = list(
        orders_qs.filter(status=OrderStatus.DELIVERED).values(
            "created_at", "assigned_at", "picked_up_at", "delivered_at", "delivery_verified_at"
        )
    )

    delivery_pairs = [
        (
            row["assigned_at"] or row["picked_up_at"],
            row["delivered_at"] or row["delivery_verified_at"],
        )
        for row in delivered_rows
    ]
    fulfillment_pairs = [
        (
            row["created_at"],
            row["delivered_at"] or row["delivery_verified_at"],
        )
        for row in delivered_rows
    ]

    avg_del_sec, avg_del_min, del_samples = _average_seconds(delivery_pairs)
    avg_ful_sec, avg_ful_min, ful_samples = _average_seconds(fulfillment_pairs)

    return {
        "period": _window_meta(window),
        "average_delivery_time_minutes": avg_del_min,
        "average_delivery_time_seconds": avg_del_sec,
        "delivery_time_sample_size": del_samples,
        "average_fulfillment_time_minutes": avg_ful_min,
        "average_fulfillment_time_seconds": avg_ful_sec,
        "fulfillment_time_sample_size": ful_samples,
        "delivered_orders_count": counts["delivered_orders_count"] or 0,
        "cancelled_orders_count": counts["cancelled_orders_count"] or 0,
        "failed_orders_count": counts["failed_orders_count"] or 0,
        "pending_orders_count": counts["pending_orders_count"] or 0,
        "in_progress_orders_count": counts["in_progress_orders_count"] or 0,
    }


def get_top_riders(window: PeriodWindow, sort_by: str = "deliveries") -> list[dict]:
    """Rank riders by completed deliveries, earnings, or rating within the window."""
    delivered_qs = _apply_window(
        Order.objects.filter(status=OrderStatus.DELIVERED, driver__isnull=False),
        window,
        "created_at",
    )

    order_stats = (
        delivered_qs.values("driver_id")
        .annotate(completed_deliveries=Count("id"))
    )
    deliveries_by_driver = {row["driver_id"]: row["completed_deliveries"] for row in order_stats}
    if not deliveries_by_driver:
        return []

    drivers = (
        DriverProfile.objects.filter(id__in=deliveries_by_driver.keys())
        .select_related("user")
    )
    driver_by_id = {d.id: d for d in drivers}
    user_ids = [d.user_id for d in drivers]

    # Per-driver delivery duration samples
    duration_map: dict[int, list[tuple]] = defaultdict(list)
    for row in delivered_qs.values(
        "driver_id", "assigned_at", "picked_up_at", "delivered_at", "delivery_verified_at"
    ):
        duration_map[row["driver_id"]].append((
            row["assigned_at"] or row["picked_up_at"],
            row["delivered_at"] or row["delivery_verified_at"],
        ))

    # Driver earnings from LedgerEntry (in kobo)
    ledger_qs = _apply_window(
        LedgerEntry.objects.filter(user_id__in=user_ids, role="driver", type="credit"),
        window,
        "created_at",
    )
    earnings_by_user = {
        row["user_id"]: row["total_kobo"] or 0
        for row in ledger_qs.values("user_id").annotate(total_kobo=Sum("amount"))
    }

    rows = []
    for driver_id, completed_deliveries in deliveries_by_driver.items():
        driver = driver_by_id.get(driver_id)
        if not driver:
            continue
        _, avg_del_min, _ = _average_seconds(duration_map.get(driver_id, []))
        rows.append({
            "driver_id": driver.id,
            "user_id": driver.user_id,
            "name": driver.full_name,
            "phone_number": str(driver.user.phone_number) if driver.user.phone_number else None,
            "email": driver.user.email,
            "vehicle_type": driver.vehicle_type,
            "completed_deliveries": completed_deliveries,
            "total_earnings_ngn": _kobo_to_ngn(earnings_by_user.get(driver.user_id, 0)),
            "avg_rating": round(float(driver.avg_rating or 0.0), 2),
            "rating_count": driver.rating_count,
            "average_delivery_time_minutes": avg_del_min,
        })

    sort_key = (sort_by or "deliveries").strip().lower()
    if sort_key == "earnings":
        rows.sort(key=lambda r: (r["total_earnings_ngn"], r["completed_deliveries"]), reverse=True)
    elif sort_key == "rating":
        rows.sort(key=lambda r: (r["avg_rating"], r["rating_count"], r["completed_deliveries"]), reverse=True)
    else:
        rows.sort(key=lambda r: (r["completed_deliveries"], r["total_earnings_ngn"]), reverse=True)

    for idx, row in enumerate(rows, start=1):
        row["rank"] = idx
    return rows


def get_top_customers(window: PeriodWindow, sort_by: str = "spend") -> list[dict]:
    """Rank customers by total spend or delivered order count within the window."""
    delivered_qs = _apply_window(
        Order.objects.filter(status=OrderStatus.DELIVERED),
        window,
        "created_at",
    )

    stats = list(
        delivered_qs.values("orderer_id")
        .annotate(
            total_orders=Count("id"),
            total_spent_ngn=Coalesce(Sum("grand_total"), Decimal("0")),
            avg_order_value_ngn=Coalesce(Avg("grand_total"), Decimal("0")),
            last_order_at=Max("created_at"),
        )
    )
    if not stats:
        return []

    customers = (
        CustomerProfile.objects.filter(id__in=[s["orderer_id"] for s in stats])
        .select_related("user")
    )
    customer_by_id = {c.id: c for c in customers}

    rows = []
    for stat in stats:
        customer = customer_by_id.get(stat["orderer_id"])
        if not customer:
            continue
        rows.append({
            "customer_id": customer.id,
            "user_id": customer.user_id,
            "name": customer.name or "",
            "email": customer.user.email,
            "phone_number": str(customer.user.phone_number) if customer.user.phone_number else None,
            "total_orders": stat["total_orders"],
            "total_spent_ngn": _round_decimal(stat["total_spent_ngn"]),
            "average_order_value_ngn": _round_decimal(stat["avg_order_value_ngn"]),
            "last_order_at": stat["last_order_at"].isoformat() if stat["last_order_at"] else None,
        })

    sort_key = (sort_by or "spend").strip().lower()
    if sort_key == "orders":
        rows.sort(key=lambda r: (r["total_orders"], r["total_spent_ngn"]), reverse=True)
    else:
        rows.sort(key=lambda r: (r["total_spent_ngn"], r["total_orders"]), reverse=True)

    for idx, row in enumerate(rows, start=1):
        row["rank"] = idx
    return rows


def get_top_businesses(window: PeriodWindow, sort_by: str = "revenue") -> list[dict]:
    """Rank businesses by delivered order revenue, order volume, or rating within the window."""
    delivered_qs = _apply_window(
        Order.objects.filter(status=OrderStatus.DELIVERED, branch__business__isnull=False),
        window,
        "created_at",
    )

    stats = list(
        delivered_qs.values("branch__business_id")
        .annotate(
            total_orders=Count("id"),
            total_revenue_ngn=Coalesce(Sum("grand_total"), Decimal("0")),
            items_revenue_ngn=Coalesce(Sum("items_total"), Decimal("0")),
        )
    )
    if not stats:
        return []

    business_ids = [s["branch__business_id"] for s in stats]

    # Compute commission per business
    commission_by_business: dict[int, Decimal] = defaultdict(Decimal)
    for row in delivered_qs.values("branch__business_id", "items_total", "ovena_commission"):
        items_total = row["items_total"] or Decimal("0")
        rate = row["ovena_commission"] or Decimal("0")
        commission_by_business[row["branch__business_id"]] += items_total * (rate / Decimal("100"))

    businesses = Business.objects.filter(id__in=business_ids).annotate(
        branches_count=Count("branches", distinct=True)
    )
    business_by_id = {b.id: b for b in businesses}

    rows = []
    for stat in stats:
        biz_id = stat["branch__business_id"]
        biz = business_by_id.get(biz_id)
        if not biz:
            continue
        rows.append({
            "business_id": biz.id,
            "business_name": biz.business_name,
            "business_type": biz.business_type,
            "branches_count": biz.branches_count,
            "total_orders": stat["total_orders"],
            "total_revenue_ngn": _round_decimal(stat["total_revenue_ngn"]),
            "items_revenue_ngn": _round_decimal(stat["items_revenue_ngn"]),
            "platform_commission_ngn": _round_decimal(commission_by_business.get(biz_id, Decimal("0"))),
            "avg_rating": round(float(biz.avg_rating or 0.0), 2),
            "rating_count": biz.rating_count,
        })

    sort_key = (sort_by or "revenue").strip().lower()
    if sort_key == "orders":
        rows.sort(key=lambda r: (r["total_orders"], r["total_revenue_ngn"]), reverse=True)
    elif sort_key == "rating":
        rows.sort(key=lambda r: (r["avg_rating"], r["rating_count"], r["total_revenue_ngn"]), reverse=True)
    else:
        rows.sort(key=lambda r: (r["total_revenue_ngn"], r["total_orders"]), reverse=True)

    for idx, row in enumerate(rows, start=1):
        row["rank"] = idx
    return rows
