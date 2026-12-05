from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Branch, Business, CustomerProfile, DriverProfile, User
from admin_api.models import AppAdmin
from authflow.services.delivery import hash_phrase, verify_delivery_phrase
from coupons_discount.models import Coupons, UserCouponWallet
from driver_api.services import performance_metrics
from menu.models import (
    BaseItem,
    Menu,
    MenuCategory,
    MenuItem,
    Order,
    OrderEvent,
    OrderItem,
    OrderStatus,
)
from payments.models import Sale
from payments.services.split_calculator import _create_ledger_entry
from referrals.constants import FRAUD_STATUS_CLEAN, FRAUD_STATUS_FLAGGED, ROLE_CUSTOMER
from referrals.models import ProfileReferral, ReferralPayout


def _login_admin(role=AppAdmin.Role.ADMIN, phone="+2348099990001", email="admin_new@example.com"):
    client = APIClient()
    user = User.objects.create_user(
        email=email,
        phone_number=phone,
        password="securepass123",
        is_staff=True,
    )
    AppAdmin.objects.create(user=user, name="AnalyticsAdmin", role=role)
    resp = client.post(
        "/api/admin/login/",
        {"phone_number": phone, "password": "securepass123"},
        format="json",
    )
    assert resp.status_code == 200
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {resp.data['access']}")
    return client, user


