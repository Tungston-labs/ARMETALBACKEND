import csv
import io
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import openpyxl
from django.db.models import (
    Case,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.http import HttpResponse

from .models import Warehouse

NEAR_FULL_CAPACITY_THRESHOLD = Decimal("80")
ZERO_DECIMAL = Decimal("0.00")


def generate_next_warehouse_code(company):
    """
    Generates the next sequential warehouse code for a given company.
    Example sequence: WH-001, WH-002, WH-003, ..., WH-010, WH-100.
    """
    if company is None:
        qs = Warehouse.objects.filter(company__isnull=True)
    else:
        qs = Warehouse.objects.filter(company=company)

    existing_codes = qs.values_list("code", flat=True)

    max_num = 0
    pattern = re.compile(r"^WH-(\d+)$", re.IGNORECASE)

    for code in existing_codes:
        if code:
            match = pattern.match(code.strip())
            if match:
                try:
                    num = int(match.group(1))
                    if num > max_num:
                        max_num = num
                except ValueError:
                    pass

    next_num = max_num + 1
    return f"WH-{next_num:03d}"


def resolve_request_company(request):
    """
    Resolves the target Company for the current request, supporting superadmin
    optional `?company=<id>` scoping.
    """
    if not request or not hasattr(request, "user"):
        return None
    user = request.user
    company = getattr(user, "company", None)
    if company is not None:
        return company
    if getattr(user, "is_superadmin", False):
        company_id = request.query_params.get("company") if hasattr(request, "query_params") else None
        if company_id:
            from superadmin.models import Company
            return Company.objects.filter(id=company_id).first()
    return None


def get_scoped_warehouse_queryset(request):
    """
    Returns the base Warehouse queryset scoped to the authenticated user's company
    (or all / `?company=<id>` for superadmins).
    """
    user = request.user
    if getattr(user, "is_superadmin", False):
        company_id = request.query_params.get("company")
        if company_id:
            return Warehouse.objects.filter(company_id=company_id)
        return Warehouse.objects.all()
    if hasattr(user, "company") and user.company:
        return Warehouse.objects.filter(company=user.company)
    return Warehouse.objects.none()


def annotate_warehouse_queryset(qs):
    """
    Annotates a Warehouse queryset with aggregated `total_units` and `stock_value`
    for physical products (`product_type='product'`), combining batch-level warehouse
    stock (`ProductBatch`) and unbatched legacy product stock (`Product` without batches).
    """
    from finance.product.models import Product, ProductBatch

    batch_cost = Case(
        When(cost_price__gt=0, then=F("cost_price")),
        default=F("product__cost_price"),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )

    batch_units_sq = (
        ProductBatch.objects.filter(
            warehouse_id=OuterRef("pk"),
            product__product_type="product",
            status="active",
        )
        .values("warehouse_id")
        .annotate(total=Sum("current_stock"))
        .values("total")[:1]
    )

    batch_value_sq = (
        ProductBatch.objects.filter(
            warehouse_id=OuterRef("pk"),
            product__product_type="product",
            status="active",
        )
        .values("warehouse_id")
        .annotate(
            total=Sum(
                ExpressionWrapper(
                    F("current_stock") * batch_cost,
                    output_field=DecimalField(max_digits=24, decimal_places=4),
                )
            )
        )
        .values("total")[:1]
    )

    has_batches = ProductBatch.objects.filter(product_id=OuterRef("pk"))

    legacy_units_sq = (
        Product.objects.filter(
            warehouse_id=OuterRef("pk"),
            product_type="product",
        )
        .filter(~Exists(has_batches))
        .values("warehouse_id")
        .annotate(total=Sum("current_stock"))
        .values("total")[:1]
    )

    legacy_value_sq = (
        Product.objects.filter(
            warehouse_id=OuterRef("pk"),
            product_type="product",
        )
        .filter(~Exists(has_batches))
        .values("warehouse_id")
        .annotate(
            total=Sum(
                ExpressionWrapper(
                    F("current_stock") * F("cost_price"),
                    output_field=DecimalField(max_digits=24, decimal_places=4),
                )
            )
        )
        .values("total")[:1]
    )

    return qs.select_related("created_by", "company").annotate(
        total_units=ExpressionWrapper(
            Coalesce(
                Subquery(
                    batch_units_sq,
                    output_field=DecimalField(max_digits=20, decimal_places=2),
                ),
                Value(ZERO_DECIMAL),
                output_field=DecimalField(max_digits=20, decimal_places=2),
            )
            + Coalesce(
                Subquery(
                    legacy_units_sq,
                    output_field=DecimalField(max_digits=20, decimal_places=2),
                ),
                Value(ZERO_DECIMAL),
                output_field=DecimalField(max_digits=20, decimal_places=2),
            ),
            output_field=DecimalField(max_digits=20, decimal_places=2),
        ),
        stock_value=ExpressionWrapper(
            Coalesce(
                Subquery(
                    batch_value_sq,
                    output_field=DecimalField(max_digits=32, decimal_places=4),
                ),
                Value(ZERO_DECIMAL),
                output_field=DecimalField(max_digits=32, decimal_places=4),
            )
            + Coalesce(
                Subquery(
                    legacy_value_sq,
                    output_field=DecimalField(max_digits=32, decimal_places=4),
                ),
                Value(ZERO_DECIMAL),
                output_field=DecimalField(max_digits=32, decimal_places=4),
            ),
            output_field=DecimalField(max_digits=32, decimal_places=4),
        ),
    )


def compute_warehouse_product_stats_bulk(warehouse_ids):
    """
    Computes per-warehouse total_units, stock_value, total_products,
    low_stock_products, and out_of_stock_products across both batched
    (ProductBatch) and unbatched legacy Product records without Cartesian joins.
    """
    from finance.product.models import Product, ProductBatch

    stats = {
        wh_id: {
            "total_units": ZERO_DECIMAL,
            "stock_value": ZERO_DECIMAL,
            "total_products": 0,
            "low_stock_products": 0,
            "out_of_stock_products": 0,
        }
        for wh_id in warehouse_ids
    }
    if not warehouse_ids:
        return stats

    batch_cost = Case(
        When(cost_price__gt=0, then=F("cost_price")),
        default=F("product__cost_price"),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )

    batch_rows = (
        ProductBatch.objects.filter(
            warehouse_id__in=warehouse_ids,
            product__product_type="product",
            status="active",
        )
        .values("warehouse_id", "product_id", "product__reorder_level")
        .annotate(
            qty=Coalesce(
                Sum("current_stock"),
                Value(ZERO_DECIMAL),
                output_field=DecimalField(max_digits=20, decimal_places=2),
            ),
            val=Coalesce(
                Sum(
                    ExpressionWrapper(
                        F("current_stock") * batch_cost,
                        output_field=DecimalField(max_digits=24, decimal_places=4),
                    )
                ),
                Value(ZERO_DECIMAL),
                output_field=DecimalField(max_digits=32, decimal_places=4),
            ),
        )
    )

    for row in batch_rows:
        wh_id = row["warehouse_id"]
        entry = stats.get(wh_id)
        if not entry:
            continue
        qty = Decimal(row["qty"] or 0)
        val = Decimal(row["val"] or 0)
        reorder = row["product__reorder_level"] or 0

        entry["total_units"] += qty
        entry["stock_value"] += val
        entry["total_products"] += 1
        if qty <= Decimal("0"):
            entry["out_of_stock_products"] += 1
        elif qty < Decimal("10") or qty < Decimal(reorder):
            entry["low_stock_products"] += 1

    has_batches = ProductBatch.objects.filter(product_id=OuterRef("pk"))
    legacy_rows = (
        Product.objects.filter(
            warehouse_id__in=warehouse_ids,
            product_type="product",
        )
        .filter(~Exists(has_batches))
        .values("warehouse_id", "id", "current_stock", "cost_price", "reorder_level")
    )

    for row in legacy_rows:
        wh_id = row["warehouse_id"]
        entry = stats.get(wh_id)
        if not entry:
            continue
        qty = Decimal(row["current_stock"] or 0)
        cost = Decimal(row["cost_price"] or 0)
        reorder = row["reorder_level"] or 0

        entry["total_units"] += qty
        entry["stock_value"] += qty * cost
        entry["total_products"] += 1
        if qty <= Decimal("0"):
            entry["out_of_stock_products"] += 1
        elif qty < Decimal("10") or qty < Decimal(reorder):
            entry["low_stock_products"] += 1

    return stats


def get_warehouse_products_breakdown(warehouse):
    """
    Returns product & batch breakdown for a single Warehouse (for detail view).
    """
    from finance.product.models import Product, ProductBatch

    if not warehouse or not getattr(warehouse, "pk", None):
        return []

    batches = list(
        ProductBatch.objects.filter(
            warehouse=warehouse,
            product__product_type="product",
            status="active",
        )
        .select_related("product", "product__category")
        .order_by("product__product_name", "id")
    )

    grouped = {}
    for batch in batches:
        prod = batch.product
        if prod.id not in grouped:
            grouped[prod.id] = {
                "id": prod.id,
                "code": prod.code,
                "product_name": prod.product_name,
                "sku": prod.sku,
                "category": prod.category_id,
                "category_name": prod.category.category_name if prod.category else None,
                "unit": prod.unit,
                "cost_price": f"{Decimal(prod.cost_price or 0):.2f}",
                "selling_price": f"{Decimal(prod.selling_price or 0):.2f}",
                "reorder_level": prod.reorder_level,
                "_qty": ZERO_DECIMAL,
                "_val": ZERO_DECIMAL,
                "_batch_names": [],
                "batches": [],
            }
        g = grouped[prod.id]
        qty = Decimal(batch.current_stock or 0)
        eff_cost = Decimal(batch.cost_price or 0)
        if eff_cost <= 0:
            eff_cost = Decimal(prod.cost_price or 0)
        g["_qty"] += qty
        g["_val"] += qty * eff_cost
        b_num = (batch.batch_number or "").strip()
        if b_num and b_num not in g["_batch_names"]:
            g["_batch_names"].append(b_num)
        g["batches"].append(
            {
                "id": batch.id,
                "batch_number": batch.batch_number,
                "opening_stock_qty": f"{Decimal(batch.opening_stock_qty or 0):.2f}",
                "current_stock": f"{qty:.2f}",
                "reserved_qty": f"{Decimal(batch.reserved_qty or 0):.2f}",
                "status": batch.status,
                "cost_price": f"{eff_cost:.2f}",
                "selling_price": f"{Decimal(batch.selling_price or prod.selling_price or 0):.2f}",
                "expiry_date": batch.expiry_date.isoformat() if batch.expiry_date else None,
            }
        )

    has_batches = ProductBatch.objects.filter(product_id=OuterRef("pk"))
    legacy_products = (
        Product.objects.filter(warehouse=warehouse, product_type="product")
        .filter(~Exists(has_batches))
        .select_related("category")
        .order_by("product_name", "id")
    )
    for prod in legacy_products:
        if prod.id in grouped:
            continue
        qty = Decimal(prod.current_stock or 0)
        cost = Decimal(prod.cost_price or 0)
        grouped[prod.id] = {
            "id": prod.id,
            "code": prod.code,
            "product_name": prod.product_name,
            "sku": prod.sku,
            "category": prod.category_id,
            "category_name": prod.category.category_name if prod.category else None,
            "unit": prod.unit,
            "cost_price": f"{cost:.2f}",
            "selling_price": f"{Decimal(prod.selling_price or 0):.2f}",
            "reorder_level": prod.reorder_level,
            "_qty": qty,
            "_val": qty * cost,
            "_batch_names": [],
            "batches": [],
        }

    items = []
    for g in grouped.values():
        qty = g.pop("_qty")
        val = g.pop("_val").quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        batch_names = g.pop("_batch_names")
        if qty <= 0:
            stk_status = "Out of Stock"
        elif qty < 10 or qty < Decimal(g["reorder_level"] or 0):
            stk_status = "Low Stock"
        else:
            stk_status = "In Stock"
        g["current_stock"] = f"{qty:.2f}"
        g["stock_value"] = f"{val:.2f}"
        g["stock_status"] = stk_status
        g["batch_number"] = ", ".join(batch_names)
        items.append(g)

    items.sort(key=lambda item: (item["product_name"] or "").lower())
    return items


def parse_storage_capacity(raw_value):
    """
    Extracts a positive numeric storage capacity from `storage_capacity`
    (e.g. '400', 400, '1,200', '400 units'). Returns None if unset or <= 0.
    """
    if raw_value is None:
        return None
    text = str(raw_value).strip()
    if not text:
        return None
    cleaned = text.replace(",", "")
    match = re.match(r"^(\d+(?:\.\d+)?)(?:\s*[a-zA-Z]*)$", cleaned)
    if not match:
        return None
    try:
        value = Decimal(match.group(1))
    except (InvalidOperation, ValueError):
        return None
    return value if value > Decimal("0") else None


def format_compact_decimal(value):
    """
    Formats a Decimal cleanly without trailing `.00` when integral and without
    scientific notation (e.g. Decimal('400.00') -> '400', Decimal('304.50') -> '304.5').
    """
    dec = Decimal(value or 0)
    if dec == dec.to_integral_value():
        return str(int(dec))
    return format(dec, "f").rstrip("0").rstrip(".")


def compute_capacity_metrics(total_units, storage_capacity):
    """
    Computes capacity limit, percentage used, formatted display string
    (e.g. '76% (304/400)'), and near-full-capacity flag (>= 80%).
    """
    units = Decimal(total_units or 0)
    capacity = parse_storage_capacity(storage_capacity)
    if capacity is None:
        return {
            "capacity_limit": None,
            "capacity_used_percentage": 0,
            "capacity_used": "",
            "near_full_capacity": False,
        }

    pct_exact = (units / capacity) * Decimal("100")
    pct_rounded = int(pct_exact.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    limit_value = (
        int(capacity)
        if capacity == capacity.to_integral_value()
        else float(capacity)
    )
    return {
        "capacity_limit": limit_value,
        "capacity_used_percentage": pct_rounded,
        "capacity_used": (
            f"{pct_rounded}% ({format_compact_decimal(units)}/{format_compact_decimal(capacity)})"
        ),
        "near_full_capacity": pct_exact >= NEAR_FULL_CAPACITY_THRESHOLD,
    }


def calculate_warehouse_kpis(scoped_qs, company=None):
    """
    Calculates all Warehouse KPI summary metrics from a company-scoped
    (unannotated) Warehouse queryset in a single database query.
    """
    rows = list(
        annotate_warehouse_queryset(scoped_qs).values(
            "id",
            "status",
            "storage_capacity",
            "total_units",
            "stock_value",
            "company__currency",
        )
    )

    total_warehouses = len(rows)
    active_warehouses = 0
    inactive_warehouses = 0
    total_stock_value = ZERO_DECIMAL
    total_units_with_capacity = ZERO_DECIMAL
    total_capacity = ZERO_DECIMAL
    near_full_capacity = 0

    for row in rows:
        if row["status"] == "active":
            active_warehouses += 1
        elif row["status"] == "inactive":
            inactive_warehouses += 1

        total_stock_value += row["stock_value"] or ZERO_DECIMAL

        units = row["total_units"] or ZERO_DECIMAL
        capacity = parse_storage_capacity(row["storage_capacity"])
        if capacity is not None:
            total_units_with_capacity += units
            total_capacity += capacity
            if (units / capacity) * Decimal("100") >= NEAR_FULL_CAPACITY_THRESHOLD:
                near_full_capacity += 1

    total_stock_value = total_stock_value.quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    if total_capacity > Decimal("0"):
        avg_pct = (total_units_with_capacity / total_capacity) * Decimal("100")
        average_capacity_used = int(
            avg_pct.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        )
    else:
        average_capacity_used = 0

    currency = getattr(company, "currency", None) if company else None
    if not currency and rows:
        currency = rows[0].get("company__currency")
    currency = currency or "SAR"

    return {
        "currency": currency,
        "total_warehouses": total_warehouses,
        "active_warehouses": active_warehouses,
        "inactive_warehouses": inactive_warehouses,
        "total_stock_value": total_stock_value,
        "average_capacity_used": average_capacity_used,
        "near_full_capacity": near_full_capacity,
    }


WAREHOUSE_EXPORT_HEADERS = [
    "Code",
    "Warehouse",
    "Warehouse Type",
    "Location",
    "Manager",
    "Total Units",
    "Stock Value",
    "Storage Capacity",
    "Capacity Used",
    "Status",
    "Operating Since",
    "Country",
    "City",
    "Phone Number",
    "Email",
]


def _warehouse_export_row(warehouse):
    total_units = getattr(warehouse, "total_units", None)
    if total_units is None:
        total_units = ZERO_DECIMAL
    stock_value = getattr(warehouse, "stock_value", None)
    if stock_value is None:
        stock_value = ZERO_DECIMAL

    stock_value_rounded = Decimal(stock_value).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    capacity_metrics = compute_capacity_metrics(total_units, warehouse.storage_capacity)
    location = (warehouse.city or "").strip() or (warehouse.country or "").strip()

    return [
        warehouse.code,
        warehouse.warehouse_name,
        warehouse.get_warehouse_type_display(),
        location,
        warehouse.manager or "",
        format_compact_decimal(total_units),
        f"{stock_value_rounded:.2f}",
        warehouse.storage_capacity or "",
        capacity_metrics["capacity_used"],
        warehouse.get_status_display(),
        warehouse.operating_since.isoformat() if warehouse.operating_since else "",
        warehouse.country or "",
        warehouse.city or "",
        warehouse.phone_number or "",
        warehouse.email or "",
    ]


def build_warehouse_export_response(queryset, export_format="csv"):
    """
    Generates a CSV or XLSX HttpResponse for the filtered warehouse queryset.
    """
    fmt = (export_format or "csv").lower().strip()
    rows = [_warehouse_export_row(wh) for wh in queryset]

    if fmt == "xlsx":
        workbook = openpyxl.Workbook()
        worksheet = workbook.active
        worksheet.title = "Warehouses"
        worksheet.append(WAREHOUSE_EXPORT_HEADERS)
        for row in rows:
            worksheet.append(row)

        buffer = io.BytesIO()
        workbook.save(buffer)
        buffer.seek(0)

        response = HttpResponse(
            buffer.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = 'attachment; filename="warehouses.xlsx"'
        return response

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="warehouses.csv"'
    writer = csv.writer(response)
    writer.writerow(WAREHOUSE_EXPORT_HEADERS)
    for row in rows:
        writer.writerow(row)
    return response
