import io
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zipfile import BadZipFile

import openpyxl
from django.db import transaction
from django.http import HttpResponse
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.worksheet.datavalidation import DataValidation
from rest_framework.exceptions import ValidationError as DRFValidationError

from finance.category.models import Category
from finance.category.utils import generate_next_category_code
from finance.product.models import Product, ProductBatch
from finance.product.utils import (
    ensure_legacy_stock_migrated_to_batch,
    generate_next_product_code,
    sync_product_stock_from_batches,
)

from .models import Warehouse

MAX_UPLOAD_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB (matches frontend UploadStockModal)
TEMPLATE_HEADERS = [
    "Product code",
    "Item",
    "Category",
    "Unit",
    "HSN/SAC",
    "Warehouse",
    "Batch",
    "Qty",
    "Cost Price",
    "Selling Price",
]

HEADER_ALIASES = {
    "product code": "product_code",
    "productcode": "product_code",
    "code": "product_code",
    "item": "item",
    "item name": "item",
    "product": "item",
    "product name": "item",
    "productname": "item",
    "warehouse": "warehouse",
    "warehouse code": "warehouse",
    "warehouse name": "warehouse",
    "warehousename": "warehouse",
    "batch": "batch",
    "batch number": "batch",
    "batch no": "batch",
    "batchnumber": "batch",
    "qty": "qty",
    "quantity": "qty",
    "stock": "qty",
    "current stock": "qty",
    "current qty": "qty",
    "cost price": "cost_price",
    "cost": "cost_price",
    "selling price": "selling_price",
    "price": "selling_price",
    "unit price": "selling_price",
    "unit": "unit",
    "uom": "unit",
    "category": "category",
    "category name": "category",
    "hsn": "hsn_sac_code",
    "hsn code": "hsn_sac_code",
    "hs code": "hsn_sac_code",
    "hsn sac": "hsn_sac_code",
    "hsn sac code": "hsn_sac_code",
    "sku": "sku",
    "expiry": "expiry_date",
    "expiry date": "expiry_date",
    "reorder level": "reorder_level",
    "reorder": "reorder_level",
}

UNIT_LOOKUP = {k.lower(): k for k, _ in Product.UNIT_CHOICES}
UNIT_LOOKUP.update({v.lower(): k for k, v in Product.UNIT_CHOICES})
UNIT_LOOKUP.update(
    {
        "piece": "PCS",
        "pieces": "PCS",
        "pcs": "PCS",
        "boxes": "Box",
        "packs": "Pack",
        "sets": "Set",
        "kilogram": "Kg",
        "kilograms": "Kg",
        "kgs": "Kg",
        "meters": "Meter",
        "m": "Meter",
    }
)


def _normalize_header(raw_value):
    if raw_value is None:
        return ""
    cleaned = re.sub(r"[\s_\-/]+", " ", str(raw_value).strip().lower())
    return cleaned


def _cell_str(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value).strip()
    return str(value).strip()