@pytest.fixture
def analytics_seed(monkeypatch):
    monkeypatch.setenv("LEDGER_HASH_SALT", "test-salt")
    now = timezone.now()

    # Businesses & branches
    biz1 = Business.objects.create(business_name="Spice Hub", avg_rating=4.8, rating_count=20)
    biz2 = Business.objects.create(business_name="Burger Barn", avg_rating=4.2, rating_count=10)
    branch1 = Branch.objects.create(business=biz1, name="Mainland")
    branch2 = Branch.objects.create(business=biz2, name="Island")

    # Menu items
    base1 = BaseItem.objects.create(business=biz1, name="Jollof Rice", default_price=Decimal("2500.00"))
    base2 = BaseItem.objects.create(business=biz2, name="Beef Burger", default_price=Decimal("3000.00"))
    menu1 = Menu.objects.create(business=biz1, name="Main")
    menu2 = Menu.objects.create(business=biz2, name="Main")
    cat1 = MenuCategory.objects.create(menu=menu1, name="Rice")
    cat2 = MenuCategory.objects.create(menu=menu2, name="Burgers")
    item1 = MenuItem.objects.create(category=cat1, base_item=base1, custom_name="Party Jollof", price=Decimal("2500.00"))
    item2 = MenuItem.objects.create(category=cat2, base_item=base2, custom_name="Double Burger", price=Decimal("3000.00"))

    # Customers
    c1_user = User.objects.create_user(email="cust1@example.com", phone_number="+2348011000001")
    c2_user = User.objects.create_user(email="cust2@example.com", phone_number="+2348011000002")
    cust1 = CustomerProfile.objects.create(user=c1_user, name="Ada Lovelace")
    cust2 = CustomerProfile.objects.create(user=c2_user, name="Grace Hopper")

    # Drivers
    d1_user = User.objects.create_user(email="rider1@example.com", phone_number="+2348022000001")
    d2_user = User.objects.create_user(email="rider2@example.com", phone_number="+2348022000002")
    driver1 = DriverProfile.objects.create(
        user=d1_user, first_name="Chidi", last_name="Okeke", vehicle_type="bike", vehicle_number="LAG-101", avg_rating=4.9, rating_count=15
    )
    driver2 = DriverProfile.objects.create(
        user=d2_user, first_name="Tunde", last_name="Bakare", vehicle_type="car", vehicle_number="ABJ-202", avg_rating=4.4, rating_count=5
    )

    # Coupons
    active_coupon = Coupons.objects.create(
        code="SAVE500",
        description="500 off",
        coupon_type="itemdiscount",
        scope="global",
        discount_type="amount",
        discount_value=Decimal("500.00"),
        max_uses=10,
        uses_count=3,
        is_reward=False,
        valid_from=now - timedelta(days=10),
        valid_until=now + timedelta(days=10),
        is_active=True,
    )
    reward_coupon = Coupons.objects.create(
        code="WHEELFREE",
        description="Free delivery spin",
        coupon_type="delivery",
        scope="global",
        discount_type="percent",
        discount_value=Decimal("100.00"),
        max_uses=5,
        uses_count=5,
        is_reward=True,
        valid_from=now - timedelta(days=10),
        valid_until=now + timedelta(days=10),
        is_active=True,
    )
    expired_coupon = Coupons.objects.create(
        code="OLD2025",
        description="Old promo",
        coupon_type="delivery",
        scope="business",
        business=biz1,
        discount_type="percent",
        discount_value=Decimal("50.00"),
        max_uses=20,
        uses_count=2,
        is_reward=False,
        valid_from=now - timedelta(days=40),
        valid_until=now - timedelta(days=5),
        is_active=True,
    )
    UserCouponWallet.objects.create(user=c1_user, coupon=reward_coupon, is_used=True, used_at=now - timedelta(days=1))
    UserCouponWallet.objects.create(user=c2_user, coupon=reward_coupon, is_used=False)

    # Delivered orders (within 1w and 6m)
    sale1 = Sale.objects.create(
        reference="SAL-1", payer=c1_user, driver=d1_user, business_owner=c2_user,
        total_amount=550000, status="completed",
    )
    o1 = Order.objects.create(
        orderer=cust1, branch=branch1, driver=driver1, coupons=active_coupon,
        subtotal=Decimal("5000.00"), discount_total=Decimal("500.00"),
        items_total=Decimal("4500.00"), delivery_price=Decimal("1000.00"),
        ovena_commission=Decimal("10.00"), grand_total=Decimal("5500.00"),
        sale=sale1, delivery_secret_hash=hash_phrase("1234"),
        order_number=1001, status=OrderStatus.DELIVERED,
        assigned_at=now - timedelta(minutes=30),
        delivered_at=now - timedelta(minutes=10),
    )
    Order.objects.filter(id=o1.id).update(created_at=now - timedelta(minutes=45))
    OrderItem.objects.create(order=o1, menu_item=item1, quantity=2, price=Decimal("2500.00"), line_total=Decimal("5000.00"))

    sale2 = Sale.objects.create(
        reference="SAL-2", payer=c1_user, driver=d1_user, business_owner=c2_user,
        total_amount=350000, status="completed",
    )
    o2 = Order.objects.create(
        orderer=cust1, branch=branch2, driver=driver1,
        subtotal=Decimal("3000.00"), discount_total=Decimal("0.00"),
        items_total=Decimal("3000.00"), delivery_price=Decimal("500.00"),
        ovena_commission=Decimal("10.00"), grand_total=Decimal("3500.00"),
        sale=sale2, delivery_secret_hash=hash_phrase("1234"),
        order_number=1002, status=OrderStatus.DELIVERED,
        assigned_at=now - timedelta(minutes=45),
        delivered_at=now - timedelta(minutes=15),
    )
    Order.objects.filter(id=o2.id).update(created_at=now - timedelta(minutes=60))
    OrderItem.objects.create(order=o2, menu_item=item2, quantity=1, price=Decimal("3000.00"), line_total=Decimal("3000.00"))

    # Older order (45 days ago -> included in 6m / 1y, excluded from 1m / 1w)
    o_old = Order.objects.create(
        orderer=cust2, branch=branch1, driver=driver2, coupons=active_coupon,
        subtotal=Decimal("2500.00"), discount_total=Decimal("500.00"),
        items_total=Decimal("2000.00"), delivery_price=Decimal("500.00"),
        ovena_commission=Decimal("10.00"), grand_total=Decimal("2500.00"),
        delivery_secret_hash=hash_phrase("1234"),
        order_number=1003, status=OrderStatus.DELIVERED,
        assigned_at=now - timedelta(days=45, minutes=40),
        delivered_at=now - timedelta(days=45),
    )
    Order.objects.filter(id=o_old.id).update(created_at=now - timedelta(days=45))
    OrderItem.objects.create(order=o_old, menu_item=item1, quantity=1, price=Decimal("2500.00"), line_total=Decimal("2500.00"))

    # Cancelled, Failed, Pending orders
    Order.objects.create(
        orderer=cust2, branch=branch1, coupons=active_coupon,
        subtotal=Decimal("2500.00"), grand_total=Decimal("2500.00"),
        delivery_secret_hash=hash_phrase("1234"),
        order_number=1004, status=OrderStatus.CANCELLED,
    )
    failed_order = Order.objects.create(
        orderer=cust2, branch=branch2,
        subtotal=Decimal("3000.00"), grand_total=Decimal("3000.00"),
        delivery_secret_hash=hash_phrase("1234"),
        order_number=1005, status=OrderStatus.CANCELLED,
    )
    OrderEvent.objects.create(
        order=failed_order,
        event_type="driver_matching_failed",
        actor_type="system",
    )
    Order.objects.create(
        orderer=cust2, branch=branch1,
        subtotal=Decimal("2500.00"), grand_total=Decimal("2500.00"),
        delivery_secret_hash=hash_phrase("1234"),
        order_number=1006, status=OrderStatus.PENDING,
    )

    # Driver ledger earnings (in kobo)
    _create_ledger_entry(user=d1_user, sale=sale1, role="driver", entry_type="credit", amount=150000, notes="d1")
    _create_ledger_entry(user=d2_user, sale=sale2, role="driver", entry_type="credit", amount=80000, notes="d2")

    # Referrals
    r_user1 = User.objects.create_user(email="referee1@example.com", phone_number="+2348033000001")
    r_user2 = User.objects.create_user(email="referee2@example.com", phone_number="+2348033000002")
    r_user3 = User.objects.create_user(email="referee3@example.com", phone_number="+2348033000003")
    ProfileReferral.objects.create(
        referrer_user=c1_user, referee_user=r_user1, referrer_role=ROLE_CUSTOMER,
        converted_at=now - timedelta(days=1), fraud_status=FRAUD_STATUS_CLEAN, is_consumed=False,
    )
    ProfileReferral.objects.create(
        referrer_user=c1_user, referee_user=r_user2, referrer_role=ROLE_CUSTOMER,
        converted_at=now - timedelta(days=2), fraud_status=FRAUD_STATUS_CLEAN, is_consumed=True,
    )
    ProfileReferral.objects.create(
        referrer_user=c2_user, referee_user=r_user3, referrer_role=ROLE_CUSTOMER,
        fraud_status=FRAUD_STATUS_FLAGGED,
    )
    ReferralPayout.objects.create(user=c1_user, units_paid=1, amount=Decimal("2000.00"))

    return {
        "biz1": biz1,
        "biz2": biz2,
        "driver1": driver1,
        "driver2": driver2,
        "cust1": cust1,
        "cust2": cust2,
        "item1": item1,
        "item2": item2,
        "active_coupon": active_coupon,
        "reward_coupon": reward_coupon,
        "expired_coupon": expired_coupon,
    }


