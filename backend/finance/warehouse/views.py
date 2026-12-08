from django.db.models.deletion import ProtectedError
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    OpenApiTypes,
    extend_schema,
)
from rest_framework import filters, generics, status
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from shared.pagination import CustomPagination

from .excel_stock import (
    build_stock_upload_template_response,
    process_stock_upload_excel,
)
from .filters import WarehouseFilter
from .serializers import (
    WarehouseDetailSerializer,
    WarehouseSerializer,
)
from .utils import (
    ZERO_DECIMAL,
    annotate_warehouse_queryset,
    build_warehouse_export_response,
    calculate_warehouse_kpis,
    compute_warehouse_product_stats_bulk,
    get_scoped_warehouse_queryset,
    resolve_request_company,
)


class WarehouseKPICardView(APIView):
    """
    API view to retrieve KPI card metrics for Warehouses:
    Total Warehouses, Total Stock Value, Active Warehouses, Inactive Warehouses,
    Average Capacity Used (%), and Near Full Capacity count.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Get Warehouse KPI Card Metrics",
        description="Returns KPI card statistics for warehouses under the authenticated user's company.",
        responses={200: OpenApiResponse(description="Warehouse KPI Statistics")},
    )
    def get(self, request, *args, **kwargs):
        scoped_qs = get_scoped_warehouse_queryset(request)
        company = resolve_request_company(request)
        return Response(calculate_warehouse_kpis(scoped_qs, company=company))


class WarehouseQueryMixin:
    """
    Shared queryset, filtering, searching, and ordering configuration for
    warehouse list and export endpoints.
    """

    serializer_class = WarehouseSerializer
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_class = WarehouseFilter
    search_fields = [
        "warehouse_name",
        "code",
        "manager",
        "city",
        "country",
        "phone_number",
        "email",
    ]
    ordering_fields = [
        "warehouse_name",
        "code",
        "created_at",
        "status",
        "city",
        "manager",
        "total_units",
        "stock_value",
    ]
    ordering = ["-created_at"]

    def get_queryset(self):
        return annotate_warehouse_queryset(get_scoped_warehouse_queryset(self.request))


class WarehouseListCreateView(WarehouseQueryMixin, generics.ListCreateAPIView):
    """
    API view to list all warehouses or create a new warehouse for the authenticated user's company.
    Supports `?export=csv` / `?export=xlsx` for exporting filtered rows.
    """

    pagination_class = CustomPagination

    def perform_create(self, serializer):
        company = resolve_request_company(self.request)
        if not company:
            raise DRFValidationError({"company": "User is not associated with a company."})
        instance = serializer.save(company=company, created_by=self.request.user)
        instance.total_units = ZERO_DECIMAL
        instance.stock_value = ZERO_DECIMAL
        instance.total_products = 0
        instance.low_stock_products = 0
        instance.out_of_stock_products = 0

    @extend_schema(
        summary="List Warehouses",
        description=(
            "Retrieves a paginated list of warehouses for the authenticated company, "
            "along with overall KPI statistics. Pass `?export=csv` or `?export=xlsx` to download."
        ),
        parameters=[
            OpenApiParameter(
                name="export",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Set to 'csv' or 'xlsx' to export matching warehouses.",
                enum=["csv", "xlsx", "excel", "true", "1"],
            ),
            OpenApiParameter(
                name="near_full",
                type=OpenApiTypes.BOOL,
                location=OpenApiParameter.QUERY,
                description="Filter warehouses near full capacity (>= 80%).",
            ),
        ],
        responses={200: WarehouseSerializer(many=True)},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        summary="Add New Warehouse",
        description="Creates a new warehouse under the user's company.",
        request=WarehouseSerializer,
        responses={
            201: WarehouseSerializer,
            400: OpenApiResponse(description="Validation Error (e.g. duplicate warehouse code)"),
        },
    )
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)

    def list(self, request, *args, **kwargs):
        export_param = (request.query_params.get("export") or "").lower().strip()
        queryset = self.filter_queryset(self.get_queryset())

        if export_param in ("1", "true", "csv", "excel", "xlsx"):
            fmt = "xlsx" if export_param == "xlsx" else "csv"
            return build_warehouse_export_response(queryset, export_format=fmt)

        kpis = calculate_warehouse_kpis(
            get_scoped_warehouse_queryset(request),
            company=resolve_request_company(request),
        )

        page = self.paginate_queryset(queryset)
        if page is not None:
            stats_by_wh = compute_warehouse_product_stats_bulk([wh.id for wh in page])
            for wh in page:
                wh_stats = stats_by_wh.get(wh.id)
                if wh_stats:
                    wh.total_products = wh_stats["total_products"]
                    wh.low_stock_products = wh_stats["low_stock_products"]
                    wh.out_of_stock_products = wh_stats["out_of_stock_products"]
            serializer = self.get_serializer(page, many=True)
            response = self.get_paginated_response(serializer.data)
            response.data.update(kpis)
            return response

        items = list(queryset)
        stats_by_wh = compute_warehouse_product_stats_bulk([wh.id for wh in items])
        for wh in items:
            wh_stats = stats_by_wh.get(wh.id)
            if wh_stats:
                wh.total_products = wh_stats["total_products"]
                wh.low_stock_products = wh_stats["low_stock_products"]
                wh.out_of_stock_products = wh_stats["out_of_stock_products"]
        serializer = self.get_serializer(items, many=True)
        return Response({
            "results": serializer.data,
            **kpis,
        })


class WarehouseExportView(WarehouseQueryMixin, generics.GenericAPIView):
    """
    API view to export filtered warehouses as CSV (default) or XLSX.
    """

    @extend_schema(
        summary="Export Warehouses",
        description="Exports filtered warehouse rows as a downloadable CSV or XLSX file.",
        parameters=[
            OpenApiParameter(
                name="export",
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
                description="Export file format: 'csv' (default) or 'xlsx'.",
                enum=["csv", "xlsx"],
            ),
        ],
        responses={200: OpenApiResponse(description="Downloadable CSV/XLSX file")},
    )
    def get(self, request, *args, **kwargs):
        fmt = (
            request.query_params.get("export")
            or request.query_params.get("file_format")
            or "csv"
        ).lower().strip()
        if fmt not in ("csv", "xlsx"):
            fmt = "csv"
        queryset = self.filter_queryset(self.get_queryset())
        return build_warehouse_export_response(queryset, export_format=fmt)


class WarehouseStockTemplateView(APIView):
    """
    Downloads the .xlsx template for bulk warehouse stock upload
    with columns: Product code, Item, Warehouse, Batch, Qty.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Download Stock Upload Excel Template",
        description=(
            "Downloads an .xlsx template with columns (Product code, Item, Warehouse, Batch, Qty) "
            "and a Reference sheet listing company warehouses and products."
        ),
        responses={200: OpenApiResponse(description="Downloadable XLSX template")},
    )
    def get(self, request, *args, **kwargs):
        company = resolve_request_company(request)
        if not company:
            raise DRFValidationError({"company": "User is not associated with a company."})
        return build_stock_upload_template_response(company)


