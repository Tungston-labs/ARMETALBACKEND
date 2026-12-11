# purchase_order/serializers.py

from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from rest_framework import serializers

from .models import (
    PurchaseOrder,
    PurchaseOrderItem,
    PurchaseItem,
)

from finance.vendor.models import Vendor
from finance.warehouse.models import Warehouse
from finance.product.models import Product
MONEY = Decimal("0.01")

def get_response_results(response):
    data = response.json()

    if isinstance(data, dict) and "results" in data:
        return data["results"]

    return data
def money(value):
    return Decimal(value).quantize(
        MONEY,
        rounding=ROUND_HALF_UP,
    )


class PurchaseOrderItemCreateSerializer(serializers.ModelSerializer):

    class Meta:
        model = PurchaseOrderItem

        fields = [
            "id",
            "item_name",
            "description",
            "quantity",
            "hs_code",
            "rate",
            "vat_percentage",
            "vat_amount",
            "amount",
        ]

        read_only_fields = [
            "id",
            "vat_amount",
            "amount",
        ]

    def validate_item_name(self, value):
        value = value.strip()

        if not value:
            raise serializers.ValidationError(
                "Item name is required."
            )

        return value

    def validate_quantity(self, value):
        if value <= 0:
            raise serializers.ValidationError(
                "Quantity must be greater than zero."
            )
        return value

    def validate_rate(self, value):
        if value < 0:
            raise serializers.ValidationError(
                "Rate cannot be negative."
            )
        return value

    def validate_vat_percentage(self, value):
        if value < 0 or value > 100:
            raise serializers.ValidationError(
                "VAT percentage must be between 0 and 100."
            )
        return value


