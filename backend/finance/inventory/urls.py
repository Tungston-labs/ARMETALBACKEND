from django.urls import path
from .views import (
    InventoryListView,
    InventoryKPICardView,
    StockAdjustmentListCreateView,
    StockAdjustmentDetailView,
    StockAdjustmentOptionsView,
)

urlpatterns = [
    path("", InventoryListView.as_view(), name="inventory-list"),
    path("kpi/", InventoryKPICardView.as_view(), name="inventory-kpi"),
    path("adjustments/", StockAdjustmentListCreateView.as_view(), name="stock-adjustment-list-create"),
    path(
        "adjustments/products/<int:product_id>/options/",
        StockAdjustmentOptionsView.as_view(),
        name="stock-adjustment-options",
    ),
    path("adjustments/<int:pk>/", StockAdjustmentDetailView.as_view(), name="stock-adjustment-detail"),
]
