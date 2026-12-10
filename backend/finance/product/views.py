from django.db import transaction
from django.db.models import (
    F,
    Q,
    Sum,
    Count,
    Case,
    When,
    Value,
    DecimalField,
)
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django_filters import rest_framework as df_filters
from django_filters.rest_framework import DjangoFilterBackend

from rest_framework import generics, filters, status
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

from .models import Product, ProductBatch
from .serializers import (
    ProductSerializer,
    ProductBatchSerializer,
)
from .utils import sync_product_stock_from_batches

from shared.pagination import CustomPagination


class ProductFilter(df_filters.FilterSet):

    warehouse = df_filters.NumberFilter(
        method="filter_warehouse"
    )

    batch = df_filters.NumberFilter(
        method="filter_batch"
    )

    batch_number = df_filters.CharFilter(
        method="filter_batch_number"
    )

    batch_status = df_filters.CharFilter(
        method="filter_batch_status"
    )

    class Meta:
        model = Product
        fields = [
            "product_type",
            "category",
            "warehouse",
            "unit",
            "batch",
            "batch_number",
            "batch_status",
        ]

    def filter_warehouse(self, queryset, name, value):

        if value is None:
            return queryset

        batch_product_ids = ProductBatch.objects.filter(
            warehouse_id=value
        ).values("product_id")

        return queryset.filter(
            Q(warehouse_id=value) |
            Q(id__in=batch_product_ids)
        )

    def filter_batch(self, queryset, name, value):

        if value is None:
            return queryset

        batch_product_ids = ProductBatch.objects.filter(
            id=value
        ).values("product_id")

        return queryset.filter(
            id__in=batch_product_ids
        )

    def filter_batch_number(self, queryset, name, value):

        if not value:
            return queryset

        batch_product_ids = ProductBatch.objects.filter(
            batch_number__icontains=value
        ).values("product_id")

        return queryset.filter(
            id__in=batch_product_ids
        )

    def filter_batch_status(self, queryset, name, value):

        if not value:
            return queryset

        batch_product_ids = ProductBatch.objects.filter(
            status__iexact=value.strip()
        ).values("product_id")

        return queryset.filter(
            id__in=batch_product_ids
        )

def get_company_product_queryset(user, company_id=None):

    if getattr(user, "is_superadmin", False):

        if company_id:
            return Product.objects.filter(
                company_id=company_id
            )

        return Product.objects.all()

    if getattr(user, "company_id", None):

        return Product.objects.filter(
            company_id=user.company_id
        )

    return Product.objects.none()


def annotate_product_stock(queryset):

    """
    Batch stock is authoritative when a product has at least
    one batch. Otherwise use legacy current_stock.
    """

    queryset = queryset.annotate(
        batch_count=Count(
            "batches",
            distinct=True
        ),
        batch_stock=Sum(
            "batches__current_stock",
            filter=Q(batches__status="active")
        ),
    )

    queryset = queryset.annotate(
        effective_stock=Case(
            When(
                batch_count__gt=0,
                then=Coalesce(
                    F("batch_stock"),
                    Value(0)
                )
            ),
            default=F("current_stock"),
            output_field=DecimalField(
                max_digits=14,
                decimal_places=2
            )
        )
    )

    return queryset


def get_stock_counts(queryset):

    queryset = annotate_product_stock(queryset)

    products = queryset.filter(
        product_type="product"
    )

    in_stock = queryset.filter(
        Q(product_type="service") |
        (
            Q(product_type="product") &
            Q(effective_stock__gte=10) &
            Q(effective_stock__gte=F("reorder_level"))
        )
    ).count()

    low_stock = products.filter(
        effective_stock__gt=0
    ).filter(
        Q(effective_stock__lt=10) |
        Q(effective_stock__lt=F("reorder_level"))
    ).count()

    out_of_stock = products.filter(
        effective_stock__lte=0
    ).count()

    return {
        "in_stock": in_stock,
        "low_stock": low_stock,
        "out_of_stock": out_of_stock,
    }