class WarehouseStockUploadView(APIView):
    """
    Uploads an Excel (.xlsx) workbook to bulk create/update product stock
    across one or multiple warehouses and batches.
    """

    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        summary="Upload Stock from Excel",
        description=(
            "Bulk creates/updates product stock across warehouses and batches from an uploaded "
            "Excel file containing columns: Product code, Item, Warehouse, Batch, Qty."
        ),
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "file": {
                        "type": "string",
                        "format": "binary",
                        "description": "Excel file (.xlsx) containing columns: Product code, Item, Warehouse, Batch, Qty",
                    },
                    "mode": {
                        "type": "string",
                        "enum": ["update", "add"],
                        "default": "update",
                        "description": "Use 'update' (default) to set stock per (product, warehouse, batch) or 'add' to increment existing batch stock.",
                    },
                },
                "required": ["file"],
            }
        },
        responses={
            200: OpenApiResponse(description="Stock upload summary"),
            400: OpenApiResponse(description="Validation error in file or rows"),
        },
    )
    def post(self, request, *args, **kwargs):
        company = resolve_request_company(request)
        if not company:
            raise DRFValidationError({"company": "User is not associated with a company."})

        file_obj = (
            request.FILES.get("file")
            or request.FILES.get("excel_file")
            or next(iter(request.FILES.values()), None)
        )
        if not file_obj:
            raise DRFValidationError({"file": "Please attach an Excel file under 'file'."})

        mode = (
            request.data.get("mode")
            or request.query_params.get("mode")
            or "update"
        ).strip().lower()
        if mode not in ("update", "add"):
            raise DRFValidationError({"mode": "Invalid mode. Choose 'update' or 'add'."})

        result = process_stock_upload_excel(
            file_obj=file_obj,
            company=company,
            user=request.user,
            mode=mode,
        )
        return Response(result, status=status.HTTP_200_OK)


class WarehouseDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    API view to retrieve, edit (PUT/PATCH), or delete a warehouse by ID.
    """

    serializer_class = WarehouseDetailSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        return annotate_warehouse_queryset(get_scoped_warehouse_queryset(self.request))

    @extend_schema(
        summary="Get Warehouse Details",
        description="Retrieves the detailed information of a specific warehouse by ID.",
        responses={200: WarehouseSerializer, 404: OpenApiResponse(description="Warehouse Not Found")},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    @extend_schema(
        summary="Edit/Update Warehouse (Full)",
        description="Updates all fields of an existing warehouse.",
        request=WarehouseSerializer,
        responses={
            200: WarehouseSerializer,
            400: OpenApiResponse(description="Validation Error"),
            404: OpenApiResponse(description="Warehouse Not Found"),
        },
    )
    def put(self, request, *args, **kwargs):
        return super().put(request, *args, **kwargs)

    @extend_schema(
        summary="Edit/Update Warehouse (Partial)",
        description="Partially updates fields of an existing warehouse.",
        request=WarehouseSerializer,
        responses={
            200: WarehouseSerializer,
            400: OpenApiResponse(description="Validation Error"),
            404: OpenApiResponse(description="Warehouse Not Found"),
        },
    )
    def patch(self, request, *args, **kwargs):
        return super().patch(request, *args, **kwargs)

    @extend_schema(
        summary="Delete Warehouse",
        description="Deletes a warehouse by ID.",
        responses={
            204: OpenApiResponse(description="No Content"),
            400: OpenApiResponse(description="Cannot delete referenced warehouse"),
            404: OpenApiResponse(description="Warehouse Not Found"),
        },
    )
    def delete(self, request, *args, **kwargs):
        return super().delete(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {
                    "detail": (
                        "Cannot delete this warehouse because it is referenced by existing records."
                    )
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
