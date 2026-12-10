# 
from decimal import Decimal

from django.db import transaction
from django.db.models import (
    F,
    Q,
    Sum,
    Case,
    When,
    Value,
    Exists,
    OuterRef,
    Subquery,
    ExpressionWrapper,
    DecimalField,
)
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404

from django_filters import rest_framework as df_filters
from django_filters.rest_framework import DjangoFilterBackend

from rest_framework import generics, filters
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.exceptions import ValidationError

from drf_spectacular.utils import (
    extend_schema,
    OpenApiResponse,
    OpenApiParameter,
    OpenApiTypes,
)

from finance.product.models import Product, ProductBatch
from finance.product.views import get_company_product_queryset
from finance.warehouse.models import Warehouse
from shared.pagination import CustomPagination

from .models import StockAdjustment
from .serializers import (
    InventoryListSerializer,
    StockAdjustmentOptionsQuerySerializer,
    StockAdjustmentOptionsSerializer,
    StockAdjustmentSerializer,
)


# ============================================================
# COMMON HELPER: BATCH-AWARE STOCK CALCULATIONS
# ============================================================

def with_batch_stock(queryset):

    batch_exists = ProductBatch.objects.filter(
        product_id=OuterRef("pk")
    )

    batch_stock = (
        ProductBatch.objects
        .filter(
            product_id=OuterRef("pk"),
            status="active",
        )
        .values("product_id")
        .annotate(total=Sum("current_stock"))
        .values("total")[:1]
    )

    batch_reserved = (
        ProductBatch.objects
        .filter(
            product_id=OuterRef("pk"),
            status="active",
        )
        .values("product_id")
        .annotate(total=Sum("reserved_qty"))
        .values("total")[:1]
    )

    batch_value = (
        ProductBatch.objects
        .filter(
            product_id=OuterRef("pk"),
            status="active",
        )
        .values("product_id")
        .annotate(
            total=Sum(
                ExpressionWrapper(
                    F("current_stock") * F("cost_price"),
                    output_field=DecimalField(
                        max_digits=18,
                        decimal_places=2,
                    ),
                )
            )
        )
        .values("total")[:1]
    )

    return queryset.annotate(
        has_batches=Exists(batch_exists),

        batch_stock_value=Subquery(
            batch_stock,
            output_field=DecimalField(
                max_digits=18,
                decimal_places=2,
            ),
        ),

        batch_reserved_value=Subquery(
            batch_reserved,
            output_field=DecimalField(
                max_digits=18,
                decimal_places=2,
            ),
        ),

        batch_inventory_value=Subquery(
            batch_value,
            output_field=DecimalField(
                max_digits=18,
                decimal_places=2,
            ),
        ),

    ).annotate(

        effective_current_stock=Case(
            When(
                has_batches=True,
                then=Coalesce(
                    F("batch_stock_value"),
                    Value(Decimal("0.00")),
                ),
            ),
            default=F("current_stock"),
            output_field=DecimalField(
                max_digits=18,
                decimal_places=2,
            ),
        ),

        effective_reserved_qty=Case(
            When(
                has_batches=True,
                then=Coalesce(
                    F("batch_reserved_value"),
                    Value(Decimal("0.00")),
                ),
            ),
            default=F("reserved_qty"),
            output_field=DecimalField(
                max_digits=18,
                decimal_places=2,
            ),
        ),

        effective_inventory_value=Case(
            When(
                has_batches=True,
                then=Coalesce(
                    F("batch_inventory_value"),
                    Value(Decimal("0.00")),
                ),
            ),
            default=ExpressionWrapper(
                F("current_stock") * F("cost_price"),
                output_field=DecimalField(
                    max_digits=18,
                    decimal_places=2,
                ),
            ),
            output_field=DecimalField(
                max_digits=18,
                decimal_places=2,
            ),
        ),
    )


# ============================================================
# INVENTORY FILTER
# ============================================================

class InventoryFilter(df_filters.FilterSet):

    warehouse = df_filters.NumberFilter(
        method="filter_warehouse"
    )

    class Meta:
        model = Product
        fields = ["category", "warehouse"]

    def filter_warehouse(self, queryset, name, value):

        if value is None:
            return queryset

        batch_product_ids = (
            ProductBatch.objects
            .filter(warehouse_id=value)
            .values("product_id")
        )

        return queryset.filter(
            Q(warehouse_id=value)
            | Q(id__in=batch_product_ids)
        )


# ============================================================
# INVENTORY KPI
# ============================================================

