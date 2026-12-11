# purchase_order/views.py

from decimal import Decimal

from django.db.models import Sum, Q
from django.utils import timezone

from rest_framework import generics
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.exceptions import ValidationError

from .models import PurchaseOrder
from .serializers import (
    PurchaseOrderCreateSerializer,
    PurchaseOrderListSerializer,
    VendorDropdownSerializer,
    WarehouseDropdownSerializer,
    ProductDropdownSerializer,
)

from finance.vendor.models import Vendor
from finance.warehouse.models import Warehouse
from finance.product.models import Product
from shared.pagination import CustomPagination



class PurchaseOrderCreateListView(generics.ListCreateAPIView):

    permission_classes = [IsAuthenticated]
    pagination_class = CustomPagination

    def get_queryset(self):

        user = self.request.user

        queryset = (
            PurchaseOrder.objects
            .filter(
                company=user.company
            )
            .select_related(
                "vendor",
                "created_by",
            )
            .prefetch_related(
                "items"
            )
        )

        vendor_id = self.request.query_params.get("vendor")
        status = self.request.query_params.get("status")
        receipt_status = self.request.query_params.get(
            "receipt_status"
        )
        bill_status = self.request.query_params.get(
            "bill_status"
        )
        search = self.request.query_params.get("search")

        # Date range
        from_date = self.request.query_params.get(
            "from_date"
        )
        to_date = self.request.query_params.get(
            "to_date"
        )

        # ------------------------------------------
        # Vendor filter
        # ------------------------------------------

        if vendor_id:

            if not vendor_id.isdigit():

                raise ValidationError({
                    "vendor": "Vendor must be a valid ID."
                })

            queryset = queryset.filter(
                vendor_id=vendor_id
            )

        # ------------------------------------------
        # Status filters
        # ------------------------------------------

        if status:
            queryset = queryset.filter(
                status=status
            )

        if receipt_status:
            queryset = queryset.filter(
                receipt_status=receipt_status
            )

        if bill_status:
            queryset = queryset.filter(
                bill_status=bill_status
            )

        # ------------------------------------------
        # Search
        # ------------------------------------------

        if search:

            queryset = queryset.filter(
                Q(
                    po_number__icontains=search
                )
                | Q(
                    vendor__name__icontains=search
                )
                | Q(
                    pr_reference__icontains=search
                )
            )

        # ------------------------------------------
        # ORDER DATE RANGE
        # ------------------------------------------

        if from_date:

            queryset = queryset.filter(
                order_date__gte=from_date
            )

        if to_date:

            queryset = queryset.filter(
                order_date__lte=to_date
            )

        return queryset.order_by("-created_at")
    def get_serializer_class(self):
        if self.request.method == "POST":
            return PurchaseOrderCreateSerializer

        return PurchaseOrderListSerializer

    def perform_create(self, serializer):
        serializer.save()



class PurchaseOrderDashboardView(APIView):

    permission_classes = [IsAuthenticated]

    def get(self, request):
        company = request.user.company

        queryset = PurchaseOrder.objects.filter(
            company=company
        )

        today = timezone.localdate()

        month_start = today.replace(day=1)

        total_orders = queryset.count()

        total_purchase_value = (
            queryset.aggregate(
                total=Sum("total_amount")
            )["total"]
            or Decimal("0.00")
        )

        pending_orders = queryset.filter(
            status__in=["draft", "pending", "approved", "ordered"]
        ).count()

        partially_received = queryset.filter(
            receipt_status="partially_received"
        ).count()

        completed_this_month = queryset.filter(
            status="received",
            order_date__gte=month_start,
            order_date__lte=today,
        ).count()

        return Response({
            "total_purchase_orders": total_orders,
            "total_purchase_value": str(
                total_purchase_value
            ),
            "pending_orders": pending_orders,
            "partially_received": partially_received,
            "completed_orders_this_month": (
                completed_this_month
            ),
        })

class VendorDropdownView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = VendorDropdownSerializer

    def get_queryset(self):
        return Vendor.objects.filter(
            company=self.request.user.company
        ).order_by("name")
