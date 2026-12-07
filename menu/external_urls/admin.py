from django.urls import path
from menu.views.tagging import (
    BusinessTagSuggestionsView,
    CategoryTagsUpdateView,
    GlobalTagDetailView,
    GlobalTagListCreateView,
    GlobalTagListView,
    NewTagSuggestionsView,
    TagGroupDetailView,
    TagGroupListCreateView,
)

urlpatterns = [
    path(
        "businesses/<int:business_id>/tag-suggestions/",
        BusinessTagSuggestionsView.as_view(),
        name="business-tag-suggestions",
    ),
    path(
        "categories/<int:category_id>/tags/",
        CategoryTagsUpdateView.as_view(),
        name="category-tags-update",
    ),
    path(
        "new-tag-suggestions/",
        NewTagSuggestionsView.as_view(),
        name="new-tag-suggestions",
    ),

    # Tag groups
    path(
        "tag-groups/",
        TagGroupListCreateView.as_view(),
        name="tag-group-list-create",
    ),
    path(
        "tag-groups/<int:pk>/",
        TagGroupDetailView.as_view(),
        name="tag-group-detail",
    ),

    # Global tags
    path(
        "global-tags/",
        GlobalTagListCreateView.as_view(),
        name="global-tag-list-create",
    ),
    path(
        "global-tags/list/",
        GlobalTagListView.as_view(),
        name="global-tag-list",
    ),
    path(
        "global-tags/<int:pk>/",
        GlobalTagDetailView.as_view(),
        name="global-tag-detail",
    ),
]
