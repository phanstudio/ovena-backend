from django.urls import path
from . import views

urlpatterns = [
    path("", views.ImageAssetListCreateView.as_view(), name="image-list-create"),
    path("presign/", views.ImagePresignView.as_view(), name="image-presign"),
    path("confirm/", views.ImageConfirmUploadView.as_view(), name="image-confirm"),
    path("<uuid:asset_id>/", views.ImageAssetDetailView.as_view(), name="image-detail"),
]
