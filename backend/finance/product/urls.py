
from django.urls import path

from .views import (
    ProductListCreateView,
    ProductDetailView,
    ProductKPICardView,
    ProductBatchListCreateView,
    ProductBatchDetailView,
)

urlpatterns = [

    # Product APIs
    path(
        "",
        ProductListCreateView.as_view(),
        name="product-list-create"
    ),

    path(
        "kpi/",
        ProductKPICardView.as_view(),
        name="product-kpi"
    ),

    path(
        "<int:pk>/",
        ProductDetailView.as_view(),
        name="product-detail"
    ),

    # Product Batch APIs
    path(
        "<int:product_id>/batches/",
        ProductBatchListCreateView.as_view(),
        name="product-batch-list-create"
    ),

    path(
        "batches/<int:pk>/",
        ProductBatchDetailView.as_view(),
        name="product-batch-detail"
    ),

]