def _parse_decimal(raw_value, field_label, allow_zero=True):
    if raw_value is None or str(raw_value).strip() == "":
        raise ValueError(f"{field_label} is required.")
    text = str(raw_value).strip().replace(",", "")
    try:
        dec = Decimal(text)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field_label} must be a valid number (got '{raw_value}').")
    if not dec.is_finite():
        raise ValueError(f"{field_label} must be a finite number.")
    if allow_zero and dec < Decimal("0"):
        raise ValueError(f"{field_label} cannot be negative.")
    if not allow_zero and dec <= Decimal("0"):
        raise ValueError(f"{field_label} must be greater than zero.")
    return dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _parse_optional_date(raw_value):
    if raw_value is None or str(raw_value).strip() == "":
        return None
    if isinstance(raw_value, datetime):
        return raw_value.date()
    if isinstance(raw_value, date):
        return raw_value
    text = str(raw_value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Expiry date '{raw_value}' must be YYYY-MM-DD or DD/MM/YYYY.")


def build_stock_upload_template_response(company):
    """
    Generates an .xlsx template with Product & Warehouse Stock columns
    (Product code, Item, Category, Unit, HSN/SAC, Warehouse, Batch, Qty, Cost Price, Selling Price)
    along with a Reference sheet listing existing company warehouses, categories, and products.
    """
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Stock Update"

    header_font = Font(bold=True, color="FFFFFF", size=11)
    header_fill = PatternFill(fill_type="solid", fgColor="293F9A")
    thin_side = Side(style="thin", color="D1D5DB")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    sheet.append(TEMPLATE_HEADERS)
    for col_idx in range(1, len(TEMPLATE_HEADERS) + 1):
        cell = sheet.cell(row=1, column=col_idx)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border

    sheet.row_dimensions[1].height = 24
    sheet.freeze_panes = "A2"

    widths = {1: 18, 2: 30, 3: 20, 4: 12, 5: 16, 6: 26, 7: 16, 8: 12, 9: 14, 10: 14}
    for col_idx, width in widths.items():
        sheet.column_dimensions[get_column_letter(col_idx)].width = width

    for row_idx in range(2, 501):
        sheet.cell(row=row_idx, column=1).number_format = "@"  # Product code
        sheet.cell(row=row_idx, column=5).number_format = "@"  # HSN/SAC
        sheet.cell(row=row_idx, column=7).number_format = "@"  # Batch

    # Secondary Reference sheet with company warehouses, products & categories
    ref_sheet = workbook.create_sheet(title="Reference")
    ref_header_fill = PatternFill(fill_type="solid", fgColor="1F4E78")

    warehouses = []
    products = []
    categories = []
    if company is not None:
        warehouses = list(
            Warehouse.objects.filter(company=company)
            .order_by("code", "warehouse_name")
            .values("code", "warehouse_name", "city", "status")
        )
        products = list(
            Product.objects.filter(company=company, product_type="product")
            .order_by("code", "product_name")
            .values("code", "product_name", "current_stock", "cost_price", "selling_price")
        )
        categories = list(
            Category.objects.filter(company=company)
            .order_by("category_name")
            .values("code", "category_name")
        )

    wh_headers = ["Warehouse Code", "Warehouse Name", "City", "Status"]
    for col_idx, title in enumerate(wh_headers, start=1):
        c = ref_sheet.cell(row=1, column=col_idx, value=title)
        c.font = header_font
        c.fill = ref_header_fill

    for r_idx, wh in enumerate(warehouses, start=2):
        ref_sheet.cell(row=r_idx, column=1, value=wh["code"])
        ref_sheet.cell(row=r_idx, column=2, value=wh["warehouse_name"])
        ref_sheet.cell(row=r_idx, column=3, value=wh["city"] or "")
        ref_sheet.cell(row=r_idx, column=4, value=wh["status"])

    prd_headers = ["Product Code", "Product Name", "Current Stock", "Cost Price", "Selling Price"]
    for offset, title in enumerate(prd_headers):
        c = ref_sheet.cell(row=1, column=6 + offset, value=title)
        c.font = header_font
        c.fill = ref_header_fill

    for r_idx, prd in enumerate(products, start=2):
        ref_sheet.cell(row=r_idx, column=6, value=prd["code"])
        ref_sheet.cell(row=r_idx, column=7, value=prd["product_name"])
        ref_sheet.cell(row=r_idx, column=8, value=float(prd["current_stock"] or 0))
        ref_sheet.cell(row=r_idx, column=9, value=float(prd["cost_price"] or 0))
        ref_sheet.cell(row=r_idx, column=10, value=float(prd["selling_price"] or 0))

    cat_headers = ["Category Code", "Category Name"]
    for offset, title in enumerate(cat_headers):
        c = ref_sheet.cell(row=1, column=12 + offset, value=title)
        c.font = header_font
        c.fill = ref_header_fill

    for r_idx, cat in enumerate(categories, start=2):
        ref_sheet.cell(row=r_idx, column=12, value=cat["code"])
        ref_sheet.cell(row=r_idx, column=13, value=cat["category_name"])

    for col_idx, w in enumerate([18, 28, 16, 12, 4, 18, 28, 15, 14, 14, 4, 16, 24], start=1):
        ref_sheet.column_dimensions[get_column_letter(col_idx)].width = w

    if warehouses:
        dv = DataValidation(
            type="list",
            formula1=f"=Reference!$A$2:$A${len(warehouses) + 1}",
            allow_blank=True,
        )
        dv.errorStyle = "information"
        dv.promptTitle = "Warehouse"
        dv.prompt = "Select a warehouse code or enter a valid warehouse name/code."
        sheet.add_data_validation(dv)
        dv.add("F2:F500")

    buffer = io.BytesIO()
    workbook.save(buffer)
    buffer.seek(0)

    response = HttpResponse(
        buffer.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="warehouse_stock_template.xlsx"'
    return response


def _build_warehouse_lookup(company):
    warehouses = list(Warehouse.objects.filter(company=company))
    by_code = {}
    by_name = defaultdict(list)
    by_id = {}
    for wh in warehouses:
        if wh.code:
            by_code[wh.code.strip().lower()] = wh
        if wh.warehouse_name:
            by_name[wh.warehouse_name.strip().lower()].append(wh)
        by_id[wh.id] = wh
    return by_code, by_name, by_id


def _resolve_warehouse(raw_value, by_code, by_name, by_id):
    text = _cell_str(raw_value)
    if not text:
        raise ValueError("Warehouse is required.")
    key = text.lower()

    if key in by_code:
        return by_code[key]

    if key in by_name:
        matches = by_name[key]
        if len(matches) > 1:
            raise ValueError(
                f"Multiple warehouses share the name '{text}'. Please use the Warehouse Code instead."
            )
        return matches[0]

    if " - " in text:
        left, right = [part.strip().lower() for part in text.split(" - ", 1)]
        if left in by_code:
            return by_code[left]
        if right in by_name and len(by_name[right]) == 1:
            return by_name[right][0]

    if text.isdigit() and int(text) in by_id:
        return by_id[int(text)]

    raise ValueError(f"Warehouse '{text}' was not found for your company.")


def _load_workbook_from_upload(file_obj):
    filename = getattr(file_obj, "name", "") or ""
    if filename and not re.search(r"\.(xlsx|xls)$", filename, re.IGNORECASE):
        raise DRFValidationError(
            {"file": "Only .xlsx or .xls Excel files are allowed."}
        )
    if getattr(file_obj, "size", 0) > MAX_UPLOAD_SIZE_BYTES:
        raise DRFValidationError(
            {"file": "File size exceeds the 5 MB limit."}
        )

    if hasattr(file_obj, "seek"):
        file_obj.seek(0)
    raw_bytes = file_obj.read()
    if not raw_bytes:
        raise DRFValidationError({"file": "Uploaded Excel file is empty."})

    try:
        return openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
    except (BadZipFile, InvalidFileException, OSError, KeyError, ValueError):
        raise DRFValidationError(
            {
                "file": (
                    "Unable to read Excel file. Please upload a valid .xlsx workbook "
                    "(you can download the template first)."
                )
            }
        )


def process_stock_upload_excel(file_obj, company, user, mode="update"):
    """
    Parses an uploaded Excel workbook and creates/updates products & warehouse batches.
    Supports:
    - Same product distributed across multiple warehouses/batches
    - Multiple products uploaded into a single warehouse
    - Existing products updated or new products auto-created and visible on Product List & Warehouse
    """
    if company is None:
        raise DRFValidationError({"company": "User is not associated with a company."})

    wb = _load_workbook_from_upload(file_obj)
    sheet = wb["Stock Update"] if "Stock Update" in wb.sheetnames else wb.worksheets[0]

    rows_iter = sheet.iter_rows(values_only=True)
    header_row = next(rows_iter, None)
    if not header_row:
        raise DRFValidationError({"file": "The uploaded Excel sheet has no header row."})

    col_map = {}
    for idx, raw_header in enumerate(header_row):
        norm = _normalize_header(raw_header)
        canonical = HEADER_ALIASES.get(norm)
        if canonical and canonical not in col_map:
            col_map[canonical] = idx

    missing_cols = []
    if "warehouse" not in col_map:
        missing_cols.append("Warehouse")
    if "qty" not in col_map:
        missing_cols.append("Qty")
    if "product_code" not in col_map and "item" not in col_map:
        missing_cols.append("Product code / Item")

    if missing_cols:
        raise DRFValidationError(
            {
                "file": (
                    f"Missing required column(s): {', '.join(missing_cols)}. "
                    "Expected columns: Product code, Item, Warehouse, Batch, Qty."
                )
            }
        )

    by_code_wh, by_name_wh, by_id_wh = _build_warehouse_lookup(company)

    existing_products_by_code = {}
    existing_products_by_name = defaultdict(list)
    for prd in Product.objects.filter(company=company):
        if prd.code:
            existing_products_by_code[prd.code.strip().lower()] = prd
        if prd.product_name:
            existing_products_by_name[prd.product_name.strip().lower()].append(prd)

    categories_by_name = {}
    categories_by_code = {}
    for cat in Category.objects.filter(company=company):
        if cat.category_name:
            categories_by_name[cat.category_name.strip().lower()] = cat
        if cat.code:
            categories_by_code[cat.code.strip().lower()] = cat

    parsed_rows = []
    errors = []
    planned_new_by_code = {}
    planned_new_by_name = {}
    planned_new_categories = {}
    reserved_codes = set()

    for excel_row_num, row_values in enumerate(rows_iter, start=2):
        if not row_values or all(v is None or str(v).strip() == "" for v in row_values):
            continue

        def get_col(key):
            idx = col_map.get(key)
            if idx is None or idx >= len(row_values):
                return None
            return row_values[idx]

        raw_code = _cell_str(get_col("product_code"))
        raw_item = _cell_str(get_col("item"))
        raw_wh = get_col("warehouse")
        raw_batch = _cell_str(get_col("batch"))
        raw_qty = get_col("qty")

        row_errors = []

        if not raw_code and not raw_item:
            row_errors.append("Either 'Product code' or 'Item' is required.")

        if len(raw_batch) > 100:
            row_errors.append("Batch number cannot exceed 100 characters.")

        warehouse = None
        try:
            warehouse = _resolve_warehouse(raw_wh, by_code_wh, by_name_wh, by_id_wh)
        except ValueError as exc:
            row_errors.append(str(exc))

        qty = None
        try:
            qty = _parse_decimal(raw_qty, "Qty", allow_zero=True)
        except ValueError as exc:
            row_errors.append(str(exc))

        cost_price = None
        if "cost_price" in col_map:
            raw_cost = get_col("cost_price")
            if raw_cost is not None and str(raw_cost).strip() != "":
                try:
                    cost_price = _parse_decimal(raw_cost, "Cost Price", allow_zero=True)
                except ValueError as exc:
                    row_errors.append(str(exc))

        selling_price = None
        if "selling_price" in col_map:
            raw_sell = get_col("selling_price")
            if raw_sell is not None and str(raw_sell).strip() != "":
                try:
                    selling_price = _parse_decimal(raw_sell, "Selling Price", allow_zero=True)
                except ValueError as exc:
                    row_errors.append(str(exc))

        expiry_date = None
        if "expiry_date" in col_map:
            try:
                expiry_date = _parse_optional_date(get_col("expiry_date"))
            except ValueError as exc:
                row_errors.append(str(exc))

        reorder_level = None
        if "reorder_level" in col_map:
            raw_reorder = get_col("reorder_level")
            if raw_reorder is not None and str(raw_reorder).strip() != "":
                try:
                    reorder_level = int(_parse_decimal(raw_reorder, "Reorder Level", allow_zero=True))
                except ValueError as exc:
                    row_errors.append(str(exc))

        unit_val = None
        if "unit" in col_map:
            raw_unit = _cell_str(get_col("unit"))
            if raw_unit:
                unit_val = UNIT_LOOKUP.get(raw_unit.lower(), "Other")

        category_obj = None
        new_category_key = None
        if "category" in col_map:
            raw_cat = _cell_str(get_col("category"))
            if raw_cat:
                cat_key = raw_cat.lower()
                category_obj = categories_by_name.get(cat_key) or categories_by_code.get(cat_key)
                if category_obj is None:
                    new_category_key = cat_key
                    if cat_key not in planned_new_categories:
                        planned_new_categories[cat_key] = raw_cat

        hsn_sac_code = _cell_str(get_col("hsn_sac_code")) if "hsn_sac_code" in col_map else ""
        sku = _cell_str(get_col("sku")) if "sku" in col_map else ""

        # Resolve product (existing or new)
        existing_product = None
        new_product_key = None

        if raw_code:
            code_key = raw_code.lower()
            if code_key in existing_products_by_code:
                existing_product = existing_products_by_code[code_key]
            elif code_key in planned_new_by_code:
                new_product_key = ("code", code_key)
                spec = planned_new_by_code[code_key]
                if cost_price is not None and spec["cost_price"] == Decimal("0.00"):
                    spec["cost_price"] = cost_price
                if selling_price is not None and spec["selling_price"] == Decimal("0.00"):
                    spec["selling_price"] = selling_price
                if unit_val and spec["unit"] == "PCS":
                    spec["unit"] = unit_val
                if (category_obj or new_category_key) and not spec["category"] and not spec["new_category_key"]:
                    spec["category"] = category_obj
                    spec["new_category_key"] = new_category_key
                if hsn_sac_code and not spec["hsn_sac_code"]:
                    spec["hsn_sac_code"] = hsn_sac_code[:50]
            else:
                if not raw_item:
                    row_errors.append(
                        f"Item name is required when creating new product code '{raw_code}'."
                    )
                elif len(raw_code) > 50:
                    row_errors.append("Product code cannot exceed 50 characters.")
                else:
                    new_product_key = ("code", code_key)
                    planned_new_by_code[code_key] = {
                        "code": raw_code,
                        "product_name": raw_item[:200],
                        "warehouse": warehouse,
                        "cost_price": cost_price if cost_price is not None else Decimal("0.00"),
                        "selling_price": selling_price if selling_price is not None else Decimal("0.00"),
                        "unit": unit_val or "PCS",
                        "category": category_obj,
                        "new_category_key": new_category_key,
                        "hsn_sac_code": hsn_sac_code[:50],
                        "sku": sku[:100],
                        "reorder_level": reorder_level if reorder_level is not None else 10,
                    }
                    reserved_codes.add(raw_code)
        elif raw_item:
            name_key = raw_item.lower()
            matched = existing_products_by_name.get(name_key, [])
            if len(matched) > 1:
                row_errors.append(
                    f"Multiple products share the name '{raw_item}'. Please specify 'Product code'."
                )
            elif len(matched) == 1:
                existing_product = matched[0]
            elif name_key in planned_new_by_name:
                new_product_key = ("name", name_key)
            else:
                new_product_key = ("name", name_key)
                planned_new_by_name[name_key] = {
                    "code": "",
                    "product_name": raw_item[:200],
                    "warehouse": warehouse,
                    "cost_price": cost_price if cost_price is not None else Decimal("0.00"),
                    "selling_price": selling_price if selling_price is not None else Decimal("0.00"),
                    "unit": unit_val or "PCS",
                    "category": category_obj,
                    "new_category_key": new_category_key,
                    "hsn_sac_code": hsn_sac_code[:50],
                    "sku": sku[:100],
                    "reorder_level": reorder_level if reorder_level is not None else 10,
                }

        if existing_product and existing_product.product_type == "service":
            row_errors.append(
                f"'{existing_product.product_name}' ({existing_product.code}) is a service and cannot hold warehouse stock."
            )

        if row_errors:
            errors.append({"row": excel_row_num, "error": " ".join(row_errors)})
            continue

        parsed_rows.append(
            {
                "row_num": excel_row_num,
                "existing_product": existing_product,
                "new_product_key": new_product_key,
                "warehouse": warehouse,
                "batch_number": raw_batch,
                "qty": qty,
                "cost_price": cost_price,
                "selling_price": selling_price,
                "expiry_date": expiry_date,
                "unit": unit_val,
                "category": category_obj,
                "new_category_key": new_category_key,
                "hsn_sac_code": hsn_sac_code,
                "sku": sku,
                "reorder_level": reorder_level,
            }
        )

    if errors:
        raise DRFValidationError(
            {
                "detail": "Stock upload failed due to validation errors.",
                "errors": errors,
            }
        )

    if not parsed_rows:
        raise DRFValidationError(
            {"file": "The uploaded Excel file contains no data rows."}
        )

    with transaction.atomic():
        created_categories_map = {}
        for cat_key, cat_name in planned_new_categories.items():
            created_categories_map[cat_key] = Category.objects.create(
                company=company,
                code=generate_next_category_code(company),
                category_name=cat_name[:150],
                category_type="product",
                status="active",
                created_by=user if getattr(user, "is_authenticated", False) else None,
            )

        created_products_map = {}
        products_created = 0

        for kind, key in (
            [("code", k) for k in planned_new_by_code]
            + [("name", k) for k in planned_new_by_name]
        ):
            spec = (
                planned_new_by_code[key]
                if kind == "code"
                else planned_new_by_name[key]
            )
            code_to_use = spec["code"]
            if not code_to_use:
                code_to_use = generate_next_product_code(
                    company, reserved_codes=reserved_codes
                )
                reserved_codes.add(code_to_use)

            resolved_cat = spec["category"] or (
                created_categories_map.get(spec["new_category_key"])
                if spec.get("new_category_key")
                else None
            )

            new_prd = Product.objects.create(
                company=company,
                code=code_to_use,
                product_name=spec["product_name"],
                product_type="product",
                warehouse=spec["warehouse"],
                cost_price=spec["cost_price"],
                selling_price=spec["selling_price"],
                unit=spec["unit"],
                category=resolved_cat,
                hsn_sac_code=spec["hsn_sac_code"],
                sku=spec["sku"],
                reorder_level=spec["reorder_level"],
                status="active",
                created_by=user if getattr(user, "is_authenticated", False) else None,
            )
            created_products_map[(kind, key)] = new_prd
            products_created += 1

        # Update optional metadata on existing products when non-blank values are supplied
        updated_existing_meta_ids = set()
        for entry in parsed_rows:
            existing_prd = entry["existing_product"]
            if existing_prd is None:
                continue
            resolved_cat = entry["category"] or (
                created_categories_map.get(entry["new_category_key"])
                if entry.get("new_category_key")
                else None
            )
            fields_to_update = []
            if resolved_cat is not None and existing_prd.category_id != resolved_cat.id:
                existing_prd.category = resolved_cat
                fields_to_update.append("category")
            if entry["unit"] and existing_prd.unit != entry["unit"]:
                existing_prd.unit = entry["unit"]
                fields_to_update.append("unit")
            if entry["hsn_sac_code"] and existing_prd.hsn_sac_code != entry["hsn_sac_code"][:50]:
                existing_prd.hsn_sac_code = entry["hsn_sac_code"][:50]
                fields_to_update.append("hsn_sac_code")
            if entry["sku"] and existing_prd.sku != entry["sku"][:100]:
                existing_prd.sku = entry["sku"][:100]
                fields_to_update.append("sku")
            if entry["cost_price"] is not None and existing_prd.cost_price != entry["cost_price"]:
                existing_prd.cost_price = entry["cost_price"]
                fields_to_update.append("cost_price")
            if entry["selling_price"] is not None and existing_prd.selling_price != entry["selling_price"]:
                existing_prd.selling_price = entry["selling_price"]
                fields_to_update.append("selling_price")
            if entry["reorder_level"] is not None and existing_prd.reorder_level != entry["reorder_level"]:
                existing_prd.reorder_level = entry["reorder_level"]
                fields_to_update.append("reorder_level")

            if fields_to_update:
                existing_prd.save(update_fields=fields_to_update + ["updated_at"])
                updated_existing_meta_ids.add(existing_prd.id)

        # Aggregate rows by (product_id, warehouse_id, batch_number) within this upload
        grouped_updates = {}
        for entry in parsed_rows:
            product = (
                entry["existing_product"]
                if entry["existing_product"] is not None
                else created_products_map[entry["new_product_key"]]
            )
            wh = entry["warehouse"]
            batch_num = entry["batch_number"]
            group_key = (product.id, wh.id, batch_num)

            if group_key not in grouped_updates:
                grouped_updates[group_key] = {
                    "product": product,
                    "warehouse": wh,
                    "batch_number": batch_num,
                    "qty": entry["qty"],
                    "cost_price": entry["cost_price"],
                    "selling_price": entry["selling_price"],
                    "expiry_date": entry["expiry_date"],
                }
            else:
                grouped_updates[group_key]["qty"] += entry["qty"]
                if entry["cost_price"] is not None:
                    grouped_updates[group_key]["cost_price"] = entry["cost_price"]
                if entry["selling_price"] is not None:
                    grouped_updates[group_key]["selling_price"] = entry["selling_price"]
                if entry["expiry_date"] is not None:
                    grouped_updates[group_key]["expiry_date"] = entry["expiry_date"]

        created_product_ids = {p.id for p in created_products_map.values()}
        batches_created = 0
        batches_updated = 0
        affected_products = {}
        affected_warehouses = set()
        updated_existing_product_ids = set()
        total_units_uploaded = Decimal("0.00")

        for item in grouped_updates.values():
            product = item["product"]
            wh = item["warehouse"]
            batch_num = item["batch_number"]
            qty = item["qty"]

            affected_products[product.id] = product
            affected_warehouses.add(wh.id)
            total_units_uploaded += qty

            if product.id not in created_product_ids:
                updated_existing_product_ids.add(product.id)

            ensure_legacy_stock_migrated_to_batch(product)

            existing_batch = ProductBatch.objects.filter(
                product=product,
                warehouse=wh,
                batch_number=batch_num,
            ).first()

            if existing_batch:
                if mode == "add":
                    existing_batch.current_stock = (
                        Decimal(existing_batch.current_stock or 0) + qty
                    )
                else:
                    existing_batch.current_stock = qty

                update_fields = ["current_stock", "updated_at"]
                if item["cost_price"] is not None:
                    existing_batch.cost_price = item["cost_price"]
                    update_fields.append("cost_price")
                if item["selling_price"] is not None:
                    existing_batch.selling_price = item["selling_price"]
                    update_fields.append("selling_price")
                if item["expiry_date"] is not None:
                    existing_batch.expiry_date = item["expiry_date"]
                    update_fields.append("expiry_date")
                existing_batch.save(update_fields=update_fields)
                batches_updated += 1
            else:
                ProductBatch.objects.create(
                    product=product,
                    warehouse=wh,
                    batch_number=batch_num,
                    cost_price=(
                        item["cost_price"]
                        if item["cost_price"] is not None
                        else (product.cost_price or Decimal("0.00"))
                    ),
                    selling_price=(
                        item["selling_price"]
                        if item["selling_price"] is not None
                        else (product.selling_price or Decimal("0.00"))
                    ),
                    expiry_date=item["expiry_date"],
                    opening_stock_qty=qty,
                    current_stock=qty,
                    status="active",
                    created_by=user if getattr(user, "is_authenticated", False) else None,
                )
                batches_created += 1

        for product in affected_products.values():
            sync_product_stock_from_batches(product)

    return {
        "message": "Stock updated successfully from Excel.",
        "rows_processed": len(parsed_rows),
        "products_created": products_created,
        "products_updated": len(updated_existing_product_ids),
        "batches_created": batches_created,
        "batches_updated": batches_updated,
        "warehouses_affected": len(affected_warehouses),
        "total_units_uploaded": f"{total_units_uploaded:.2f}",
    }