class InventoryKPICardView(APIView):

    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Get Inventory KPI Metrics",
        description=(
            "Returns total stock items, in-stock items, "
            "low-stock items, out-of-stock items and "
            "total inventory cost value."
        ),
        responses={
            200: OpenApiResponse(
                description="Inventory KPI Statistics"
            )
        },
    )
    def get(self, request, *args, **kwargs):

        user = request.user

        if getattr(user, "is_superadmin", False):

            company_id = request.query_params.get("company")

            base_qs = Product.objects.filter(
                product_type="product"
            )

            if company_id:
                base_qs = base_qs.filter(
                    company_id=company_id
                )

        elif getattr(user, "company_id", None):

            base_qs = Product.objects.filter(
                company_id=user.company_id,
                product_type="product",
            )

        else:
            base_qs = Product.objects.none()

        base_qs = with_batch_stock(base_qs)

        total_stock_items = base_qs.count()

        in_stock = base_qs.filter(
            effective_current_stock__gt=0
        ).count()

        low_stock = base_qs.filter(
            effective_current_stock__gt=0
        ).filter(
            Q(effective_current_stock__lt=10)
            | Q(
                effective_current_stock__lt=F("reorder_level")
            )
        ).count()

        out_of_stock = base_qs.filter(
            effective_current_stock__lte=0
        ).count()

        total_inventory_value = (
            base_qs.aggregate(
                total_val=Sum("effective_inventory_value")
            )["total_val"]
            or Decimal("0.00")
        )

        return Response({
            "total_stock_items": total_stock_items,
            "in_stock": in_stock,
            "low_stock": low_stock,
            "out_of_stock": out_of_stock,
            "total_inventory_value": total_inventory_value,
        })


# ============================================================
# INVENTORY LIST
# ============================================================

class InventoryListView(generics.ListAPIView):

    serializer_class = InventoryListSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = CustomPagination

    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    ]

    filterset_class = InventoryFilter

    search_fields = [
        "product_name",
        "code",
        "sku",
        "brand",
        "batches__batch_number",
    ]

    ordering_fields = [
        "product_name",
        "code",
        "current_stock",
        "reorder_level",
        "updated_at",
    ]

    ordering = ["-updated_at"]

    def get_queryset(self):

        user = self.request.user

        if getattr(user, "is_superadmin", False):

            company_id = self.request.query_params.get("company")

            qs = Product.objects.filter(
                product_type="product"
            )

            if company_id:
                qs = qs.filter(
                    company_id=company_id
                )

        elif getattr(user, "company_id", None):

            qs = Product.objects.filter(
                company_id=user.company_id,
                product_type="product",
            )

        else:
            return Product.objects.none()

        product_param = self.request.query_params.get(
            "product"
        )

        if product_param:
            qs = qs.filter(id=product_param)

        # Annotate stock BEFORE applying stock-status filters.
        qs = with_batch_stock(qs)

        stock_status = self.request.query_params.get(
            "stock_status"
        )

        if stock_status:

            val = stock_status.lower().strip()

            if val in [
                "out_of_stock",
                "out",
                "out of stock",
            ]:

                qs = qs.filter(
                    effective_current_stock__lte=0
                )

            elif val in [
                "low_stock",
                "low",
                "low stock",
            ]:

                qs = qs.filter(
                    effective_current_stock__gt=0
                ).filter(
                    Q(effective_current_stock__lt=10)
                    | Q(
                        effective_current_stock__lt=F(
                            "reorder_level"
                        )
                    )
                )

            elif val in [
                "in_stock",
                "in",
                "in stock",
                "active_stock",
                "active stock",
                "active",
            ]:

                qs = qs.filter(
                    effective_current_stock__gt=0
                )

        start_date = self.request.query_params.get(
            "start_date"
        )

        end_date = self.request.query_params.get(
            "end_date"
        )

        if start_date:
            qs = qs.filter(
                updated_at__date__gte=start_date
            )

        if end_date:
            qs = qs.filter(
                updated_at__date__lte=end_date
            )

        return (
            qs.select_related(
                "company",
                "category",
                "warehouse",
            )
            .distinct()
        )

    @extend_schema(
        summary="List Inventory Items",
        description=(
            "Retrieves paginated inventory items with "
            "search, warehouse, category and stock-status filters."
        ),
        parameters=[
            OpenApiParameter(
                name="stock_status",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Filter by in_stock, low_stock or out_of_stock."
                ),
                enum=[
                    "in_stock",
                    "low_stock",
                    "out_of_stock",
                ],
            ),
        ],
        responses={
            200: InventoryListSerializer(many=True)
        },
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def list(self, request, *args, **kwargs):

        base_qs = self.get_queryset()

        queryset = self.filter_queryset(base_qs)

        total_stock_items = base_qs.count()

        in_stock = base_qs.filter(
            effective_current_stock__gt=0
        ).count()

        low_stock = base_qs.filter(
            effective_current_stock__gt=0
        ).filter(
            Q(effective_current_stock__lt=10)
            | Q(
                effective_current_stock__lt=F("reorder_level")
            )
        ).count()

        out_of_stock = base_qs.filter(
            effective_current_stock__lte=0
        ).count()

        total_inventory_value = (
            base_qs.aggregate(
                total_val=Sum("effective_inventory_value")
            )["total_val"]
            or Decimal("0.00")
        )

        page = self.paginate_queryset(queryset)

        if page is not None:

            serializer = self.get_serializer(
                page,
                many=True,
            )

            response = self.get_paginated_response(
                serializer.data
            )

            response.data["total_stock_items"] = (
                total_stock_items
            )

            response.data["in_stock"] = in_stock

            response.data["low_stock"] = low_stock

            response.data["out_of_stock"] = out_of_stock

            response.data["total_inventory_value"] = (
                total_inventory_value
            )

            return response

        serializer = self.get_serializer(
            queryset,
            many=True,
        )

        return Response({
            "results": serializer.data,
            "total_stock_items": total_stock_items,
            "in_stock": in_stock,
            "low_stock": low_stock,
            "out_of_stock": out_of_stock,
            "total_inventory_value": total_inventory_value,
        })