class PurchaseOrderCreateSerializer(serializers.ModelSerializer):
    vendor_name = serializers.CharField(
        source="vendor.name",
        read_only=True,
    )
    vendor_details = serializers.SerializerMethodField()

    items = PurchaseOrderItemCreateSerializer(
        many=True,
        write_only=True,
        required=True,
    )

    item_details = PurchaseOrderItemCreateSerializer(
        source="items",
        many=True,
        read_only=True,
    )

    class Meta:
        model = PurchaseOrder
        fields = [
            "id",
            "po_number",
            "vendor",
            "vendor_name",
            "vendor_details",
            "pr_reference",
            "order_date",
            "expected_delivery_date",
            "payment_terms",
            "status",
            "receipt_status",
            "bill_status",
            "shipping_method",
            "subtotal",
            "total_vat",
            "discount",
            "round_off",
            "total_amount",
            "notes",
            "items",
            "item_details",
            "created_at",
        ]

        read_only_fields = [
            "id",
            "po_number",
            "vendor_name",
            "vendor_details",
            "receipt_status",
            "bill_status",
            "subtotal",
            "total_vat",
            "total_amount",
            "created_at",
        ]

    def get_vendor_details(self, obj):
        if not obj.vendor:
            return None
        v = obj.vendor
        return {
            "id": v.id,
            "vendor_id": v.vendor_id,
            "name": v.name,
            "billing_address": v.billing_address,
            "city": v.city,
            "state": v.state,
            "country": v.country,
            "postal": v.postal,
            "phno": v.phno,
            "admin_email": v.admin_email,
            "financial_email": v.financial_email,
            "credit_limit": str(v.credit_limit) if v.credit_limit else "0.00",
            "payment_term": v.payment_term,
        }

    def validate_vendor(self, vendor):
        request = self.context.get("request")

        if request and vendor.company_id != request.user.company_id:
            raise serializers.ValidationError(
                "Invalid vendor for this company."
            )

        return vendor

    def validate_warehouse(self, warehouse):
        request = self.context.get("request")

        if request and warehouse.company_id != request.user.company_id:
            raise serializers.ValidationError(
                "Invalid warehouse for this company."
            )

        return warehouse

    def validate_discount(self, value):
        if value < 0:
            raise serializers.ValidationError(
                "Discount cannot be negative."
            )
        return value

    def validate(self, attrs):
        items = attrs.get("items")

        # Require items during creation.
        if self.instance is None and not items:
            raise serializers.ValidationError({
                "items": "At least one item is required."
            })

        # If items are explicitly supplied during an update,
        # they cannot be an empty list.
        if "items" in attrs and not items:
            raise serializers.ValidationError({
                "items": "At least one item is required."
            })

        order_date = attrs.get(
            "order_date",
            getattr(self.instance, "order_date", None),
        )

        delivery_date = attrs.get(
            "expected_delivery_date",
            getattr(
                self.instance,
                "expected_delivery_date",
                None,
            ),
        )

        if (
            delivery_date
            and order_date
            and delivery_date < order_date
        ):
            raise serializers.ValidationError({
                "expected_delivery_date":
                    "Delivery date cannot be before order date."
            })

        return attrs

    def _calculate_totals(
        self,
        purchase_order,
        items_data,
        discount,
        round_off,
    ):
        subtotal = Decimal("0.00")
        total_vat = Decimal("0.00")

        for item_data in items_data:

            item_name = item_data["item_name"].strip()

            quantity = item_data["quantity"]
            rate = item_data["rate"]

            vat_percentage = item_data.get(
                "vat_percentage",
                Decimal("0.00"),
            )

            line_subtotal = money(quantity * rate)

            vat_amount = money(
                line_subtotal
                * vat_percentage
                / Decimal("100")
            )

            line_amount = money(
                line_subtotal + vat_amount
            )

            description = item_data.get("description", "")
            hs_code = item_data.get("hs_code", "")

            # Find existing item or create a new one.
            purchase_item = PurchaseItem.objects.filter(
                company=purchase_order.company,
                item_name__iexact=item_name,
            ).first()

            if not purchase_item:
                purchase_item = PurchaseItem.objects.create(
                    company=purchase_order.company,
                    item_name=item_name,
                    description=description,
                    hs_code=hs_code,
                )

            # Save the PO item exactly as before,
            # additionally linking the PurchaseItem.
            PurchaseOrderItem.objects.create(
                purchase_order=purchase_order,
                purchase_item=purchase_item,
                item_name=item_name,
                description=description,
                quantity=quantity,
                hs_code=hs_code,
                rate=rate,
                vat_percentage=vat_percentage,
                vat_amount=vat_amount,
                amount=line_amount,
            )

            subtotal += line_subtotal
            total_vat += vat_amount

        subtotal = money(subtotal)
        total_vat = money(total_vat)

        total_amount = money(
            subtotal + total_vat - discount + round_off
        )

        if total_amount < 0:
            raise serializers.ValidationError({
                "discount": "Discount exceeds the order value."
            })

        purchase_order.subtotal = subtotal
        purchase_order.total_vat = total_vat
        purchase_order.discount = discount
        purchase_order.round_off = round_off
        purchase_order.total_amount = total_amount

        purchase_order.save(
            update_fields=[
                "subtotal",
                "total_vat",
                "discount",
                "round_off",
                "total_amount",
            ]
        )

    @transaction.atomic
    def create(self, validated_data):
        items_data = validated_data.pop("items")

        request = self.context["request"]
        company = request.user.company

        discount = validated_data.get(
            "discount",
            Decimal("0.00"),
        )
        round_off = validated_data.get(
            "round_off",
            Decimal("0.00"),
        )

        # Generate a company-specific PO number.
        last_po = (
            PurchaseOrder.objects
            .filter(company=company)
            .order_by("-id")
            .first()
        )

        next_number = last_po.id + 1 if last_po else 1
        po_number = f"PO{next_number:05d}"

        purchase_order = PurchaseOrder.objects.create(
            company=company,
            created_by=request.user,
            po_number=po_number,
            **validated_data,
        )

        self._calculate_totals(
            purchase_order,
            items_data,
            discount,
            round_off,
        )

        return purchase_order

    @transaction.atomic
    def update(self, instance, validated_data):
        items_data = validated_data.pop("items", None)

        # Update the editable purchase order fields.
        for field, value in validated_data.items():
            setattr(instance, field, value)

        instance.save()

        # Preserve existing items if PATCH omitted "items".
        if items_data is None:
            return instance

        # Replace existing items with the submitted items.
        # The transaction ensures the database changes roll back
        # together if recalculation or saving fails.
        instance.items.all().delete()

        discount = validated_data.get(
            "discount",
            instance.discount,
        )
        round_off = validated_data.get(
            "round_off",
            instance.round_off,
        )

        self._calculate_totals(
            instance,
            items_data,
            discount,
            round_off,
        )

        return instance




