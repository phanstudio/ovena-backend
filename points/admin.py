from django.contrib import admin

from points.models import (
    MonthlyLeaderboardEntry,
    MonthlyLeaderboardSnapshot,
    PointsEventRule,
    PointsLedgerEntry,
    PointsWithdrawalRequest,
)


@admin.register(PointsLedgerEntry)
class PointsLedgerEntryAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "event_type", "points", "balance_after", "idempotency_key", "created_at")
    list_filter = ("event_type", "created_at")
    search_fields = ("id", "user__email", "idempotency_key", "proof_object_id")
    readonly_fields = (
        "id",
        "user",
        "event_type",
        "points",
        "balance_after",
        "proof_content_type",
        "proof_object_id",
        "idempotency_key",
        "notes",
        "created_at",
    )
    ordering = ("-created_at",)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PointsEventRule)
class PointsEventRuleAdmin(admin.ModelAdmin):
    list_display = ("event_type", "points_value", "min_points", "max_points", "is_active", "updated_at")
    list_filter = ("is_active",)
    search_fields = ("event_type", "description")


@admin.register(PointsWithdrawalRequest)
class PointsWithdrawalRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "points_requested", "status", "requested_at", "resolved_at")
    list_filter = ("status", "requested_at")
    search_fields = ("id", "user__email")
    readonly_fields = ("id", "ledger_entry", "requested_at")
    ordering = ("-requested_at",)


@admin.register(MonthlyLeaderboardSnapshot)
class MonthlyLeaderboardSnapshotAdmin(admin.ModelAdmin):
    list_display = ("period_start", "period_end", "finalized_at")
    readonly_fields = ("finalized_at",)
    ordering = ("-period_start",)


@admin.register(MonthlyLeaderboardEntry)
class MonthlyLeaderboardEntryAdmin(admin.ModelAdmin):
    list_display = ("snapshot", "rank", "user", "points")
    list_filter = ("snapshot",)
    search_fields = ("user__email",)
    ordering = ("snapshot", "rank")
