# logger = logging.getLogger(__name__)

# # add a defualt branch with is the main or first branch of the resurant
# # auhentication for the resturant view

# # # we need to be able to get the a list of the menus, and the resturants, 
# # # we need perform proper searching whether wth caching and other techniques
# # # we search by categories resturants and so on?

# # # another for getting the other resturants
# # # the same resturants

# # who is this for the user before payment is made, the payment gatway has been made no pyment is made yet so we need to kill that transaction
# # custom authentication with select related for this, we need paginification here
# # finished

# views.py
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework.response import Response
from rest_framework import status
from rest_framework.pagination import PageNumberPagination
from common.serializers import EmptySerializer
from django.contrib.gis.geos import Point
from django.contrib.gis.db.models.functions import Distance
from django.db.models import Prefetch, Q
from ..models import (
    Business, Branch, MenuItem, BaseItemAvailability
)
from ..serializers.menu import (
    BusinessListSerializer,
    BusinessWithMenuNamesSerializer,
    BusinessDetailSerializer,
    BusinessSearchResultSerializer,
)

from common.customer.view import BaseCustomerAPIView
from abc import ABC, abstractmethod
from menu.utils.helper import (
    annotate_with_nearest_branch, 
    bulk_load_branches, annotate_business_metrics, 
    get_menu_matches_for_businesses, in_stock_menu_item_exists,
    in_stock_addon_exists,
)
from accounts.models import BranchOperatingHours
from django.utils import timezone

from customer_api.home.cache import IDListCache
from customer_api.home.regions import resolve_region
from customer_api.home.sections.registry import HOME_SECTIONS
from payments.models.subscription import Subscription
from django.db.models import Q, Exists, OuterRef, Case, When, F, Value, FloatField, CharField
from authflow.features import PRIORITY_SEARCH, ADD_VISIBILITY, ADD_VISIBILITY_KM_BOOST


class BusinessPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 50


class LocationProviderMixin(ABC):
    @abstractmethod
    def get_user_point(self, request):
        pass

    @abstractmethod
    def get_point_error(self):
        pass

    def point_error(self) -> Response:
        return Response(
            {"detail": self.get_point_error()},
            status=status.HTTP_400_BAD_REQUEST,
        )


class LocationDependantMixin(LocationProviderMixin):
    def get_user_point(self, request):
        lat = request.query_params.get("lat")
        lng = request.query_params.get("lng")

        # Fall back to request body
        if lat is None:
            lat = request.data.get("lat")

        if lng is None:
            lng = request.data.get("lng")
        
        if lat is None or lng is None:
            return None

        try:
            lat_f = float(lat)
            lng_f = float(lng)
        except (TypeError, ValueError):
            return None

        if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0):
            return None

        return Point(lng_f, lat_f, srid=4326)
    
    def get_point_error(self):
        return "No location sent, either (longitude or latitude) is missing or incorrect."


class AddressDependantMixin(LocationProviderMixin):
    def get_user_point(self, request):
        profile = self.get_customer_profile(request)
        if not profile.default_address or not profile.default_address.location:
            return None
        return profile.default_address.location
    
    def get_point_error(self):
        return "No default address location set."


# ======================================================================
# VIEW
# ======================================================================

@extend_schema(responses={200: OpenApiTypes.OBJECT})
class HomePageView(LocationDependantMixin, BaseCustomerAPIView):
    serializer_class = EmptySerializer

    def get(self, request):
        user_point = self.get_user_point(request)
        if not user_point:
            return self.point_error()

        region = resolve_region(request, user_point)
        ctx = {"request": request, "user_point": user_point}

        response = {}
        all_businesses_by_id = {}

        base_qs = annotate_business_metrics(Business.objects.all(), user_point)

        for section in HOME_SECTIONS:
            ids = section.get_ids(region, ctx, IDListCache)
            if section.base_qs != None:
                businesses_related = list(section.base_qs.filter(business_id__in=ids))
                response[section.key_name] = (businesses_related, section.serializer_class)
                continue
            businesses = list(base_qs.filter(id__in=ids))
            
            # preserve cache/query order — filter() doesn't guarantee it
            order = {bid: i for i, bid in enumerate(ids)}
            businesses.sort(key=lambda b: order.get(b.id, 0))

            for b in businesses:
                all_businesses_by_id[b.id] = b
            response[section.key_name] = (businesses, section.serializer_class)

        branches_by_id = bulk_load_branches(list(all_businesses_by_id.values()))
        serializer_ctx = {"branches_by_id": branches_by_id}

        return Response({
            name: serializer_class(items, many=True, context=serializer_ctx).data
            for name, (items, serializer_class) in response.items()
        })