@pytest.mark.django_db
def test_delivered_at_populated_and_driver_avg_delivery_time_calculated():
    now = timezone.now()
    biz = Business.objects.create(business_name="Fast Food")
    branch = Branch.objects.create(business=biz, name="HQ")
    c_user = User.objects.create_user(email="c_deliv@example.com", phone_number="+2348044000001")
    d_user = User.objects.create_user(email="d_deliv@example.com", phone_number="+2348044000002")
    cust = CustomerProfile.objects.create(user=c_user, name="Cust")
    driver = DriverProfile.objects.create(user=d_user, first_name="Sam", last_name="Rider")

    order = Order.objects.create(
        orderer=cust,
        branch=branch,
        driver=driver,
        delivery_secret_hash=hash_phrase("secret-99"),
        order_number=9001,
        status=OrderStatus.ON_THE_WAY,
        assigned_at=now - timedelta(minutes=25),
    )

    assert verify_delivery_phrase(order, "secret-99") is True
    order.refresh_from_db()
    assert order.status == OrderStatus.DELIVERED
    assert order.delivery_verified_at is not None
    assert order.delivered_at is not None

    metrics = performance_metrics(driver, now - timedelta(days=1), now + timedelta(minutes=5))
    assert metrics["avg_delivery_duration_seconds"] > 0

    # AdminForceStatusView also sets delivered_at when forcing to delivered
    client, _ = _login_admin(phone="+2348099990002", email="admin_force@example.com")
    order2 = Order.objects.create(
        orderer=cust,
        branch=branch,
        driver=driver,
        delivery_secret_hash=hash_phrase("abc"),
        order_number=9002,
        status=OrderStatus.ON_THE_WAY,
    )
    resp = client.post(
        f"/api/admin/orders/{order2.id}/force-status/",
        {"status": OrderStatus.DELIVERED, "reason": "Manual verification"},
        format="json",
    )
    assert resp.status_code == 200
    order2.refresh_from_db()
    assert order2.delivered_at is not None