# ---------------------------------------------------------
# PRODUCT KPI
# ---------------------------------------------------------

class ProductKPICardView(APIView):

    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Get Product KPI Card Metrics",
        description=(
            "Returns product KPI statistics using batch stock "
            "when batches exist and legacy stock otherwise."
        ),
        responses={
            200: OpenApiResponse(
                description="KPI Statistics"
            )
        }
    )
    def get(self, request, *args, **kwargs):

        base_qs = get_company_product_queryset(
            request.user,
            request.query_params.get("company")
        )

        total_products = base_qs.count()

        active_products = base_qs.filter(
            status="active"
        ).count()

        stock_counts = get_stock_counts(base_qs)

        total_categories = base_qs.filter(
            category__isnull=False
        ).values(
            "category"
        ).distinct().count()

        return Response({
            "total_products": total_products,
            "active_products": active_products,
            "in_stock": stock_counts["in_stock"],
            "low_stock": stock_counts["low_stock"],
            "out_of_stock": stock_counts["out_of_stock"],
            "total_categories": total_categories,
        })


# ---------------------------------------------------------
# PRODUCT LIST AND CREATE
# ---------------------------------------------------------

class ProductListCreateView(generics.ListCreateAPIView):

    serializer_class = ProductSerializer

    permission_classes = [IsAuthenticated]

    pagination_class = CustomPagination

    filter_backends = [
        DjangoFilterBackend,
        filters.SearchFilter,
        filters.OrderingFilter,
    ]

    filterset_class = ProductFilter

    search_fields = [
        "product_name",
        "code",
        "sku",
        "brand",
        "supplier",
        "hsn_sac_code",
        "batches__batch_number",
    ]

    ordering_fields = [
        "product_name",
        "code",
        "cost_price",
        "selling_price",
        "current_stock",
        "created_at",
    ]

    ordering = ["-created_at"]

    def get_queryset(self):

        user = self.request.user

        qs = get_company_product_queryset(
            user,
            self.request.query_params.get("company")
        )

        qs = annotate_product_stock(qs)

        status_param = (
            self.request.query_params.get("status")
            or self.request.query_params.get("stock_status")
        )

        if status_param:

            val = status_param.lower().strip()

            products = qs.filter(
                product_type="product"
            )

            if val in [
                "out_of_stock",
                "out of stock",
                "out",
                "outofstock",
            ]:

                qs = products.filter(
                    effective_stock__lte=0
                )

            elif val in [
                "low_stock",
                "low stock",
                "low",
                "lowstock",
            ]:

                qs = products.filter(
                    effective_stock__gt=0
                ).filter(
                    Q(effective_stock__lt=10) |
                    Q(effective_stock__lt=F("reorder_level"))
                )

            elif val in [
                "in_stock",
                "in stock",
                "in",
                "instock",
                "active_stock",
                "active stock",
            ]:

                qs = qs.filter(
                    Q(product_type="service") |
                    (
                        Q(product_type="product") &
                        Q(effective_stock__gte=10) &
                        Q(effective_stock__gte=F("reorder_level"))
                    )
                )

            elif val == "inactive":

                qs = qs.filter(
                    status="inactive"
                )

            elif val == "active":

                qs = qs.filter(
                    status="active"
                ).filter(
                    Q(product_type="service") |
                    (
                        Q(product_type="product") &
                        Q(effective_stock__gte=10) &
                        Q(effective_stock__gte=F("reorder_level"))
                    )
                )

        return (
            qs.select_related(
                "company",
                "category",
                "sub_category",
                "warehouse",
                "created_by",
            )
            .prefetch_related("batches__warehouse")
            .distinct()
        )

    def perform_create(self, serializer):

        user = self.request.user

        company = getattr(
            user,
            "company",
            None
        )

        serializer.save(
            company=company,
            created_by=user
        )

    @extend_schema(
        summary="List Products & Services",
        description=(
            "Retrieves products with batch-wise stock information "
            "and KPI counters."
        ),
        parameters=[
            OpenApiParameter(
                name="status",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description=(
                    "Filter by in_stock, low_stock, "
                    "out_of_stock, active or inactive."
                ),
                enum=[
                    "in_stock",
                    "low_stock",
                    "out_of_stock",
                    "active",
                    "inactive",
                ],
            ),
            OpenApiParameter(
                name="stock_status",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter by stock status.",
                enum=[
                    "in_stock",
                    "low_stock",
                    "out_of_stock",
                ],
            ),

            OpenApiParameter(
                name="batch",
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
                description="Filter products by batch ID."
            ),
            OpenApiParameter(
                name="batch_number",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter products by batch number (partial match)."
            ),
            OpenApiParameter(
                name="batch_status",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Filter products by batch status.",
                enum=["active", "closed", "expired"]
            ),
        ],
        responses={
            200: ProductSerializer(many=True)
        }
    )
    def get(self, request, *args, **kwargs):

        return super().get(
            request,
            *args,
            **kwargs
        )

    @extend_schema(
        summary="Add New Product / Service",
        description=(
            "Creates a product or service. Products can include "
            "multiple initial batches."
        ),
        request=ProductSerializer,
        responses={
            201: ProductSerializer,
            400: OpenApiResponse(
                description="Validation Error"
            ),
        }
    )
    def post(self, request, *args, **kwargs):

        return super().post(
            request,
            *args,
            **kwargs
        )

    def list(self, request, *args, **kwargs):

        queryset = self.filter_queryset(
            self.get_queryset()
        )

        base_qs = get_company_product_queryset(
            request.user,
            request.query_params.get("company")
        )

        total_products = base_qs.count()

        active_products = base_qs.filter(
            status="active"
        ).count()

        stock_counts = get_stock_counts(base_qs)

        total_categories = base_qs.filter(
            category__isnull=False
        ).values(
            "category"
        ).distinct().count()

        page = self.paginate_queryset(queryset)

        if page is not None:

            serializer = self.get_serializer(
                page,
                many=True
            )

            response = self.get_paginated_response(
                serializer.data
            )

            response.data["total_products"] = total_products
            response.data["active_products"] = active_products

            response.data["in_stock"] = stock_counts["in_stock"]
            response.data["low_stock"] = stock_counts["low_stock"]
            response.data["out_of_stock"] = stock_counts["out_of_stock"]

            response.data["total_categories"] = total_categories

            return response

        serializer = self.get_serializer(
            queryset,
            many=True
        )

        return Response({
            "results": serializer.data,
            "total_products": total_products,
            "active_products": active_products,
            "in_stock": stock_counts["in_stock"],
            "low_stock": stock_counts["low_stock"],
            "out_of_stock": stock_counts["out_of_stock"],
            "total_categories": total_categories,
        })


