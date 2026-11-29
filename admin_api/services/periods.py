from dataclasses import dataclass
from datetime import date, datetime, timedelta
from django.utils import timezone
from rest_framework.exceptions import ValidationError


@dataclass(frozen=True)
class PeriodWindow:
    """Normalized time window and bucket granularity for admin statements & analytics."""

    label: str
    start: datetime | None
    end: datetime
    granularity: str  # "hour" | "day" | "month"


_PRESET_DAYS: dict[str, tuple[str, int, str]] = {
    "1w": ("1w", 7, "day"),
    "week": ("1w", 7, "day"),
    "7d": ("1w", 7, "day"),
    "1m": ("1m", 30, "day"),
    "month": ("1m", 30, "day"),
    "30d": ("1m", 30, "day"),
    "6m": ("6m", 180, "month"),
    "6months": ("6m", 180, "month"),
    "180d": ("6m", 180, "month"),
    "1y": ("1y", 365, "month"),
    "year": ("1y", 365, "month"),
    "365d": ("1y", 365, "month"),
}


def _parse_iso_date(raw: str | date, field_name: str) -> date:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    try:
        return date.fromisoformat(str(raw).strip())
    except (TypeError, ValueError):
        raise ValidationError({field_name: "Invalid date format. Expected YYYY-MM-DD."})


def resolve_period(
    period: str | None = "1m",
    from_date: str | date | None = None,
    to_date: str | date | None = None,
) -> PeriodWindow:
    """
    Resolve bank-statement style presets (daily, 1w, 1m, 6m, 1y, all, custom)
    into a timezone-aware PeriodWindow.
    """
    now = timezone.now()
    normalized = (period or "1m").strip().lower()

    if from_date or to_date or normalized == "custom":
        if not from_date or not to_date:
            raise ValidationError(
                {"period": "Both 'from_date' and 'to_date' are required for custom range."}
            )
        start_d = _parse_iso_date(from_date, "from_date")
        end_d = _parse_iso_date(to_date, "to_date")
        if start_d > end_d:
            raise ValidationError({"from_date": "'from_date' must not be after 'to_date'."})

        tz = timezone.get_current_timezone()
        start = timezone.make_aware(datetime.combine(start_d, datetime.min.time()), tz)
        end = timezone.make_aware(datetime.combine(end_d, datetime.max.time()), tz)
        delta = end - start
        if delta <= timedelta(days=1):
            granularity = "hour"
        elif delta <= timedelta(days=60):
            granularity = "day"
        else:
            granularity = "month"
        return PeriodWindow(label="custom", start=start, end=end, granularity=granularity)

    if normalized in {"daily", "1d", "today"}:
        local_now = timezone.localtime(now)
        start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        return PeriodWindow(label="daily", start=start, end=now, granularity="hour")

    if normalized in _PRESET_DAYS:
        label, days, granularity = _PRESET_DAYS[normalized]
        return PeriodWindow(
            label=label,
            start=now - timedelta(days=days),
            end=now,
            granularity=granularity,
        )

    if normalized == "all":
        return PeriodWindow(label="all", start=None, end=now, granularity="month")

    raise ValidationError(
        {
            "period": (
                "Invalid period. Choose from: daily, 1w, 1m, 6m, 1y, all, custom."
            )
        }
    )