class PurchaseOrderListSerializer(serializers.ModelSerializer):
    vendor_name = serializers.CharField(
        source="vendor.name",
        read_only=True,
    )


    created_by_name = serializers.SerializerMethodField()
    created_by_role = serializers.SerializerMethodField()
    linked_bill = serializers.SerializerMethodField()

    class Meta:
        model = PurchaseOrder
        fields = [
            "id",
            "po_number",
            "vendor",
            "vendor_name",
            "pr_reference",
            "order_date",
            "expected_delivery_date",
            "total_amount",
            "status",
            "receipt_status",
            "bill_status",
            "linked_bill",
            "created_by",
            "created_by_name",
            "created_by_role",
            "created_at",
        ]

    def get_linked_bill(self, obj):
        from finance.bill.models import Bill
        bill = Bill.objects.filter(
            company=obj.company,
            po_reference__iexact=obj.po_number
        ).first()
        return bill.bill_number if bill else "-"

    def get_created_by_name(self, obj):
        if not obj.created_by:
            return None

        user = obj.created_by

        return (
            getattr(user, "get_full_name", lambda: "")()
            or getattr(user, "username", None)
            or str(user)
        )

    def get_created_by_role(self, obj):
        user = obj.created_by

        if not user:
            return None

        if getattr(user, "is_super_admin", False):
            return "Super Admin"

        if getattr(user, "is_company_admin", False):
            return "Company Admin"

        if getattr(user, "is_employee", False):
            return "Employee"

        if getattr(user, "is_staff", False):
            return "Staff"

        return "User"

class VendorDropdownSerializer(serializers.ModelSerializer):

    class Meta:
        model = Vendor
        fields = [
            "id",
            "vendor_id",
            "name",
            "billing_address",
            "city",
            "state",
            "country",
            "postal",
            "phno",
            "admin_email",
            "financial_email",
            "credit_limit",
            "payment_term",
        ]


class WarehouseDropdownSerializer(serializers.ModelSerializer):
    class Meta:
        model = Warehouse
        fields = [
            "id",
            "code",
            "warehouse_name",
        ]

class ProductDropdownSerializer(serializers.ModelSerializer):
    hs_code = serializers.CharField(source="hsn_sac_code", read_only=True)
    name = serializers.CharField(source="product_name", read_only=True)

    class Meta:
        model = Product
        fields = [
            "id",
            "code",
            "name",
            "product_name",
            "sku",
            "unit",
            "hs_code",
            "hsn_sac_code",
            "cost_price",
            "tax_rate",
            "tax_type",
            "description",
        ]

from rest_framework import serializers

from .models import PurchaseItem, PurchaseStockAdjustment


from rest_framework import serializers

from .models import PurchaseItem, PurchaseStockAdjustment


class PurchaseItemListSerializer(serializers.ModelSerializer):

    stock_status = serializers.CharField(read_only=True)

    company_name = serializers.CharField(
        source="company.name",
        read_only=True
    )

    class Meta:
        model = PurchaseItem
        fields = [
            "id",
            "company",
            "company_name",
            "item_name",
            "description",
            "hs_code",
            "unit",
            "current_stock",
            "reorder_level",
            "stock_status",
            "is_active",
            "created_at",
            "updated_at",
        ]


class PurchaseStockAdjustmentSerializer(serializers.ModelSerializer):

    # Optional reorder level supplied during a stock update.
    # This is not a field in PurchaseStockAdjustment itself.
    reorder_level = serializers.DecimalField(
        max_digits=14,
        decimal_places=2,
        min_value=Decimal("0.00"),
        required=False,
        write_only=True
    )

    class Meta:
        model = PurchaseStockAdjustment

        fields = [
            "id",
            "purchase_item",
            "adjustment_type",
            "quantity",
            "previous_stock",
            "new_stock",
            "reason",
            "adjustment_date",
            "reorder_level",
            "created_by",
            "created_at",
        ]

        read_only_fields = [
            "id",
            "purchase_item",
            "previous_stock",
            "new_stock",
            "created_by",
            "created_at",
        ]

    def validate_quantity(self, value):
        if value <= 0:
            raise serializers.ValidationError(
                "Quantity must be greater than zero."
            )
        return value

    def validate_reason(self, value):
        if not value or not value.strip():
            raise serializers.ValidationError(
                "Reason is required."
            )
        return value.strip()

    def create(self, validated_data):
        # Remove reorder_level because it belongs to PurchaseItem,
        # not PurchaseStockAdjustment.
        validated_data.pop("reorder_level", None)

        return super().create(validated_data)