@pytest.mark.django_db
def test_driver_signup_requires_phone_number():
    client = APIClient()
    payload = {
        "first_name": "Kola",
        "last_name": "Ade",
        "password": "Password123!",
        "email": "kola_driver@example.com",
        "gender": "male",
        "birth_date": "1995-05-10",
        "residential_address": "12 Lagos Street",
        "next_of_kin_name": "Bola Ade",
        "next_of_kin_phone": "+2348055000099",
        "next_of_kin_address": "14 Lagos Street",
    }

    resp = client.put("/api/accounts/onboard/driver/phase/1/", payload, format="json")
    assert resp.status_code == 400
    assert "phone_number" in resp.data
    assert not User.objects.filter(email="kola_driver@example.com").exists()


@pytest.mark.django_db
def test_admin_find_and_contact_driver_and_phone_exposed(analytics_seed, monkeypatch):
    client, _ = _login_admin()
    driver1 = analytics_seed["driver1"]

    sms_calls = []
    email_calls = []
    push_calls = []

    monkeypatch.setattr("admin_api.services.rider_contact.send_regular_sms", lambda phone, msg: sms_calls.append((phone, msg)))
    monkeypatch.setattr("admin_api.services.rider_contact.send_email", lambda mail: email_calls.append((mail.to, mail.subject, mail.body)) or {"success": True})
    monkeypatch.setattr(
        "admin_api.services.rider_contact.notify_user",
        lambda **kwargs: push_calls.append(kwargs) or type("N", (), {"id": 77})(),
    )

    # Search by phone/name + pagination + phone_number field
    list_resp = client.get("/api/admin/employees/drivers/?search=Chidi")
    assert list_resp.status_code == 200
    assert "count" in list_resp.data and "results" in list_resp.data
    assert list_resp.data["count"] == 1
    row = list_resp.data["results"][0]
    assert row["phone_number"] == "+2348022000001"
    assert row["email"] == "rider1@example.com"

    # Detail endpoint
    detail_resp = client.get(f"/api/admin/employees/drivers/{driver1.id}/")
    assert detail_resp.status_code == 200
    assert detail_resp.data["phone_number"] == "+2348022000001"

    # Contact rider via all channels
    contact_resp = client.post(
        f"/api/admin/employees/drivers/{driver1.id}/contact/",
        {"channel": "all", "title": "Urgent Dispatch", "message": "Please call support."},
        format="json",
    )
    assert contact_resp.status_code == 200
    assert contact_resp.data["contact"]["phone_number"] == "+2348022000001"
    assert contact_resp.data["delivery"]["push"]["sent"] is True
    assert contact_resp.data["delivery"]["sms"]["sent"] is True
    assert contact_resp.data["delivery"]["email"]["sent"] is True
    assert len(push_calls) == 1
    assert len(sms_calls) == 1
    assert len(email_calls) == 1


@pytest.mark.django_db
def test_sales_orders_statement_periods_and_csv(analytics_seed):
    client, _ = _login_admin()

    for period in ["daily", "1w", "1m", "6m", "1y"]:
        resp = client.get(f"/api/admin/analytics/sales-orders/?period={period}")
        assert resp.status_code == 200
        assert resp.data["period"]["label"] == period
        assert "summary" in resp.data
        assert "breakdown" in resp.data

    # 1w vs 6m should show older order in 6m
    r_1w = client.get("/api/admin/analytics/sales-orders/?period=1w").data
    r_6m = client.get("/api/admin/analytics/sales-orders/?period=6m").data
    assert r_1w["summary"]["delivered_orders"] == 2
    assert r_6m["summary"]["delivered_orders"] == 3

    # Invalid period returns 400
    bad = client.get("/api/admin/analytics/sales-orders/?period=2weeks")
    assert bad.status_code == 400

    # Paginated statement entries
    stmt = client.get("/api/admin/analytics/sales-statement/?period=6m&page_size=2")
    assert stmt.status_code == 200
    assert stmt.data["count"] == 6
    assert len(stmt.data["results"]) == 2

    # CSV export
    csv_resp = client.get("/api/admin/analytics/sales-statement/?period=6m&export=csv")
    assert csv_resp.status_code == 200
    assert csv_resp["Content-Type"].startswith("text/csv")
    content = csv_resp.content.decode("utf-8")
    assert "order_number" in content
    assert "1001" in content