# ============================================================================
# BUSINESS LIST — Infinite Scroll (ultra-lightweight)
# ============================================================================
# add is closed #:attention
@extend_schema(responses=BusinessListSerializer(many=True))
class BusinessListView(LocationDependantMixin, BaseCustomerAPIView):
    """
    GET /businesses/?lat=&lng=&page=
    2 queries per page.
    """
    pagination_class = BusinessPagination
    serializer_class = BusinessListSerializer

    def get(self, request):
        user_point = self.get_user_point(request)
        if not user_point:
            return self.point_error()

        businesses = (
            annotate_with_nearest_branch(Business.objects.all(), user_point)
            .order_by("nearest_branch_distance")
        )

        paginator = BusinessPagination()
        page = paginator.paginate_queryset(businesses, request)

        branches_by_id = bulk_load_branches(page)

        serializer = BusinessListSerializer(
            page, many=True, context={"branches_by_id": branches_by_id}
        )
        return paginator.get_paginated_response(serializer.data)


# ============================================================================
# BUSINESS LIST WITH MENU NAMES — No addons/variants
# ============================================================================

@extend_schema(responses=BusinessWithMenuNamesSerializer(many=True))
class BusinessListWithMenuNamesView(LocationDependantMixin, BaseCustomerAPIView):
    """
    GET /businesses/with-menus/?lat=&lng=&page=
    ~5 queries per page (business + branches + menus + categories + items)
    """
    pagination_class = BusinessPagination
    serializer_class = BusinessWithMenuNamesSerializer

    def get(self, request):
        user_point = self.get_user_point(request)
        if not user_point:
            return self.point_error()

        businesses = (
            annotate_with_nearest_branch(Business.objects.all(), user_point)
            .prefetch_related('menus__categories__items')  # No variants/addons
            .order_by("nearest_branch_distance")
        )

        paginator = BusinessPagination()
        page = paginator.paginate_queryset(businesses, request)

        branches_by_id = bulk_load_branches(page)

        serializer = BusinessWithMenuNamesSerializer(
            page, many=True, context={"branches_by_id": branches_by_id}
        )
        return paginator.get_paginated_response(serializer.data)


# ============================================================================
# SEARCH & FILTER
# ============================================================================

class BusinessSearchView(LocationDependantMixin, BaseCustomerAPIView):
    """
    GET /businesses/search/?lat=&lng=&search=&type=&min_rating=&max_distance=&page=

    Search across:
      - business_name
      - menu item names (in-stock at nearest branch)
      - addon names (in-stock at nearest branch, on in-stock menu items)
      - menu category names

    Business ranking remains business-based.

    For menu-item and addon searches, one business can contribute multiple
    matching entries, capped at MENU_MATCH_LIMIT.
    """

    pagination_class = BusinessPagination
    serializer_class = BusinessSearchResultSerializer

    def get(self, request):
        user_point = self.get_user_point(request)

        if not user_point:
            return self.point_error()

        query = request.query_params.get("search", "").strip()
        business_type = request.query_params.get("type", "").strip()
        min_rating = request.query_params.get("min_rating")

        try:
            max_distance = float(
                request.query_params.get("max_distance", 15)
            )
        except (TypeError, ValueError):
            max_distance = 15

        # ==============================================================
        # 1. BASE GEO DATASET
        # ==============================================================

        base_qs = annotate_with_nearest_branch(
            Business.objects.all(),
            user_point,
            max_km=max_distance,
        )

        base_qs = base_qs.filter(
            nearest_branch_id__isnull=False
        )

        # ==============================================================
        # 2. SEARCH FILTER
        # ==============================================================

        if query:
            base_qs = base_qs.filter(
                Q(business_name__icontains=query)
                | Q(menus__categories__name__icontains=query)
                | in_stock_menu_item_exists(query)
                | in_stock_addon_exists(query)
            ).distinct()

        # ==============================================================
        # 3. OTHER FILTERS
        # ==============================================================

        if business_type:
            base_qs = base_qs.filter(
                business_type=business_type
            )

        if min_rating:
            try:
                base_qs = base_qs.filter(
                    avg_rating__gte=float(min_rating)
                )
            except (TypeError, ValueError):
                pass

        # ==============================================================
        # 4. SUBSCRIPTION FLAGS
        # ==============================================================

        priority_sub = Subscription.objects.filter(
            user_id=OuterRef("admin__user_id"),
            active=True,
            plan__features__code=PRIORITY_SEARCH,
        )

        visibility_sub = Subscription.objects.filter(
            user_id=OuterRef("admin__user_id"),
            active=True,
            plan__features__code=ADD_VISIBILITY,
        )

        base_qs = base_qs.annotate(
            has_priority=Exists(priority_sub),
            has_visibility=Exists(visibility_sub),
        )

        # ==============================================================
        # 5. PRIORITY BRACKET
        # ==============================================================

        priority_matches = list(
            base_qs
            .filter(has_priority=True)
            .order_by("nearest_branch_distance")[:3]
        )

        priority_ids = [
            business.id
            for business in priority_matches
        ]

        # ==============================================================
        # 6. NORMAL BRACKET
        # ==============================================================

        normal_pool = base_qs.exclude(
            id__in=priority_ids
        )

        normal_pool = normal_pool.annotate(
            boosted_distance=Case(
                When(
                    has_visibility=True,
                    then=(
                        F("nearest_branch_distance")
                        - Value(ADD_VISIBILITY_KM_BOOST)
                    ),
                ),
                default=F("nearest_branch_distance"),
                output_field=FloatField(),
            )
        ).order_by("boosted_distance")

        normal_matches = list(normal_pool)

        # ==============================================================
        # 7. COMBINE BUSINESS RANKING
        # ==============================================================

        combined_results = (
            priority_matches +
            normal_matches
        )

        # ==============================================================
        # 8. PAGINATE BUSINESSES
        # ==============================================================

        page = self.paginate_queryset(
            combined_results
        )

        if page is None:
            page = combined_results

        # ==============================================================
        # 9. LOAD BRANCHES
        # ==============================================================

        branches_by_id = bulk_load_branches(page)

        # ==============================================================
        # 10. MENU SEARCH MATCHES
        # ==============================================================

        menu_matches = {}

        if query:
            menu_matches = get_menu_matches_for_businesses(
                page,
                query,
                user_point,
                max_km=max_distance,
            )

        # ==============================================================
        # 11. BUILD FINAL SEARCH RESULTS
        # ==============================================================

        search_results = []
        for business in page:
            business_match = menu_matches.get(business.id)

            if business_match:
                search_results.append({
                    "business": business,
                    "match_type": business_match["match_type"],
                    "matches": business_match["matches"],
                    "total_matches": business_match["total_matches"],
                })
            else:
                search_results.append({
                    "business": business,
                    "match_type": "business",
                    "matches": [],
                    "total_matches": 0,
                })

        # ==============================================================
        # 12. SERIALIZE & RETURN PAGINATED RESPONSE
        # ==============================================================

        serializer = self.serializer_class(
            search_results,
            many=True,
            context={
                "branches_by_id": branches_by_id,
            },
        )

        return self.get_paginated_response(serializer.data)