# ---------------------------------------------------------
# PRODUCT DETAIL
# ---------------------------------------------------------

class ProductDetailView(generics.RetrieveUpdateDestroyAPIView):

    serializer_class = ProductSerializer

    permission_classes = [IsAuthenticated]

    def get_queryset(self):

        user = self.request.user

        if getattr(user, "is_superadmin", False):

            qs = Product.objects.all()

        elif getattr(user, "company_id", None):

            qs = Product.objects.filter(
                company_id=user.company_id
            )

        else:

            qs = Product.objects.none()

        return (
            qs.select_related(
                "company",
                "category",
                "sub_category",
                "warehouse",
                "created_by",
            )
            .prefetch_related("batches__warehouse")
            .distinct()
        )

    @extend_schema(
        summary="Get Product Details",
        responses={
            200: ProductSerializer,
            404: OpenApiResponse(
                description="Product Not Found"
            ),
        }
    )
    def get(self, request, *args, **kwargs):

        return super().get(
            request,
            *args,
            **kwargs
        )

    @extend_schema(
        summary="Edit/Update Product",
        request=ProductSerializer,
        responses={
            200: ProductSerializer,
            400: OpenApiResponse(
                description="Validation Error"
            ),
            404: OpenApiResponse(
                description="Product Not Found"
            ),
        }
    )
    def put(self, request, *args, **kwargs):

        return super().put(
            request,
            *args,
            **kwargs
        )

    @extend_schema(
        summary="Edit/Update Product (Partial)",
        request=ProductSerializer,
        responses={
            200: ProductSerializer,
            400: OpenApiResponse(
                description="Validation Error"
            ),
            404: OpenApiResponse(
                description="Product Not Found"
            ),
        }
    )
    def patch(self, request, *args, **kwargs):

        return super().patch(
            request,
            *args,
            **kwargs
        )

    @extend_schema(
        summary="Delete Product",
        responses={
            204: OpenApiResponse(
                description="No Content"
            ),
            404: OpenApiResponse(
                description="Product Not Found"
            ),
        }
    )
    def delete(self, request, *args, **kwargs):

        return super().delete(
            request,
            *args,
            **kwargs
        )


