
from decimal import Decimal

from rest_framework import serializers

from finance.product.serializers import ProductBatchSerializer, ProductSerializer
from finance.warehouse.models import Warehouse

from .models import StockAdjustment


# ============================================================
# INVENTORY LIST SERIALIZER
# ============================================================

class InventoryListSerializer(ProductSerializer):

    product = serializers.IntegerField(
        source="id",
        read_only=True
    )

    available_qty = serializers.SerializerMethodField()
    current_stock = serializers.SerializerMethodField()
    reserved_qty = serializers.SerializerMethodField()
    inventory_value = serializers.SerializerMethodField()
    stock_status = serializers.SerializerMethodField()

    def get_available_qty(self, obj):
        if hasattr(obj, "effective_current_stock"):
            return obj.effective_current_stock

        return obj.get_total_stock()

    def get_current_stock(self, obj):
        if hasattr(obj, "effective_current_stock"):
            return obj.effective_current_stock

        return obj.get_total_stock()

    def get_reserved_qty(self, obj):
        if hasattr(obj, "effective_reserved_qty"):
            return obj.effective_reserved_qty

        return obj.get_total_reserved_stock()

    def get_inventory_value(self, obj):
        if hasattr(obj, "effective_inventory_value"):
            return obj.effective_inventory_value

        return obj.inventory_value

    def get_stock_status(self, obj):
        stock = Decimal(
            str(self.get_available_qty(obj) or 0)
        )

        reorder_level = Decimal(
            str(obj.reorder_level or 0)
        )

        if stock <= 0:
            return "Out of Stock"

        if stock < 10 or stock < reorder_level:
            return "Low Stock"

        return "In Stock"

    class Meta(ProductSerializer.Meta):
        fields = [
            "id",
            "product",
            "code",
            "product_name",
            "sku",
            "category",
            "category_name",
            "warehouse",
            "warehouse_name",
            "available_qty",
            "current_stock",
            "reserved_qty",
            "unit",
            "reorder_level",
            "stock_status",
            "inventory_value",
            "updated_at",
        ]


class StockAdjustmentWarehouseSerializer(serializers.ModelSerializer):
    class Meta:
        model = Warehouse
        fields = ("id", "code", "warehouse_name")


class StockAdjustmentOptionsQuerySerializer(serializers.Serializer):
    warehouse = serializers.IntegerField(min_value=1, required=False)


class StockAdjustmentOptionsSerializer(serializers.Serializer):
    warehouses = StockAdjustmentWarehouseSerializer(many=True, read_only=True)
    batches = ProductBatchSerializer(many=True, read_only=True)
    batch_required = serializers.BooleanField(read_only=True)


# ============================================================
# STOCK ADJUSTMENT SERIALIZER
# ============================================================