@pytest.mark.django_db
def test_operational_health_and_leaderboards(analytics_seed):
    client, _ = _login_admin()

    # Operational health (numbers only, no order lists)
    health = client.get("/api/admin/analytics/operational-health/?period=6m")
    assert health.status_code == 200
    data = health.data
    assert data["average_delivery_time_minutes"] > 0
    assert data["average_fulfillment_time_minutes"] > 0
    assert data["delivered_orders_count"] == 3
    assert data["cancelled_orders_count"] == 2
    assert data["failed_orders_count"] == 1
    assert data["pending_orders_count"] == 1
    assert "orders" not in data

    # Most ordered food
    food = client.get("/api/admin/analytics/most-ordered-food/?period=6m")
    assert food.status_code == 200
    assert food.data["results"][0]["name"] == "Party Jollof"
    assert food.data["results"][0]["total_quantity_ordered"] == 3

    # Top riders
    riders = client.get("/api/admin/analytics/top-riders/?period=6m")
    assert riders.status_code == 200
    assert riders.data["results"][0]["driver_id"] == analytics_seed["driver1"].id
    assert riders.data["results"][0]["phone_number"] == "+2348022000001"
    assert riders.data["results"][0]["average_delivery_time_minutes"] > 0

    # Top customers
    customers = client.get("/api/admin/analytics/top-customers/?period=6m")
    assert customers.status_code == 200
    assert customers.data["results"][0]["customer_id"] == analytics_seed["cust1"].id
    assert customers.data["results"][0]["total_spent_ngn"] == Decimal("9000.00")

    # Top businesses
    businesses = client.get("/api/admin/analytics/top-businesses/?period=6m")
    assert businesses.status_code == 200
    assert businesses.data["results"][0]["business_id"] == analytics_seed["biz1"].id


@pytest.mark.django_db
def test_marketing_referrals_campaigns_and_coupon_usage(analytics_seed):
    client, _ = _login_admin(role=AppAdmin.Role.MARKETING)

    # Referral leaderboard
    ref_resp = client.get("/api/admin/marketing/referral-leaderboard/")
    assert ref_resp.status_code == 200
    assert ref_resp.data["count"] == 2
    top_ref = ref_resp.data["results"][0]
    assert top_ref["user_id"] == analytics_seed["cust1"].user_id
    assert top_ref["converted_referrals"] == 2
    assert top_ref["unpaid_conversions"] == 1
    assert top_ref["total_payouts_ngn"] == Decimal("2000.00")

    # Campaign performance
    camp_resp = client.get("/api/admin/marketing/campaign-performance/")
    assert camp_resp.status_code == 200
    assert "summary" in camp_resp.data
    by_code = {row["code"]: row for row in camp_resp.data["results"]}
    assert by_code["SAVE500"]["status"] == "active"
    assert by_code["SAVE500"]["reach"] == 3
    assert by_code["SAVE500"]["conversions"] == 2
    assert by_code["SAVE500"]["revenue_ngn"] == Decimal("8000.00")
    assert by_code["WHEELFREE"]["status"] == "exhausted"
    assert by_code["WHEELFREE"]["reach"] == 2
    assert by_code["WHEELFREE"]["conversions"] == 1
    assert by_code["OLD2025"]["status"] == "expired"

    # Coupon usage
    usage_resp = client.get("/api/admin/marketing/coupon-usage/")
    assert usage_resp.status_code == 200
    usage_by_code = {row["code"]: row for row in usage_resp.data["results"]}
    assert usage_by_code["SAVE500"]["uses_count"] == 3
    assert usage_by_code["SAVE500"]["max_uses"] == 10
    assert usage_by_code["SAVE500"]["remaining_uses"] == 7
    assert usage_by_code["SAVE500"]["usage_rate_percent"] == 30.0
    assert usage_by_code["WHEELFREE"]["remaining_uses"] == 0
    assert usage_by_code["WHEELFREE"]["usage_rate_percent"] == 100.0


@pytest.mark.django_db
def test_role_guard_blocks_support_from_analytics(analytics_seed):
    client, _ = _login_admin(
        role=AppAdmin.Role.SUPPORT,
        phone="+2348099990009",
        email="support_only@example.com",
    )
    resp = client.get("/api/admin/analytics/sales-orders/")
    assert resp.status_code == 403