# ============================================================================
# BUSINESS DETAIL — Full menu, branch-aware pricing
# cachable but avalability is updated;
# ============================================================================

class BusinessDetailView(LocationDependantMixin, BaseCustomerAPIView):
    """
    GET /businesses/<id>/?lat=&lng=
    - Full menu with variants and addons
    - Branch-aware: shows correct price + availability for user's nearest branch
    - Tracks recently viewed in session
    - Queries: ~6-8 (optimized)
    """
    serializer_class = BusinessDetailSerializer
    
    def get(self, request, business_id):
        user_point = self.get_user_point(request)

        if not user_point:
            return self.point_error()
        
        try:
            business = (
                Business.objects
                .prefetch_related(
                    # Optimize MenuItem prefetch with select_related for base_item
                    Prefetch(
                        'menus__categories__items',
                        queryset=MenuItem.objects.select_related('base_item')
                    ),
                    'menus__categories__items__variant_groups__options',
                    'menus__categories__items__addon_groups__addons__base_item',
                )
                .get(id=business_id)
            )
        except Business.DoesNotExist:
            return Response(
                {"error": "Business not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Early return if business not ready
        if not business.onboarding_complete:
            return Response(
                {"error": "Business is not available yet"},
                status=status.HTTP_404_NOT_FOUND
            )
        
        branch, distance, availability_map = self._get_branch_context(
            business_id, user_point
        )
        
        # Track recently viewed
        self._track_recently_viewed(request, business_id)
        
        serializer = BusinessDetailSerializer(
            business,
            context={
                "branch": branch,
                "distance": distance,
                "availability_map": availability_map,
            }
        )
        return Response(serializer.data)
    
    def _get_branch_context(self, business_id, user_point):
        """
        Find nearest active branch and get availability map.
        Returns: (branch, distance, availability_map)
        """
        if not user_point:
            return None, None, {}

        today = timezone.localtime().weekday()

        branch = (
            Branch.objects
            .filter(
                business_id=business_id,
                is_active=True,
                is_accepting_orders=True,
                location__isnull=False,
            )
            .prefetch_related(
                Prefetch(
                    "operating_hours",
                    queryset=BranchOperatingHours.objects.filter(day=today),
                    to_attr="todays_hours"
                )
            )
            .annotate(distance=Distance("location", user_point))
            # .only('id', 'business_id')
            .order_by("distance")
            .first()
        )
        
                
        if not branch:
            return None, None, {}
        
        distance = branch.distance
        
        # Fetch all availability overrides for this branch
        availability_map = {
            av.base_item_id: av
            for av in BaseItemAvailability.objects.filter(
                branch_id=branch.id
            ).select_related('base_item')
        }
        
        return branch, distance, availability_map
    
    def _track_recently_viewed(self, request, business_id):
        """Track recently viewed businesses in session."""
        recently_viewed = request.session.get('recently_viewed', [])
        
        # Only modify session if business_id is new
        if business_id not in recently_viewed:
            recently_viewed.insert(0, business_id)
            request.session['recently_viewed'] = recently_viewed[:20]