class StockAdjustmentSerializer(serializers.ModelSerializer):

    code = serializers.CharField(
        max_length=50,
        required=False,
        allow_blank=True,
        allow_null=True
    )

    adjustment_number = serializers.CharField(
        source="code",
        required=False,
        allow_blank=True,
        allow_null=True
    )

    product_name = serializers.SerializerMethodField()

    warehouse_name = serializers.SerializerMethodField()

    batch_number = serializers.CharField(
        source="batch.batch_number",
        read_only=True
    )

    created_by_name = serializers.SerializerMethodField()

    class Meta:
        model = StockAdjustment

        fields = [
            "id",
            "company",
            "code",
            "adjustment_number",
            "product",
            "product_name",
            "batch",
            "batch_number",
            "sku",
            "warehouse",
            "warehouse_name",
            "current_available_qty",
            "adjusted_stock",
            "adjustment_type",
            "adjustment_quantity",
            "reason",
            "reference_document",
            "adjustment_date",
            "note",
            "attachment",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
        ]

        read_only_fields = [
            "id",
            "company",
            "product_name",
            "batch_number",
            "warehouse_name",
            "current_available_qty",
            "adjusted_stock",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
        ]

    # --------------------------------------------------------
    # DISPLAY METHODS
    # --------------------------------------------------------

    def get_product_name(self, obj):
        if obj.product:
            return obj.product.product_name

        return None

    def get_warehouse_name(self, obj):
        if obj.warehouse:
            return getattr(
                obj.warehouse,
                "warehouse_name",
                str(obj.warehouse)
            )

        return None

    def get_created_by_name(self, obj):
        if obj.created_by:
            full_name = obj.created_by.get_full_name().strip()

            return full_name or obj.created_by.username

        return None

    # --------------------------------------------------------
    # VALIDATION
    # --------------------------------------------------------

    def validate(self, attrs):

        request = self.context.get("request")

        user = request.user if request else None

        product = attrs.get("product")

        batch = attrs.get("batch")

        warehouse = attrs.get("warehouse")

        adjustment_type = str(
            attrs.get("adjustment_type", "add_stock")
        ).lower().strip()

        quantity = attrs.get(
            "adjustment_quantity",
            Decimal("1.00")
        )

        # ----------------------------------------------------
        # PRODUCT VALIDATION
        # ----------------------------------------------------

        if not product:
            raise serializers.ValidationError({
                "product": "Please select a product."
            })

        if product.product_type != "product":
            raise serializers.ValidationError({
                "product": (
                    "Stock adjustments are not allowed "
                    "for service products."
                )
            })

        

        # ----------------------------------------------------
        # COMPANY VALIDATION
        # ----------------------------------------------------

        if user and not getattr(user, "is_superadmin", False):

            if not getattr(user, "company_id", None):
                raise serializers.ValidationError(
                    "Your account is not associated with a company."
                )

            if product.company_id != user.company_id:
                raise serializers.ValidationError({
                    "product": (
                        "Product does not belong to your company."
                    )
                })

        # ----------------------------------------------------
        # BATCH VALIDATION
        # ----------------------------------------------------

        if batch:

            if batch.product_id != product.id:
                raise serializers.ValidationError({
                    "batch": (
                        "Selected batch does not belong "
                        "to this product."
                    )
                })

            if batch.status != "active":
                raise serializers.ValidationError({
                    "batch": (
                        "Only active batches can be adjusted."
                    )
                })

            if batch.warehouse.company_id != product.company_id:
                raise serializers.ValidationError({
                    "batch": (
                        "Batch warehouse does not belong "
                        "to the product's company."
                    )
                })

            if warehouse and warehouse.id != batch.warehouse_id:
                raise serializers.ValidationError({
                    "warehouse": (
                        "Warehouse must match the selected batch."
                    )
                })

            # Use the batch's actual warehouse.
            attrs["warehouse"] = batch.warehouse

        else:

            # Existing batch-managed products must specify a batch.
            if product.batches.exists():
                raise serializers.ValidationError({
                    "batch": (
                        "Please select a batch for this product."
                    )
                })

            # Legacy product without batches.
            if warehouse:
                if warehouse.company_id != product.company_id:
                    raise serializers.ValidationError({
                        "warehouse": (
                            "Warehouse must belong to "
                            "the product's company."
                        )
                    })

        # ----------------------------------------------------
        # ADJUSTMENT QUANTITY VALIDATION
        # ----------------------------------------------------

        exact_types = [
            "set_exact_quantity",
            "set_exact",
            "set exact quantity",
        ]

        if adjustment_type in exact_types:

            if quantity < 0:
                raise serializers.ValidationError({
                    "adjustment_quantity": (
                        "Exact stock quantity cannot be negative."
                    )
                })

        else:

            if quantity <= 0:
                raise serializers.ValidationError({
                    "adjustment_quantity": (
                        "Adjustment quantity must be greater than zero."
                    )
                })

        # ----------------------------------------------------
        # ADJUSTMENT TYPE VALIDATION
        # ----------------------------------------------------

        allowed_types = [
            "add_stock",
            "addition",
            "increase",
            "add stock",
            "reduce_stock",
            "remove_stock",
            "subtraction",
            "decrease",
            "reduce stock",
            "remove stock",
            "set_exact_quantity",
            "set_exact",
            "set exact quantity",
        ]

        if adjustment_type not in allowed_types:
            raise serializers.ValidationError({
                "adjustment_type": "Invalid adjustment type."
            })

        # Stock availability is checked in the transactional
        # view using select_for_update(), not here.

        return attrs
