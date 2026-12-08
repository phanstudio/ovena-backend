from django.urls import path
from menu.views.tagging import (
    CategorySearchView,
    TagGroupListView,
)

urlpatterns = [
    # customer views
    path("categories/search/", CategorySearchView.as_view(), name="category-search"),
    path("categories/tag/list/", TagGroupListView.as_view(), name="tag-list"),
]
