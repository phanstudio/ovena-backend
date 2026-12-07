from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import resolve, reverse
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models import Branch, Business, BusinessAdmin, CustomerProfile, DriverProfile
from admin_api.models import AppAdmin
from menu.models import Order, OrderStatus
from payments.models import Sale
from payments.services.sale_service import process_refund
from points import leaderboard_service, service
from points.models import (
    MonthlyLeaderboardSnapshot,
    PointsEventRule,
    PointsLedgerEntry,
    PointsWithdrawalRequest,
)
from points.tasks import (
    award_order_milestone_scratch_card_task,
    award_order_rated_task,
    award_order_streak_task,
    award_referred_first_order_task,
    trigger_order_completion_points,
)
from points.views import (
    AdminLeaderboardCurrentView,
    AdminPointsBalanceListView,
    AdminPointsWithdrawalRequestResolveView,
    CustomerMyPointsBalanceView,
    CustomerPointsWithdrawalRequestCreateView,
)
from referrals.constants import FRAUD_STATUS_CLEAN
from referrals.models import ProfileReferral

User = get_user_model()


class PointsLedgerAndRulesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="ledger@example.com")
        self.other = User.objects.create_user(email="other@example.com")

    def test_ledger_immutability_single_and_queryset(self):
        entry = service.award_referral_success(
            referrer=self.user,
            referred_user=self.other,
            idempotency_key="ref:1",
        )
        with self.assertRaises(ValidationError):
            entry.points = 999
            entry.save()

        with self.assertRaises(ValidationError):
            entry.delete()

        with self.assertRaises(ValidationError):
            PointsLedgerEntry.objects.filter(pk=entry.pk).update(points=999)

        with self.assertRaises(ValidationError):
            PointsLedgerEntry.objects.filter(pk=entry.pk).delete()

    def test_disabled_event_rule_does_not_fallback_to_defaults(self):
        PointsEventRule.objects.create(
            event_type=PointsLedgerEntry.EVENT_REFERRAL_SUCCESS,
            points_value=200,
            is_active=False,
        )
        entry = service.award_referral_success(
            referrer=self.user,
            referred_user=self.other,
            idempotency_key="ref:disabled",
        )
        self.assertIsNone(entry)
        self.assertEqual(service.get_points_balance(self.user), 0)

    def test_rule_clean_rejects_flat_and_range_together(self):
        rule = PointsEventRule(
            event_type=PointsLedgerEntry.EVENT_ORDER_MILESTONE_5,
            points_value=100,
            min_points=50,
            max_points=500,
        )
        with self.assertRaises(ValidationError):
            rule.clean()

    def test_streak_and_milestone_reject_zero_and_negative(self):
        biz_user = User.objects.create_user(email="biz0@example.com")
        sale = Sale.objects.create(
            reference="PTS_TEST_0",
            payer=self.user,
            business_owner=biz_user,
            total_amount=100000,
            status="in_escrow",
            payment_source=Sale.SOURCE_POINTS,
        )
        self.assertIsNone(
            service.award_order_streak(
                user=self.user, sale=sale, streak_count=0, idempotency_key="streak:0"
            )
        )
        self.assertIsNone(
            service.award_order_streak(
                user=self.user, sale=sale, streak_count=-5, idempotency_key="streak:-5"
            )
        )
        with self.assertRaises(ValueError):
            service.award_order_milestone_scratch_card(
                user=self.user,
                sale=sale,
                order_number=0,
                scratched_points=100,
                idempotency_key="mile:0",
            )


