from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework_simplejwt.tokens import RefreshToken

from accounts.models import (
    Appeal,
    Branch,
    Business,
    BusinessAdmin,
    CustomerProfile,
    DriverProfile,
    Penalty,
    PrimaryAgent,
    Suspension,
    User,
)
from accounts.services.penalties import (
    check_identity_banned,
    issue_multi_account_ban,
    issue_penalty,
    lift_ban_cluster,
    lift_expired_suspensions,
    lift_suspension,
    review_appeal,
    submit_appeal,
    suspend_target,
    void_penalty,
)
from accounts.services.profiles import (
    PROFILE_BUSINESS_ADMIN,
    PROFILE_BUSINESS_STAFF,
    PROFILE_CUSTOMER,
    PROFILE_DRIVER,
)
from accounts.services.suspensions import (
    is_restricted,
    is_suspended,
    verify_jwt_penalty_state,
)
from admin_api.models import AppAdmin
from authflow.permissions import IsNotSuspended
from authflow.services.jwt import issue_jwt_for_user


@pytest.fixture
def multi_profile_user(db):
    user = User.objects.create_user(
        email="multi@example.com",
        phone_number="+2348055551111",
        is_active=True,
        is_approved=True,
    )
    CustomerProfile.objects.create(user=user, name="Multi Customer")
    DriverProfile.objects.create(user=user, first_name="Multi", last_name="Driver", is_online=True, is_available=True)
    return user


@pytest.fixture
def business_setup(db):
    admin_user = User.objects.create_user(
        email="bizowner@example.com",
        phone_number="+2348055552222",
        is_active=True,
        is_approved=True,
    )
    biz = Business.objects.create(business_name="Ovena Grill", onboarding_complete=True)
    badmin = BusinessAdmin.objects.create(user=admin_user, business=biz, name="Owner")
    branch = Branch.objects.create(business=biz, name="Main", is_active=True, is_accepting_orders=True)

    staff_user = User.objects.create_user(
        email="bizstaff@example.com",
        phone_number="+2348055553333",
        is_active=True,
        is_approved=True,
    )
    PrimaryAgent.objects.create(
        branch=branch,
        user=staff_user,
        created_by=badmin,
        device_name="POS-OVENA-1",
        revoked=False,
    )
    return biz, branch, admin_user, staff_user


@pytest.fixture
def app_admin_client(db):
    client = APIClient()
    admin_user = User.objects.create_user(
        email="pen_admin@example.com",
        phone_number="+2348099998888",
        password="AdminPassword123!",
        is_staff=True,
    )
    AppAdmin.objects.create(user=admin_user, name="ModAdmin", role=AppAdmin.Role.ADMIN)
    tokens = issue_jwt_for_user(admin_user, active_profile="appadmin")
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    return client, admin_user