class WarehouseDropdownView(generics.ListAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = WarehouseDropdownSerializer

    def get_queryset(self):
        return Warehouse.objects.filter(
            company=self.request.user.company
        ).order_by("warehouse_name")

class ProductDropdownView(generics.ListAPIView):

    permission_classes = [IsAuthenticated]
    serializer_class = ProductDropdownSerializer

    def get_queryset(self):
        queryset = Product.objects.filter(
            company=self.request.user.company,
            status="active",
        )

        search = self.request.query_params.get("search")

        if search:
            queryset = queryset.filter(
                Q(product_name__icontains=search)
                | Q(code__icontains=search)
                | Q(sku__icontains=search)
            )

        return queryset.order_by("product_name")


from django.db.models import ProtectedError
from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import PurchaseOrder
from .serializers import PurchaseOrderCreateSerializer


class PurchaseOrderDetailView(
    generics.RetrieveUpdateDestroyAPIView
):
    permission_classes = [IsAuthenticated]
    serializer_class = PurchaseOrderCreateSerializer

    lookup_field = "id"
    lookup_url_kwarg = "pk"

    def get_queryset(self):
        return (
            PurchaseOrder.objects
            .filter(company=self.request.user.company)
            .select_related(
                "vendor",
                "warehouse",
                "created_by",
            )
            .prefetch_related("items__product")
        )

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()

        # Avoid deleting orders that have been received or billed.
        if (
            instance.receipt_status != "pending"
            or instance.bill_status != "pending"
        ):
            return Response(
                {
                    "message": (
                        "Cannot delete a purchase order that "
                        "has received items or associated billing."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            self.perform_destroy(instance)
        except ProtectedError:
            return Response(
                {
                    "message": (
                        "This purchase order cannot be deleted "
                        "because it is referenced by other records."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        return Response(
            {
                "message": "Purchase order deleted successfully."
            },
            status=status.HTTP_200_OK,
        )

# -----------------------purchase items stock adjustments----

from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils.dateparse import parse_date

from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.exceptions import ValidationError

from .models import PurchaseItem, PurchaseStockAdjustment

from .serializers import (
    PurchaseItemListSerializer,
    PurchaseStockAdjustmentSerializer,
)

from shared.pagination import CustomPagination

# --------------------------------------------------
# PURCHASE ITEM LIST API
# --------------------------------------------------

class PurchaseItemListView(generics.ListAPIView):

    serializer_class = PurchaseItemListSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = CustomPagination

    def get_queryset(self):

        company = self.request.user.company

        # Never expose other companies' items.
        if not company:
            return PurchaseItem.objects.none()

        queryset = PurchaseItem.objects.filter(
            company=company
        ).order_by("-created_at")

        # ------------------------------------------
        # SEARCH BY ITEM NAME / DESCRIPTION / HS CODE
        # ------------------------------------------

        search = self.request.query_params.get("search")

        if search:
            queryset = queryset.filter(
                Q(item_name__icontains=search)
                | Q(description__icontains=search)
                | Q(hs_code__icontains=search)
            )

        # ------------------------------------------
        # FILTER BY STOCK STATUS
        # ------------------------------------------

        stock_status = self.request.query_params.get(
            "stock_status"
        )

        if stock_status:

            if stock_status == "out_of_stock":

                queryset = queryset.filter(
                    current_stock__lte=0
                )

            elif stock_status == "low_stock":

                queryset = queryset.filter(
                    current_stock__gt=0,
                    current_stock__lte=F("reorder_level")
                )

            elif stock_status == "in_stock":

                queryset = queryset.filter(
                    current_stock__gt=F("reorder_level")
                )

            else:
                raise ValidationError({
                    "stock_status": (
                        "Use out_of_stock, low_stock or in_stock."
                    )
                })

        # ------------------------------------------
        # FILTER BY ACTIVE / INACTIVE
        # ------------------------------------------

        is_active = self.request.query_params.get("is_active")

        if is_active is not None:

            if is_active.lower() in ["true", "1"]:
                queryset = queryset.filter(is_active=True)

            elif is_active.lower() in ["false", "0"]:
                queryset = queryset.filter(is_active=False)

            else:
                raise ValidationError({
                    "is_active": "Use true or false."
                })

        # ------------------------------------------
        # FILTER BY ITEM CREATION DATE
        # ------------------------------------------

        date_from = self.request.query_params.get("date_from")
        date_to = self.request.query_params.get("date_to")

        parsed_from = None
        parsed_to = None

        if date_from:

            parsed_from = parse_date(date_from)

            if not parsed_from:
                raise ValidationError({
                    "date_from": "Use YYYY-MM-DD format."
                })

            queryset = queryset.filter(
                created_at__date__gte=parsed_from
            )

        if date_to:

            parsed_to = parse_date(date_to)

            if not parsed_to:
                raise ValidationError({
                    "date_to": "Use YYYY-MM-DD format."
                })

            queryset = queryset.filter(
                created_at__date__lte=parsed_to
            )

        if parsed_from and parsed_to and parsed_from > parsed_to:
            raise ValidationError({
                "date_range": "date_from cannot be after date_to."
            })

        return queryset


# --------------------------------------------------
# PURCHASE ITEM STOCK UPDATE API
# --------------------------------------------------

class PurchaseItemStockUpdateView(APIView):

    permission_classes = [IsAuthenticated]

    def post(self, request, pk):

        company = request.user.company

        if not company:
            return Response(
                {
                    "detail": "User is not associated with a company."
                },
                status=status.HTTP_403_FORBIDDEN
            )

        try:

            with transaction.atomic():

                # Lock the item row to prevent concurrent
                # stock updates from overwriting each other.
                purchase_item = (
                    PurchaseItem.objects
                    .select_for_update()
                    .get(
                        pk=pk,
                        company=company
                    )
                )

                # --------------------------------------
                # VALIDATE REQUEST DATA
                # --------------------------------------

                serializer = PurchaseStockAdjustmentSerializer(
                    data=request.data
                )

                serializer.is_valid(raise_exception=True)

                validated_data = serializer.validated_data

                adjustment_type = validated_data["adjustment_type"]
                quantity = validated_data["quantity"]

                # If not supplied, retain existing reorder level.
                reorder_level = validated_data.get(
                    "reorder_level",
                    purchase_item.reorder_level
                )

                previous_stock = purchase_item.current_stock

                # --------------------------------------
                # CALCULATE NEW STOCK
                # --------------------------------------

                if adjustment_type == PurchaseStockAdjustment.STOCK_IN:

                    new_stock = previous_stock + quantity

                elif adjustment_type == PurchaseStockAdjustment.STOCK_OUT:

                    if quantity > previous_stock:
                        return Response(
                            {
                                "quantity": (
                                    f"Insufficient stock. "
                                    f"Available stock is {previous_stock}."
                                )
                            },
                            status=status.HTTP_400_BAD_REQUEST
                        )

                    new_stock = previous_stock - quantity

                else:

                    return Response(
                        {
                            "adjustment_type": "Invalid adjustment type."
                        },
                        status=status.HTTP_400_BAD_REQUEST
                    )

                # --------------------------------------
                # UPDATE PURCHASE ITEM
                # --------------------------------------

                purchase_item.current_stock = new_stock
                purchase_item.reorder_level = reorder_level

                purchase_item.save(
                    update_fields=[
                        "current_stock",
                        "reorder_level",
                        "updated_at",
                    ]
                )

                # --------------------------------------
                # CREATE STOCK ADJUSTMENT HISTORY
                # --------------------------------------

                adjustment = serializer.save(
                    purchase_item=purchase_item,
                    previous_stock=previous_stock,
                    new_stock=new_stock,
                    created_by=request.user
                )

                # --------------------------------------
                # RESPONSE
                # --------------------------------------

                return Response(
                    {
                        "message": "Stock updated successfully.",

                        "item": {
                            "id": purchase_item.id,
                            "item_name": purchase_item.item_name,
                            "current_stock": str(
                                purchase_item.current_stock
                            ),
                            "reorder_level": str(
                                purchase_item.reorder_level
                            ),
                            "stock_status": purchase_item.stock_status,
                        },

                        "adjustment": (
                            PurchaseStockAdjustmentSerializer(
                                adjustment
                            ).data
                        )
                    },
                    status=status.HTTP_200_OK
                )

        except PurchaseItem.DoesNotExist:

            return Response(
                {
                    "detail": "Purchase item not found."
                },
                status=status.HTTP_404_NOT_FOUND
            )