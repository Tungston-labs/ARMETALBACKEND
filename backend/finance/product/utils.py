import re
from decimal import Decimal

from django.db.models import Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone


def generate_next_product_code(company, reserved_codes=None):
    """
    Generates the next sequential product code for a given company.
    Example sequence: PRD-001, PRD-002, PRD-003, ..., PRD-010, PRD-100.
    """
    from .models import Product

    if company is None:
        qs = Product.objects.filter(company__isnull=True)
    else:
        qs = Product.objects.filter(company=company)

    existing_codes = list(qs.values_list("code", flat=True))
    if reserved_codes:
        existing_codes.extend(reserved_codes)

    max_num = 0
    pattern = re.compile(r"^PRD-(\d+)$", re.IGNORECASE)

    for code in existing_codes:
        if code:
            match = pattern.match(str(code).strip())
            if match:
                try:
                    num = int(match.group(1))
                    if num > max_num:
                        max_num = num
                except ValueError:
                    pass

    next_num = max_num + 1
    return f"PRD-{next_num:03d}"


def ensure_legacy_stock_migrated_to_batch(product):
    """
    Preserves unbatched legacy stock on a Product (warehouse + current_stock > 0)
    as a ProductBatch before adding new warehouse/batch rows.
    """
    from .models import ProductBatch

    if not product or not product.pk or not product.warehouse_id:
        return None

    if product.batches.exists():
        return None

    current_stock = Decimal(product.current_stock or 0)
    if current_stock <= Decimal("0.00"):
        return None

    batch = ProductBatch.objects.create(
        product=product,
        warehouse=product.warehouse,
        batch_number="",
        cost_price=product.cost_price or Decimal("0.00"),
        selling_price=product.selling_price or Decimal("0.00"),
        opening_stock_qty=current_stock,
        current_stock=current_stock,
        reserved_qty=product.reserved_qty or Decimal("0.00"),
        status="active",
        created_by=product.created_by,
    )
    return batch


def sync_product_stock_from_batches(product):
    """
    Recomputes a Product's total current_stock, opening_stock_qty, and reserved_qty
    from its active batches and assigns a primary warehouse if unset.
    """
    if not product or not product.pk:
        return product

    batches_qs = product.batches.all()
    if not batches_qs.exists():
        return product

    active_qs = batches_qs.filter(status="active")
    agg = active_qs.aggregate(
        total_current=Coalesce(Sum("current_stock"), Value(Decimal("0.00"))),
        total_opening=Coalesce(Sum("opening_stock_qty"), Value(Decimal("0.00"))),
        total_reserved=Coalesce(Sum("reserved_qty"), Value(Decimal("0.00"))),
    )
    total_current = agg["total_current"] or Decimal("0.00")
    total_opening = agg["total_opening"] or Decimal("0.00")
    total_reserved = agg["total_reserved"] or Decimal("0.00")

    update_kwargs = {
        "current_stock": total_current,
        "opening_stock_qty": total_opening,
        "reserved_qty": total_reserved,
        "updated_at": timezone.now(),
    }

    if product.warehouse_id is None:
        first_with_wh = (
            batches_qs.filter(warehouse__isnull=False)
            .order_by("id")
            .values_list("warehouse_id", flat=True)
            .first()
        )
        if first_with_wh is not None:
            update_kwargs["warehouse_id"] = first_with_wh
            product.warehouse_id = first_with_wh

    type(product).objects.filter(pk=product.pk).update(**update_kwargs)
    product.current_stock = total_current
    product.opening_stock_qty = total_opening
    product.reserved_qty = total_reserved
    return product