class PointsWithdrawalSecurityAndLifecycleTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(email="withdraw_a@example.com")
        self.user_b = User.objects.create_user(email="withdraw_b@example.com")
        self.admin = User.objects.create_superuser(email="admin_w@example.com", password="Password123!")
        CustomerProfile.objects.create(user=self.user_a, name="Alice")
        CustomerProfile.objects.create(user=self.user_b, name="Bob")
        self.earn_entry = service._award_points(
            user=self.user_a,
            event_type=PointsLedgerEntry.EVENT_REFERRAL_SUCCESS,
            points=2000,
            proof=self.user_b,
            idempotency_key="earn-key-1",
        )

    def test_withdrawal_idempotency_key_cannot_collide_with_earning_key(self):
        """C1: Supplying an existing earning idempotency_key must still debit points."""
        w = service.create_points_withdrawal_request(
            user=self.user_a,
            points_requested=1000,
            idempotency_key="earn-key-1",
        )
        self.assertEqual(w.points_requested, 1000)
        self.assertEqual(service.get_points_balance(self.user_a), 1000)
        self.assertNotEqual(w.ledger_entry_id, self.earn_entry.id)
        self.assertEqual(w.ledger_entry.event_type, PointsLedgerEntry.EVENT_REDEMPTION)

    def test_same_raw_key_for_two_users_does_not_collide(self):
        service._award_points(
            user=self.user_b,
            event_type=PointsLedgerEntry.EVENT_REFERRAL_SUCCESS,
            points=1500,
            proof=self.user_a,
            idempotency_key="earn-b-1",
        )
        wa = service.create_points_withdrawal_request(
            user=self.user_a, points_requested=1000, idempotency_key="same-client-key"
        )
        wb = service.create_points_withdrawal_request(
            user=self.user_b, points_requested=1000, idempotency_key="same-client-key"
        )
        self.assertNotEqual(wa.id, wb.id)
        self.assertEqual(service.get_points_balance(self.user_a), 1000)
        self.assertEqual(service.get_points_balance(self.user_b), 500)

    def test_resolve_url_matches_ulid_and_rejection_refunds_points(self):
        """C4 & C5: ULID route resolves and rejecting refunds held points atomically."""
        w = service.create_points_withdrawal_request(
            user=self.user_a, points_requested=1000, idempotency_key="req-1"
        )
        self.assertEqual(service.get_points_balance(self.user_a), 1000)

        url = reverse("points_admin:withdrawal-resolve", kwargs={"pk": w.id})
        match = resolve(url)
        self.assertEqual(match.kwargs["pk"], w.id)

        resolved = service.resolve_points_withdrawal_request(
            withdrawal_id=w.id, new_status="rejected"
        )
        self.assertEqual(resolved.status, "rejected")
        self.assertIsNotNone(resolved.resolved_at)
        self.assertEqual(service.get_points_balance(self.user_a), 2000)

        # Rejected is terminal: cannot transition to approved or paid
        with self.assertRaises(ValueError):
            service.resolve_points_withdrawal_request(withdrawal_id=w.id, new_status="approved")
        with self.assertRaises(ValueError):
            service.resolve_points_withdrawal_request(withdrawal_id=w.id, new_status="paid")


class PointsOrderPaymentAndRefundTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="buyer@example.com")
        self.customer = CustomerProfile.objects.create(user=self.user, name="Buyer One")
        self.referrer = User.objects.create_user(email="referrer@example.com")
        self.biz_user = User.objects.create_user(email="biz@example.com")
        self.business = Business.objects.create(business_name="Spot")
        BusinessAdmin.objects.create(user=self.biz_user, business=self.business)
        self.branch = Branch.objects.create(business=self.business, name="Main")

        service._award_points(
            user=self.user,
            event_type=PointsLedgerEntry.EVENT_REFERRAL_SUCCESS,
            points=1000,
            proof=self.referrer,
            idempotency_key="seed:buyer",
        )

    def test_under_500_ngn_order_refund_returns_exact_debited_points(self):
        """C3: Order under 500 NGN paid with 300 pts refunds exactly 300 pts, not 500."""
        order = Order.objects.create(
            orderer=self.customer,
            branch=self.branch,
            subtotal=Decimal("250.00"),
            delivery_price=Decimal("50.00"),
            grand_total=Decimal("300.00"),
            status=OrderStatus.PAYMENT_PENDING,
        )
        service.pay_order_with_points(self.customer, order)
        self.assertEqual(service.get_points_balance(self.user), 700)

        sale = Sale.objects.get(id=order.sale_id)
        self.assertEqual(sale.total_amount, 30000)

        process_refund(sale.id, reason="customer_cancelled")
        self.assertEqual(service.get_points_balance(self.user), 1000)

    def test_referred_first_order_task_and_refund_reversal(self):
        """C6 & H2: Referred first-order task awards points and refund reverses them + conversion."""
        referral = ProfileReferral.objects.create(
            referrer_user=self.referrer,
            referee_user=self.user,
            fraud_status=FRAUD_STATUS_CLEAN,
            converted_at=timezone.now(),
        )
        order = Order.objects.create(
            orderer=self.customer,
            branch=self.branch,
            subtotal=Decimal("600.00"),
            delivery_price=Decimal("100.00"),
            grand_total=Decimal("700.00"),
            status=OrderStatus.PAYMENT_PENDING,
        )
        service.pay_order_with_points(self.customer, order)

        # Run task synchronously with User ID
        award_referred_first_order_task(
            referred_id=str(self.user.id),
            sale_id=str(order.sale_id),
            idempotency_key=f"referred-order:{order.id}:{self.user.id}",
        )
        self.assertEqual(service.get_points_balance(self.referrer), 1000)

        # Refunding the sale reverses the referrer's points and clears converted_at
        process_refund(order.sale_id, reason="order_dispute")
        self.assertEqual(service.get_points_balance(self.referrer), 0)
        referral.refresh_from_db()
        self.assertIsNone(referral.converted_at)

    def test_order_completion_triggers_streak_and_milestone_tasks(self):
        """M1: Completing 5th consecutive delivered order schedules streak & milestone tasks."""
        orders = []
        for idx in range(5):
            sale = Sale.objects.create(
                reference=f"PTS_STR_{idx}",
                payer=self.user,
                business_owner=self.biz_user,
                total_amount=50000,
                status="completed",
                payment_source=Sale.SOURCE_POINTS,
            )
            order = Order.objects.create(
                orderer=self.customer,
                branch=self.branch,
                subtotal=Decimal("400.00"),
                delivery_price=Decimal("100.00"),
                grand_total=Decimal("500.00"),
                status=OrderStatus.DELIVERED,
                sale=sale,
            )
            orders.append(order)

        with (
            patch.object(award_order_streak_task, "delay") as mock_streak,
            patch.object(award_order_milestone_scratch_card_task, "delay") as mock_milestone,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                trigger_order_completion_points(orders[-1])

            mock_streak.assert_called_once()
            mock_milestone.assert_called_once()


class PointsLeaderboardAndBalancesTests(TestCase):
    def setUp(self):
        self.u1 = User.objects.create_user(email="c1@example.com")
        self.u2 = User.objects.create_user(email="d1@example.com")
        self.admin = User.objects.create_superuser(email="admin_lb@example.com", password="Password123!")
        AppAdmin.objects.create(user=self.admin)
        CustomerProfile.objects.create(user=self.u1, name="Customer One")
        DriverProfile.objects.create(user=self.u2, first_name="Driver", last_name="Two")

        service._award_points(
            user=self.u1,
            event_type=PointsLedgerEntry.EVENT_REFERRAL_SUCCESS,
            points=1000,
            proof=self.u2,
            idempotency_key="lb:c1:earn",
        )
        # Spending 900 pts should NOT reduce monthly earned leaderboard score
        service._award_points(
            user=self.u1,
            event_type=PointsLedgerEntry.EVENT_ORDER_PAYMENT,
            points=-900,
            proof=None,
            idempotency_key="lb:c1:spend",
        )
        service._award_points(
            user=self.u2,
            event_type=PointsLedgerEntry.EVENT_REFERRAL_SUCCESS,
            points=500,
            proof=self.u1,
            idempotency_key="lb:d1:earn",
        )

    def test_earned_only_leaderboard_and_user_types(self):
        """H3 & H4: Spending does not reduce leaderboard; driver/all user_types work."""
        cust_board = leaderboard_service.get_live_leaderboard(use_cache=False, user_type="customer")
        self.assertEqual(len(cust_board), 1)
        self.assertEqual(cust_board[0]["points"], 1000)
        self.assertEqual(cust_board[0]["name"], "Customer One")
        self.assertEqual(cust_board[0]["user_type"], "customer")

        driver_board = leaderboard_service.get_live_leaderboard(use_cache=False, user_type="driver")
        self.assertEqual(len(driver_board), 1)
        self.assertEqual(driver_board[0]["points"], 500)
        self.assertEqual(driver_board[0]["name"], "Driver Two")

        all_board = leaderboard_service.get_live_leaderboard(use_cache=False, user_type="all")
        self.assertEqual(len(all_board), 2)

        with self.assertRaises(ValueError):
            leaderboard_service.get_live_leaderboard(use_cache=False, user_type="invalid")

    def test_cannot_finalize_current_or_future_month(self):
        with self.assertRaises(ValueError):
            leaderboard_service.finalize_leaderboard_for_period(leaderboard_service.current_period())

    def test_balance_and_leaderboard_views_handle_display_names_and_bad_params(self):
        """C8 & H5: Balance view does not FieldError on User.name; bad limit/user_type returns 400."""
        factory = APIRequestFactory()

        req = factory.get("/points/balances/")
        force_authenticate(req, user=self.admin)
        resp = AdminPointsBalanceListView.as_view()(req)
        self.assertEqual(resp.status_code, 200)

        req_bad_limit = factory.get("/points/leaderboard/?limit=notanint")
        force_authenticate(req_bad_limit, user=self.admin)
        resp_bad = AdminLeaderboardCurrentView.as_view()(req_bad_limit)
        self.assertEqual(resp_bad.status_code, 400)

        req_bad_type = factory.get("/points/leaderboard/?user_type=unknown")
        force_authenticate(req_bad_type, user=self.admin)
        resp_bad_type = AdminLeaderboardCurrentView.as_view()(req_bad_type)
        self.assertEqual(resp_bad_type.status_code, 400)
