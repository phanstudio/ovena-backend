from django.urls import path
from menu.views.tagging import (
    BusinessTagSuggestionsView,
    CategoryTagsUpdateView,
    GlobalTagCreateView,
    NewTagSuggestionsView,
    TagGroupListCreateView,
    TagGroupDetailView,
    GlobalTagListView,
    GlobalTagDeleteView,
)

urlpatterns = [
    path("businesses/<int:business_id>/tag-suggestions/", BusinessTagSuggestionsView.as_view()),
    path("categories/<int:category_id>/tags/", CategoryTagsUpdateView.as_view()),
    path("new-tag-suggestions/", NewTagSuggestionsView.as_view()),

    # Tag groups
    path("tag-groups/",TagGroupListCreateView.as_view(),name="tag-group-list-create",),
    path("tag-groups/<int:pk>/",TagGroupDetailView.as_view(),name="tag-group-detail",),

    # Global tags
    path("global-tags/", GlobalTagCreateView.as_view()),
    path("global-tags/",GlobalTagListView.as_view(),name="global-tag-list",),
    path("global-tags/<int:pk>/",GlobalTagDeleteView.as_view(),name="global-tag-delete",),

]