class StockAdjustmentOptionsView(generics.GenericAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = StockAdjustmentOptionsSerializer

    @extend_schema(
        summary="Get Warehouse and Batch Options for a Stock Adjustment",
        description=(
            "Returns warehouses for the selected product. Pass a warehouse ID "
            "to also list that product's active batches in the warehouse."
        ),
        parameters=[StockAdjustmentOptionsQuerySerializer],
        responses={200: StockAdjustmentOptionsSerializer},
    )
    def get(self, request, product_id):
        params = StockAdjustmentOptionsQuerySerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        warehouse_id = params.validated_data.get("warehouse")

        products = get_company_product_queryset(request.user).filter(product_type="product")
        product = get_object_or_404(products, pk=product_id)
        batch_required = product.batches.exists()
        warehouses = Warehouse.objects.filter(company_id=product.company_id)
        batches = ProductBatch.objects.none()

        if batch_required:
            active_batches = product.batches.filter(
                status="active",
                warehouse__company_id=product.company_id,
            )
            warehouses = warehouses.filter(pk__in=active_batches.values("warehouse_id"))
            if warehouse_id is not None:
                batches = active_batches.filter(warehouse_id=warehouse_id).select_related(
                    "product", "warehouse"
                )
        else:
            warehouses = warehouses.filter(pk=product.warehouse_id)

        serializer = self.get_serializer({
            "warehouses": warehouses,
            "batches": batches,
            "batch_required": batch_required,
        })
        return Response(serializer.data)


# ============================================================
# STOCK ADJUSTMENT LIST + CREATE
# ============================================================

class StockAdjustmentListCreateView(
    generics.ListCreateAPIView
):

    serializer_class = StockAdjustmentSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = CustomPagination

    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    ]

    filterset_fields = [
        "product",
        "warehouse",
        "batch",
        "adjustment_type",
        "reason",
    ]

    search_fields = [
        "code",
        "sku",
        "reason",
        "reference_document",
        "product__product_name",
        "batch__batch_number",
    ]

    ordering_fields = [
        "created_at",
        "adjustment_date",
        "adjustment_quantity",
    ]

    ordering = ["-created_at"]

    def get_queryset(self):

        user = self.request.user

        if getattr(user, "is_superadmin", False):

            company_id = self.request.query_params.get(
                "company"
            )

            qs = StockAdjustment.objects.all()

            if company_id:
                qs = qs.filter(
                    company_id=company_id
                )

        elif getattr(user, "company_id", None):

            qs = StockAdjustment.objects.filter(
                company_id=user.company_id
            )

        else:
            qs = StockAdjustment.objects.none()

        return qs.select_related(
            "company",
            "product",
            "warehouse",
            "batch",
            "created_by",
        )

    def perform_create(self, serializer):

        with transaction.atomic():

            product = serializer.validated_data["product"]

            batch = serializer.validated_data.get("batch")

            # Lock the product while processing the adjustment.
            product = Product.objects.select_for_update().get(
                pk=product.pk
            )

            adjustment_type = str(
                serializer.validated_data.get(
                    "adjustment_type",
                    "add_stock",
                )
            ).lower().strip()

            quantity = Decimal(
                str(
                    serializer.validated_data[
                        "adjustment_quantity"
                    ]
                )
            )

            add_types = [
                "add_stock",
                "addition",
                "increase",
                "add stock",
            ]

            reduce_types = [
                "reduce_stock",
                "remove_stock",
                "subtraction",
                "decrease",
                "reduce stock",
                "remove stock",
            ]

            exact_types = [
                "set_exact_quantity",
                "set_exact",
                "set exact quantity",
            ]

            # ------------------------------------------------
            # BATCH-MANAGED PRODUCT
            # ------------------------------------------------

            if batch:

                batch = (
                    ProductBatch.objects
                    .select_for_update()
                    .get(
                        pk=batch.pk,
                        product=product,
                    )
                )

                if batch.status != "active":
                    raise ValidationError({
                        "batch": (
                            "Only active batches can be adjusted."
                        )
                    })

                current_qty = Decimal(
                    str(batch.current_stock)
                )

                if adjustment_type in add_types:

                    new_qty = current_qty + quantity

                elif adjustment_type in reduce_types:

                    if quantity > current_qty:
                        raise ValidationError({
                            "adjustment_quantity": (
                                f"Cannot reduce by {quantity}. "
                                f"Available batch stock is "
                                f"{current_qty}."
                            )
                        })

                    new_qty = current_qty - quantity

                elif adjustment_type in exact_types:

                    new_qty = quantity

                else:
                    raise ValidationError({
                        "adjustment_type": (
                            "Invalid adjustment type."
                        )
                    })

                batch.current_stock = new_qty

                batch.save(
                    update_fields=[
                        "current_stock",
                        "updated_at",
                    ]
                )

                warehouse = batch.warehouse

            # ------------------------------------------------
            # LEGACY PRODUCT WITHOUT BATCHES
            # ------------------------------------------------

            else:

                if product.batches.exists():
                    raise ValidationError({
                        "batch": (
                            "Please select a batch for this product."
                        )
                    })

                current_qty = Decimal(
                    str(product.current_stock)
                )

                if adjustment_type in add_types:

                    new_qty = current_qty + quantity

                elif adjustment_type in reduce_types:

                    if quantity > current_qty:
                        raise ValidationError({
                            "adjustment_quantity": (
                                f"Cannot reduce by {quantity}. "
                                f"Available stock is {current_qty}."
                            )
                        })

                    new_qty = current_qty - quantity

                elif adjustment_type in exact_types:

                    new_qty = quantity

                else:
                    raise ValidationError({
                        "adjustment_type": (
                            "Invalid adjustment type."
                        )
                    })

                product.current_stock = new_qty

                product.save(
                    update_fields=[
                        "current_stock",
                        "updated_at",
                    ]
                )

                warehouse = serializer.validated_data.get(
                    "warehouse"
                )

            # ------------------------------------------------
            # SAVE ADJUSTMENT AUDIT RECORD
            # ------------------------------------------------

            serializer.save(
                company=product.company,
                warehouse=warehouse,
                created_by=self.request.user,
                current_available_qty=current_qty,
                adjusted_stock=new_qty,
            )

    @extend_schema(
        summary="List Stock Adjustments",
        description=(
            "Retrieves stock adjustment audit logs "
            "for the company."
        ),
        responses={
            200: StockAdjustmentSerializer(many=True)
        },
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        summary="Create Stock Adjustment",
        description=(
            "Creates a stock adjustment and updates "
            "the selected batch or legacy product stock."
        ),
        request=StockAdjustmentSerializer,
        responses={
            201: StockAdjustmentSerializer,
            400: OpenApiResponse(
                description="Validation Error"
            ),
        },
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


# ============================================================
# STOCK ADJUSTMENT DETAIL - READ ONLY
# ============================================================

class StockAdjustmentDetailView(generics.RetrieveAPIView):

    serializer_class = StockAdjustmentSerializer
    permission_classes = [IsAuthenticated]

    http_method_names = [
        "get",
        "head",
        "options",
    ]

    def get_queryset(self):

        user = self.request.user

        if getattr(user, "is_superadmin", False):

            qs = StockAdjustment.objects.all()

        elif getattr(user, "company_id", None):

            qs = StockAdjustment.objects.filter(
                company_id=user.company_id
            )

        else:

            qs = StockAdjustment.objects.none()

        return qs.select_related(
            "company",
            "product",
            "warehouse",
            "batch",
            "created_by",
        )

    @extend_schema(
        summary="Get Stock Adjustment Details",
        description=(
            "Retrieves a stock adjustment record by ID."
        ),
        responses={
            200: StockAdjustmentSerializer,
            404: OpenApiResponse(
                description="Stock Adjustment Not Found"
            ),
        },
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)