# ---------------------------------------------------------
# PRODUCT BATCH LIST / CREATE
# ---------------------------------------------------------

class ProductBatchListCreateView(generics.ListCreateAPIView):

    serializer_class = ProductBatchSerializer

    permission_classes = [IsAuthenticated]

    def get_product(self):

        user = self.request.user

        if getattr(user, "is_superadmin", False):

            product_qs = Product.objects.all()

        elif getattr(user, "company_id", None):

            product_qs = Product.objects.filter(
                company_id=user.company_id
            )

        else:

            product_qs = Product.objects.none()

        return get_object_or_404(
            product_qs,
            pk=self.kwargs["product_id"]
        )

    def get_queryset(self):

        product = self.get_product()

        return ProductBatch.objects.filter(
            product=product
        ).select_related(
            "product",
            "warehouse"
        )

    @transaction.atomic
    def create(self, request, *args, **kwargs):

        product = self.get_product()

        if product.product_type == "service":

            raise ValidationError({
                "product":
                "Batches cannot be created for a service."
            })

        serializer = self.get_serializer(
            data=request.data,
            context={
                **self.get_serializer_context(),
                "product": product
            }
        )

        serializer.is_valid(
            raise_exception=True
        )

        batch = serializer.save(
            product=product,
            created_by=request.user
        )

        sync_product_stock_from_batches(product)

        response_serializer = self.get_serializer(
            batch
        )

        return Response(
            response_serializer.data,
            status=status.HTTP_201_CREATED
        )


# ---------------------------------------------------------
# PRODUCT BATCH DETAIL / UPDATE
# ---------------------------------------------------------

class ProductBatchDetailView(generics.RetrieveUpdateAPIView):

    serializer_class = ProductBatchSerializer

    permission_classes = [IsAuthenticated]

    def get_queryset(self):

        user = self.request.user

        if getattr(user, "is_superadmin", False):

            qs = ProductBatch.objects.all()

        elif getattr(user, "company_id", None):

            qs = ProductBatch.objects.filter(
                product__company_id=user.company_id
            )

        else:

            qs = ProductBatch.objects.none()

        return qs.select_related(
            "product",
            "warehouse"
        )

    @transaction.atomic
    def update(self, request, *args, **kwargs):

        partial = kwargs.pop(
            "partial",
            False
        )

        instance = self.get_object()

        serializer = self.get_serializer(
            instance,
            data=request.data,
            partial=partial
        )

        serializer.is_valid(
            raise_exception=True
        )

        serializer.save()

        sync_product_stock_from_batches(instance.product)

        return Response(
            serializer.data
        )
