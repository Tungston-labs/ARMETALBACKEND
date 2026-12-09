from collections.abc import Mapping
from decimal import Decimal

from django.db import transaction
from rest_framework import serializers

from .models import Product, ProductBatch
from .utils import (
    generate_next_product_code,
    sync_product_stock_from_batches,
)


class ProductBatchSerializer(serializers.ModelSerializer):

    warehouse_name = serializers.CharField(
        source="warehouse.warehouse_name",
        read_only=True
    )

    warehouse_code = serializers.CharField(
        source="warehouse.code",
        read_only=True
    )

    available_quantity = serializers.DecimalField(
        max_digits=12,
        decimal_places=2,
        read_only=True
    )

    product_name = serializers.CharField(
        source="product.product_name",
        read_only=True
    )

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
            "product_name",
            "batch_number",
            "warehouse",
            "warehouse_name",
            "warehouse_code",
            "cost_price",
            "selling_price",
            "opening_stock_qty",
            "current_stock",
            "reserved_qty",
            "available_quantity",
            "expiry_date",
            "status",
            "created_by",
            "created_at",
            "updated_at",
        ]

        read_only_fields = [
            "id",
            "product",
            "product_name",
            "warehouse_name",
            "warehouse_code",
            "current_stock",
            "reserved_qty",
            "available_quantity",
            "status",
            "created_by",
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
                "openingStock": "opening_stock_qty",
            }
            for src, dst in alias_map.items():
                if src in data and dst not in data:
                    data[dst] = data[src]
            if data.get("expiry_date") == "":
                data["expiry_date"] = None
        return super().to_internal_value(data)

    def validate(self, attrs):

        request = self.context.get("request")

        product = (
            self.instance.product
            if self.instance
            else self.context.get("product")
        )

        warehouse = attrs.get(
            "warehouse",
            getattr(self.instance, "warehouse", None)
        )

        if warehouse:

            # 1. Validate warehouse belongs to product's company
            if product and warehouse.company_id != product.company_id:

                raise serializers.ValidationError({
                    "warehouse":
                    "Warehouse must belong to the product's company."
                })

            # 2. Validate warehouse belongs to logged-in user's company
            if request:

                user = request.user

                if not getattr(user, "is_superadmin", False):

                    company_id = getattr(
                        user,
                        "company_id",
                        None
                    )

                    if warehouse.company_id != company_id:

                        raise serializers.ValidationError({
                            "warehouse":
                            "Selected warehouse does not belong to your company."
                        })

            # 3. Validate warehouse status
            if warehouse.status != "active":

                raise serializers.ValidationError({
                    "warehouse":
                    "Selected warehouse is inactive."
                })

        # 4. Opening stock cannot be changed after creation
        if self.instance and "opening_stock_qty" in attrs:

            if (
                attrs["opening_stock_qty"]
                != self.instance.opening_stock_qty
            ):

                raise serializers.ValidationError({
                    "opening_stock_qty":
                    "Opening stock cannot be changed after batch creation. "
                    "Use a stock adjustment."
                })

        return attrs


