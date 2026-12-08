from collections.abc import Mapping
from decimal import Decimal

from rest_framework import serializers
from .models import Product, ProductBatch
from .utils import (
    ensure_legacy_stock_migrated_to_batch,
    generate_next_product_code,
    sync_product_stock_from_batches,
)


class ProductBatchSerializer(serializers.ModelSerializer):
    warehouse_name = serializers.SerializerMethodField()
    warehouse_code = serializers.SerializerMethodField()
    expiry_date = serializers.DateField(
        required=False,
        allow_null=True,
        input_formats=["iso-8601", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"],
    )

    class Meta:
        model = ProductBatch
        fields = [
            "id",
            "product",
            "warehouse",
            "warehouse_name",
            "warehouse_code",
            "batch_number",
            "cost_price",
            "selling_price",
            "expiry_date",
            "opening_stock",
            "current_quantity",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "product",
            "warehouse_name",
            "warehouse_code",
            "created_at",
            "updated_at",
        ]

    def to_internal_value(self, data):
        if isinstance(data, Mapping):
            data = dict(data)
            alias_map = {
                "batchNumber": "batch_number",
                "costPrice": "cost_price",
                "sellingPrice": "selling_price",
                "expiry": "expiry_date",
                "openingStock": "opening_stock",
                "currentQuantity": "current_quantity",
            }
            for src, dst in alias_map.items():
                if src in data and dst not in data:
                    data[dst] = data[src]
            if data.get("expiry_date") == "":
                data["expiry_date"] = None
        return super().to_internal_value(data)

    def get_warehouse_name(self, obj):
        if obj.warehouse:
            return obj.warehouse.warehouse_name
        return None

    def get_warehouse_code(self, obj):
        if obj.warehouse:
            return obj.warehouse.code
        return None


class ProductSerializer(serializers.ModelSerializer):
    code = serializers.CharField(max_length=50, required=False, allow_blank=True, allow_null=True)
    company_name = serializers.SerializerMethodField()
    category_name = serializers.SerializerMethodField()
    warehouse_name = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()
    batch_number = serializers.SerializerMethodField()
    batches = ProductBatchSerializer(many=True, required=False)
    stock_status = serializers.ReadOnlyField()
    inventory_value = serializers.ReadOnlyField()

    class Meta:
        model = Product
        fields = [
            "id",
            "company",
            "company_name",
            "code",
            "product_name",
            "product_type",
            "sku",
            "category",
            "category_name",
            "warehouse",
            "warehouse_name",
            "batch_number",
            "batches",
            "brand",
            "supplier",
            "unit",
            "quantity",
            "hsn_sac_code",
            "cost_price",
            "selling_price",
            "opening_stock_qty",
            "current_stock",
            "reserved_qty",
            "reorder_level",
            "stock_status",
            "inventory_value",
            "tax_type",
            "tax_rate",
            "description",
            "status",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "company",
            "company_name",
            "category_name",
            "warehouse_name",
            "batch_number",
            "stock_status",
            "inventory_value",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
        ]

    def get_company_name(self, obj):
        if obj.company:
            return getattr(obj.company, "name", str(obj.company))
        return None

    def get_category_name(self, obj):
        if obj.category:
            return getattr(obj.category, "category_name", str(obj.category))
        return None

    def get_warehouse_name(self, obj):
        names = []
        seen = set()
        for batch in obj.batches.all():
            if batch.warehouse and batch.warehouse.warehouse_name:
                name = batch.warehouse.warehouse_name
                if name not in seen:
                    seen.add(name)
                    names.append(name)
        if names:
            return ", ".join(names)
        if obj.warehouse:
            return getattr(obj.warehouse, "warehouse_name", str(obj.warehouse))
        return None

    def get_batch_number(self, obj):
        batch_numbers = []
        seen = set()
        for batch in obj.batches.all():
            num = (batch.batch_number or "").strip()
            if num and num not in seen:
                seen.add(num)
                batch_numbers.append(num)
        return ", ".join(batch_numbers)

    def get_created_by_name(self, obj):
        if obj.created_by:
            full_name = obj.created_by.get_full_name().strip()
            return full_name if full_name else obj.created_by.username
        return None

    def validate(self, attrs):
        request = self.context.get("request")
        company = None
        if request and hasattr(request, "user"):
            company = getattr(request.user, "company", None)

        code = attrs.get("code")

        # Auto-generate code if missing/empty on create
        if not self.instance and not code:
            code = generate_next_product_code(company)
            attrs["code"] = code

        if code and company:
            qs = Product.objects.filter(company=company, code=code)
            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                raise serializers.ValidationError(
                    {"code": f"A product with code '{code}' already exists for your company."}
                )

        return attrs

    def _upsert_batches(self, product, batches_data):
        if not batches_data:
            return
        ensure_legacy_stock_migrated_to_batch(product)
        for batch_item in batches_data:
            warehouse = batch_item.get("warehouse")
            batch_number = (batch_item.get("batch_number") or "").strip()
            opening_stock = Decimal(batch_item.get("opening_stock") or 0)
            current_quantity = batch_item.get("current_quantity")
            if current_quantity is None:
                current_quantity = opening_stock
            else:
                current_quantity = Decimal(current_quantity)

            cost_price = batch_item.get("cost_price")
            if cost_price is None:
                cost_price = product.cost_price or Decimal("0.00")
            selling_price = batch_item.get("selling_price")
            if selling_price is None:
                selling_price = product.selling_price or Decimal("0.00")
            expiry_date = batch_item.get("expiry_date")

            defaults = {
                "cost_price": cost_price,
                "selling_price": selling_price,
                "expiry_date": expiry_date,
                "opening_stock": opening_stock,
                "current_quantity": current_quantity,
            }
            if warehouse is not None:
                ProductBatch.objects.update_or_create(
                    company=product.company,
                    product=product,
                    warehouse=warehouse,
                    batch_number=batch_number,
                    defaults=defaults,
                )
            else:
                ProductBatch.objects.create(
                    company=product.company,
                    product=product,
                    warehouse=None,
                    batch_number=batch_number,
                    **defaults,
                )
        sync_product_stock_from_batches(product)

    def create(self, validated_data):
        batches_data = validated_data.pop("batches", None)
        product = super().create(validated_data)
        if batches_data:
            self._upsert_batches(product, batches_data)
        return product

    def update(self, instance, validated_data):
        batches_data = validated_data.pop("batches", None)
        product = super().update(instance, validated_data)
        if batches_data:
            self._upsert_batches(product, batches_data)
        return product