@pytest.mark.django_db(transaction=True)
class TestUnifiedPenaltiesAndJWT:
    def test_role_normalization_fixes_business_admin_mismatch(self, business_setup):
        biz, _branch, admin_user, _staff_user = business_setup

        # Issue using legacy underscore string "business_admin"
        susp = suspend_target(
            scope=Suspension.SCOPE_PROFILE,
            user=admin_user,
            role="business_admin",
            level=Suspension.LEVEL_TEMPORARY,
            reason="Late orders",
        )
        assert susp.role == PROFILE_BUSINESS_ADMIN
        assert is_suspended(admin_user.id, role=PROFILE_BUSINESS_ADMIN) is True

        tokens = issue_jwt_for_user(admin_user, active_profile=PROFILE_BUSINESS_ADMIN)
        access = RefreshToken(tokens["refresh"]).access_token
        assert access["suspended"] is True
        assert access["penalty"]["status"] == "suspended"
        assert access["penalty"]["scope"] == Suspension.SCOPE_PROFILE
        assert access["penalty"]["level"] == Suspension.LEVEL_TEMPORARY

    def test_strike_thresholds_idempotency_and_voiding(self, multi_profile_user):
        # 1. Idempotent source_type/source_id does not double-count
        p1, s1 = issue_penalty(
            user=multi_profile_user,
            role=PROFILE_DRIVER,
            reason="Refund fault 1",
            source_type="sale",
            source_id="sale-100",
        )
        p1_dup, s1_dup = issue_penalty(
            user=multi_profile_user,
            role=PROFILE_DRIVER,
            reason="Refund fault 1 retry",
            source_type="sale",
            source_id="sale-100",
        )
        assert p1.id == p1_dup.id
        assert s1 is None and s1_dup is None

        # 2. Voided strike should NOT count toward 3-strike threshold
        p2, _ = issue_penalty(user=multi_profile_user, role=PROFILE_DRIVER, reason="Late 2")
        void_penalty(penalty=p2, reason="GPS glitch")
        _, s_after_void = issue_penalty(user=multi_profile_user, role=PROFILE_DRIVER, reason="Late 3")
        assert s_after_void is None  # only 2 active points

        # 3. 3rd active point triggers temporary suspension with expires_at
        _, temp_susp = issue_penalty(user=multi_profile_user, role=PROFILE_DRIVER, reason="Late 4")
        assert temp_susp is not None
        assert temp_susp.level == Suspension.LEVEL_TEMPORARY
        assert temp_susp.expires_at is not None
        assert is_suspended(multi_profile_user.id, role=PROFILE_DRIVER) is True
        # Customer profile on same user is still clear!
        assert is_suspended(multi_profile_user.id, role=PROFILE_CUSTOMER) is False

        # Operational temp suspension blocks dispatch/orders, NOT earned withdrawals
        assert is_restricted(multi_profile_user.id, role=PROFILE_DRIVER, restriction="no_dispatch") is True
        assert is_restricted(multi_profile_user.id, role=PROFILE_DRIVER, restriction="no_withdrawals") is False

        # 4. Reaching 6 active points triggers permanent suspension with full_lock (blocks withdrawals too)
        _, perm_susp = issue_penalty(
            user=multi_profile_user,
            role=PROFILE_DRIVER,
            reason="Severe fraud",
            points=3,
        )
        assert perm_susp is not None
        assert perm_susp.level == Suspension.LEVEL_PERMANENT
        assert is_restricted(multi_profile_user.id, role=PROFILE_DRIVER, restriction="no_withdrawals") is True

    def test_mid_session_ban_and_appeal_unban_bypass_jwt_staleness(self, multi_profile_user):
        # 1. Issue clean driver JWT before any ban
        tokens = issue_jwt_for_user(multi_profile_user, active_profile=PROFILE_DRIVER)
        access = RefreshToken(tokens["refresh"]).access_token
        assert access["suspended"] is False
        assert access["penalty"]["status"] == "clear"

        factory = APIRequestFactory()
        perm = IsNotSuspended()

        req = factory.get("/")
        req.user = multi_profile_user
        req.auth = access
        assert perm.has_permission(req, None) is True

        # 2. Ban driver mid-session (without refreshing JWT!)
        susp = suspend_target(
            scope=Suspension.SCOPE_PROFILE,
            user=multi_profile_user,
            role=PROFILE_DRIVER,
            level=Suspension.LEVEL_TEMPORARY,
            reason="Mid-session violation",
        )

        # Existing token must be rejected IMMEDIATELY because Redis epoch bumped
        req2 = factory.get("/")
        req2.user = multi_profile_user
        req2.auth = access
        assert perm.has_permission(req2, None) is False
        assert req2.needs_token_refresh is True

        # 3. Issue a suspended token (simulating user refreshed while suspended)
        susp_tokens = issue_jwt_for_user(multi_profile_user, active_profile=PROFILE_DRIVER)
        susp_access = RefreshToken(susp_tokens["refresh"]).access_token
        assert susp_access["suspended"] is True

        # 4. Submit & approve appeal -> suspended token must be allowed IMMEDIATELY
        reviewer = User.objects.create_user(email="rev@example.com")
        appeal = submit_appeal(appellant=multi_profile_user, suspension=susp, reason="Mistaken identity")
        review_appeal(appeal=appeal, reviewer=reviewer, decision=Appeal.STATUS_APPROVED, notes="Verified")

        req3 = factory.get("/")
        req3.user = multi_profile_user
        req3.auth = susp_access
        assert perm.has_permission(req3, None) is True
        assert req3.needs_token_refresh is True

    def test_account_wide_and_business_wide_scopes(self, multi_profile_user, business_setup):
        biz, branch, admin_user, staff_user = business_setup

        # Account-wide ban blocks BOTH driver and customer profiles
        acct_susp = suspend_target(
            scope=Suspension.SCOPE_ACCOUNT,
            user=multi_profile_user,
            level=Suspension.LEVEL_PERMANENT,
            reason="Platform-wide fraud",
        )
        assert is_suspended(multi_profile_user.id, role=PROFILE_DRIVER) is True
        assert is_suspended(multi_profile_user.id, role=PROFILE_CUSTOMER) is True

        lift_suspension(suspension=acct_susp, reason="Cleared")
        assert is_suspended(multi_profile_user.id, role=PROFILE_DRIVER) is False
        assert is_suspended(multi_profile_user.id, role=PROFILE_CUSTOMER) is False

        # Business-wide ban blocks BusinessAdmin AND PrimaryAgent staff AND branches
        biz_susp = suspend_target(
            scope=Suspension.SCOPE_BUSINESS,
            business=biz,
            level=Suspension.LEVEL_TEMPORARY,
            reason="Health inspection hold",
        )
        branch.refresh_from_db()
        assert branch.is_accepting_orders is False
        assert is_suspended(admin_user.id, role=PROFILE_BUSINESS_ADMIN, business_id=biz.id) is True
        assert is_suspended(staff_user.id, role=PROFILE_BUSINESS_STAFF, business_id=biz.id) is True

        # Both tokens reflect business suspension
        staff_tokens = issue_jwt_for_user(staff_user, active_profile=PROFILE_BUSINESS_STAFF)
        staff_access = RefreshToken(staff_tokens["refresh"]).access_token
        assert staff_access["suspended"] is True
        assert staff_access["penalty"]["scope"] == Suspension.SCOPE_BUSINESS
        assert staff_access["business_id"] == biz.id

        # Lift business suspension -> restores both
        lift_suspension(suspension=biz_susp, reason="Inspection passed")
        branch.refresh_from_db()
        assert branch.is_accepting_orders is True
        assert is_suspended(staff_user.id, role=PROFILE_BUSINESS_STAFF, business_id=biz.id) is False

    def test_multi_account_identity_ban_and_cluster_lift(self):
        u1 = User.objects.create_user(email="fraud1@example.com", phone_number="+2348066661111")
        u2 = User.objects.create_user(email="fraud2@example.com", phone_number="+2348066662222")
        CustomerProfile.objects.create(user=u1)
        CustomerProfile.objects.create(user=u2)

        res = issue_multi_account_ban(
            reason="Chargeback ring",
            user_ids=[u1.id],
            phones=["+2348066662222"],
            bvns=["12345678901"],
            device_ids=["DEV-FRAUD-99"],
        )
        assert set(res["affected_user_ids"]) == {u1.id, u2.id}
        assert is_suspended(u1.id, role=PROFILE_CUSTOMER) is True
        assert is_suspended(u2.id, role=PROFILE_CUSTOMER) is True

        # Identity ban blocks re-registration with phone, email, BVN, or device
        assert check_identity_banned(phone="+2348066661111") is not None
        assert check_identity_banned(email="FRAUD1@example.com") is not None
        assert check_identity_banned(bvn="12345678901") is not None
        assert check_identity_banned(device_id="DEV-FRAUD-99") is not None
        assert check_identity_banned(phone="+2348000000000") is None

        # Lifting cluster unbans all accounts and clears identity bans
        lift_ban_cluster(cluster=res["cluster"], reason="False positive")
        assert is_suspended(u1.id, role=PROFILE_CUSTOMER) is False
        assert is_suspended(u2.id, role=PROFILE_CUSTOMER) is False
        assert check_identity_banned(bvn="12345678901") is None

    def test_expired_temporary_suspensions_auto_lift(self, multi_profile_user):
        past = timezone.now() - timedelta(minutes=5)
        susp = suspend_target(
            scope=Suspension.SCOPE_PROFILE,
            user=multi_profile_user,
            role=PROFILE_DRIVER,
            level=Suspension.LEVEL_TEMPORARY,
            reason="Short cooldown",
            expires_at=past,
        )
        # Already treated as not active even before task runs
        assert is_suspended(multi_profile_user.id, role=PROFILE_DRIVER) is False

        # Periodic task marks lifted_at cleanly
        lifted_count = lift_expired_suspensions()
        assert lifted_count == 1
        susp.refresh_from_db()
        assert susp.lifted_at is not None

    def test_admin_driver_suspend_does_not_lock_customer_profile(self, app_admin_client, multi_profile_user):
        client, _ = app_admin_client
        driver = multi_profile_user.driver_profile

        resp = client.post(
            f"/api/admin/employees/drivers/{driver.id}/status/",
            {"action": "suspend", "reason": "Late delivery"},
            format="json",
        )
        assert resp.status_code == 200
        assert resp.data["suspended"] is True
        assert resp.data["suspension_id"] is not None

        multi_profile_user.refresh_from_db()
        # User remains active so customer profile is NOT broken!
        assert multi_profile_user.is_active is True
        assert is_suspended(multi_profile_user.id, role=PROFILE_DRIVER) is True
        assert is_suspended(multi_profile_user.id, role=PROFILE_CUSTOMER) is False

    def test_user_can_view_penalties_and_appeal_while_suspended(self, app_admin_client, multi_profile_user):
        admin_client, _ = app_admin_client

        # Admin issues suspension via new API
        create_resp = admin_client.post(
            "/api/admin/suspensions/",
            {
                "scope": "profile",
                "level": "temporary",
                "user_id": multi_profile_user.id,
                "role": "driver",
                "reason": "Missed pickup",
                "duration_days": 3,
            },
            format="json",
        )
        assert create_resp.status_code == 201
        susp_id = create_resp.data["suspension"]["id"]

        # Suspended driver authenticates and checks /api/accounts/penalties/me/
        driver_client = APIClient()
        tokens = issue_jwt_for_user(multi_profile_user, active_profile=PROFILE_DRIVER)
        driver_client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")

        me_resp = driver_client.get("/api/accounts/penalties/me/")
        assert me_resp.status_code == 200
        assert me_resp.data["state"]["suspended"] is True

        # Suspended driver submits appeal
        appeal_resp = driver_client.post(
            "/api/accounts/appeals/me/",
            {"suspension_id": susp_id, "reason": "Flat tire on route, attached proof"},
            format="json",
        )
        assert appeal_resp.status_code == 201
        appeal_id = appeal_resp.data["appeal"]["id"]

        # Admin approves appeal
        review_resp = admin_client.post(
            f"/api/admin/appeals/{appeal_id}/review/",
            {"decision": "approved", "notes": "Valid excuse"},
            format="json",
        )
        assert review_resp.status_code == 200
        assert is_suspended(multi_profile_user.id, role=PROFILE_DRIVER) is False