class ProductSerializer(serializers.ModelSerializer):

    code = serializers.CharField(
        max_length=50,
        required=False,
        allow_blank=True,
        allow_null=True
    )

    company_name = serializers.SerializerMethodField()
    category_name = serializers.SerializerMethodField()
    warehouse_name = serializers.SerializerMethodField()
    created_by_name = serializers.SerializerMethodField()
    batch_number = serializers.SerializerMethodField()

    stock_status = serializers.SerializerMethodField()
    inventory_value = serializers.SerializerMethodField()

    batches = ProductBatchSerializer(
        many=True,
        required=False
    )

    total_batches = serializers.SerializerMethodField()
    total_stock = serializers.SerializerMethodField()
    total_reserved_stock = serializers.SerializerMethodField()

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
            "sub_category",
            "warehouse",
            "warehouse_name",
            "batch_number",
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
            "batches",
            "total_batches",
            "total_stock",
            "total_reserved_stock",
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
            "total_batches",
            "total_stock",
            "total_reserved_stock",
            "created_by",
            "created_by_name",
            "created_at",
            "updated_at",
        ]

    def get_company_name(self, obj):

        if obj.company:
            return getattr(
                obj.company,
                "name",
                str(obj.company)
            )

        return None

    def get_category_name(self, obj):

        if obj.category:
            return getattr(
                obj.category,
                "category_name",
                str(obj.category)
            )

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
            return getattr(
                obj.warehouse,
                "warehouse_name",
                str(obj.warehouse)
            )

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

            return (
                full_name
                if full_name
                else obj.created_by.username
            )

        return None

    def get_total_batches(self, obj):

        return obj.batches.count()

    def get_total_stock(self, obj):

        return obj.get_total_stock()

    def get_total_reserved_stock(self, obj):

        return obj.get_total_reserved_stock()

    def get_stock_status(self, obj):

        return obj.stock_status

    def get_inventory_value(self, obj):

        return obj.inventory_value

    def validate(self, attrs):

        request = self.context.get("request")

        company = None

        if request and hasattr(request, "user"):
            company = getattr(
                request.user,
                "company",
                None
            )

        code = attrs.get("code")

        if not self.instance and not code:

            code = generate_next_product_code(company)

            attrs["code"] = code

        if code and company:

            qs = Product.objects.filter(
                company=company,
                code=code
            )

            if self.instance:
                qs = qs.exclude(pk=self.instance.pk)

            if qs.exists():

                raise serializers.ValidationError({
                    "code":
                    f"A product with code '{code}' already exists "
                    "for your company."
                })

        batches = attrs.get("batches", [])

        product_type = attrs.get(
            "product_type",
            getattr(self.instance, "product_type", "product")
        )

        if product_type == "service" and batches:

            raise serializers.ValidationError({
                "batches":
                "Batches cannot be created for a service."
            })

        for batch in batches:

            warehouse = batch["warehouse"]

            if company and warehouse.company_id != company.id:

                raise serializers.ValidationError({
                    "batches":
                    "Selected warehouse must belong to your company."
                })

            if warehouse.status != "active":

                raise serializers.ValidationError({
                    "batches":
                    "Selected warehouse is inactive."
                })

        return attrs

    @transaction.atomic
    def create(self, validated_data):

        batches_data = validated_data.pop(
            "batches",
            []
        )

        request = self.context.get("request")

        if request:

            user = request.user

            if not getattr(user, "is_superadmin", False):
                validated_data["company"] = user.company

            validated_data["created_by"] = user

        product = Product.objects.create(
            **validated_data
        )

        for batch_data in batches_data:

            ProductBatch.objects.create(
                product=product,
                created_by=request.user if request else None,
                **batch_data
            )

        if batches_data:
            sync_product_stock_from_batches(product)

        return product

    @transaction.atomic
    def update(self, instance, validated_data):

        batches_data = validated_data.pop("batches", None)

        # Prevent converting a batch-managed product into a service.
        new_product_type = validated_data.get(
            "product_type",
            instance.product_type
        )

        if new_product_type == "service" and instance.batches.exists():
            raise serializers.ValidationError({
                "product_type": "A product with existing batches cannot be converted into a service."
            })

        # Update normal product fields.
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        instance.save()

        # Append new batches; never delete or replace existing batches.
        if batches_data is not None:

            if instance.product_type == "service" and batches_data:
                raise serializers.ValidationError({
                    "batches": "Batches cannot be created for a service."
                })

            request = self.context.get("request")

            for batch_data in batches_data:

                warehouse = batch_data["warehouse"]
                batch_number = batch_data["batch_number"]

                # Check for an existing batch in the same warehouse.
                if ProductBatch.objects.filter(
                    product=instance,
                    warehouse=warehouse,
                    batch_number=batch_number
                ).exists():
                    raise serializers.ValidationError({
                        "batches": (
                            f"Batch '{batch_number}' already exists "
                            f"in warehouse '{warehouse}'."
                        )
                    })

                ProductBatch.objects.create(
                    product=instance,
                    created_by=request.user if request else None,
                    **batch_data
                )

            # Recalculate product stock after adding batches.
            if batches_data:
                sync_product_stock_from_batches(instance)

        return instance
