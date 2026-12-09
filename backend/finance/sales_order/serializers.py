from decimal import Decimal

from django.db import transaction
from rest_framework import serializers

from superadmin.models import Company
from finance.customer.models import Customer
from finance.product.models import Product
from finance.quotation.models import Quotation, QuotationItem

from .models import SalesOrder, SalesOrderItem
from finance.warehouse.models import Warehouse

# =========================================================
# HELPERS
# =========================================================

def get_user_name(user):

    if not user:
        return ""

    full_name = ""

    try:
        full_name = user.get_full_name()
    except Exception:
        pass

    return (
        full_name
        or getattr(user, "username", "")
        or getattr(user, "email", "")
    )


def get_user_role(user):

    if not user:
        return ""

    if (
        getattr(user, "is_super_admin", False)
        or getattr(user, "is_superadmin", False)
    ):
        return "Super Admin"

    if getattr(user, "is_company_admin", False):
        return "Company Admin"

    if getattr(user, "is_employee", False):
        return "Employee"

    role = getattr(user, "role", "")

    if role:
        return str(role)

    return ""


# =========================================================
# QUOTATION ITEM FLEXIBLE FIELD
# =========================================================

class QuotationItemFlexibleField(serializers.PrimaryKeyRelatedField):
    def to_internal_value(self, data):
        if data is None or data == "" or data == 0:
            return None
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError:
            # Handle stale / non-existent PK gracefully instead of crashing
            return None


# =========================================================
# SALES ORDER ITEM SERIALIZER
# =========================================================

class SalesOrderItemSerializer(serializers.ModelSerializer):

    quotation_item = QuotationItemFlexibleField(
        queryset=QuotationItem.objects.all(),
        required=False,
        allow_null=True,
    )

    product_name = serializers.SerializerMethodField()

    remaining_quantity = serializers.SerializerMethodField()

    class Meta:

        model = SalesOrderItem

        fields = [
            "id",

            "quotation_item",

            "product",
            "product_name",

            "service_name",
            "description",

            "quantity",
            "delivered_quantity",
            "remaining_quantity",

            "hs_code",

            "rate",

            "vat_percentage",

            "amount_before_vat",
            "vat_amount",
            "amount",
        ]

        read_only_fields = [
            "id",
            "product_name",
            "remaining_quantity",
            "amount_before_vat",
            "vat_amount",
            "amount",
        ]

    def get_product_name(self, obj):

        if obj.product:
            return obj.product.product_name

        return ""

    def get_remaining_quantity(self, obj):

        return obj.remaining_quantity





# =========================================================
# FULL SALES ORDER SERIALIZER
# =========================================================

class SalesOrderSerializer(serializers.ModelSerializer):

    quotation = serializers.PrimaryKeyRelatedField(
        queryset=Quotation.objects.all(),
        required=False,
        allow_null=True
    )

    customer = serializers.PrimaryKeyRelatedField(
        queryset=Customer.objects.all(),
        required=False,
        allow_null=True
    )

    company = serializers.PrimaryKeyRelatedField(
        queryset=Company.objects.all(),
        required=False,
        allow_null=True,
    )

    quote_reference = serializers.SerializerMethodField()

    created_by_name = serializers.SerializerMethodField()

    created_by_role = serializers.SerializerMethodField()

    items = SalesOrderItemSerializer(
        many=True,
        required=False
    )

    class Meta:

        model = SalesOrder

        fields = [

            "id",

            "so_number",

            "quotation",
            "quote_reference",

            "company",

            "company_name",
            "company_email",
            "company_phone",
            "company_address",

            "customer",

            "customer_name",
            "customer_email",
            "customer_phone",
            "customer_address",

            "warehouse",

            "order_date",
            "delivery_date",
            "due_date",

            "payment_terms",

            "order_status",
            "delivery_status",

            "subtotal",
            "total_vat",
            "discount",
            "round_off",
            "order_value",

            "notes",

            "items",

            "created_by",
            "created_by_name",
            "created_by_role",

            "created_at",
            "updated_at",
        ]

        read_only_fields = [

            "id",
            "so_number",

            "quote_reference",

            "company_name",
            "company_email",
            "company_phone",
            "company_address",

            "delivery_status",

            "subtotal",
            "total_vat",
            "order_value",

            "created_by",
            "created_by_name",
            "created_by_role",

            "created_at",
            "updated_at",
        ]

    # ---------------------------------------------------------
    # CREATED BY & QUOTE REFERENCE
    # ---------------------------------------------------------

    def get_validators(self):
        validators = super().get_validators()
        return [
            v for v in validators
            if not getattr(v, "fields", None) or set(v.fields) != {"company", "quotation"}
        ]

    def get_quote_reference(self, obj):
        if obj.quotation:
            return getattr(obj.quotation, "quote_number", "") or ""
        return ""

    def get_created_by_name(self, obj):

        return get_user_name(obj.created_by)

    def get_created_by_role(self, obj):

        return get_user_role(obj.created_by)

    # ---------------------------------------------------------
    # VALIDATION
    # ---------------------------------------------------------

    def validate(self, attrs):

        request = self.context.get("request")

        quotation = attrs.get(
            "quotation",
            getattr(self.instance, "quotation", None)
        )

        user = getattr(request, "user", None)
        company = (
            attrs.get("company")
            or getattr(self.instance, "company", None)
            or getattr(quotation, "company", None)
            or getattr(user, "company", None)
        )
        if not company:
            raise serializers.ValidationError({"company": "Company is required."})

        if not self.instance or "company" in attrs:
            attrs["company"] = company

        customer = attrs.get(
            "customer",
            getattr(self.instance, "customer", None)
        )

        warehouse = attrs.get(
            "warehouse",
            getattr(self.instance, "warehouse", None)
        )

        # -----------------------------------------------------
        # CREATE: GET COMPANY/CUSTOMER FROM QUOTATION
        # -----------------------------------------------------

        if quotation:
            if not customer:

                customer = quotation.customer
                attrs["customer"] = customer

            # Quotation must belong to company

            if quotation.company_id != company.id:

                raise serializers.ValidationError({
                    "quotation":
                        "Quotation does not belong to the selected company."
                })

            # Customer must belong to same company

            if customer.company_id != company.id:

                raise serializers.ValidationError({
                    "customer":
                        "Customer does not belong to the selected company."
                })

            # Do not allow rejected quotation

            if quotation.status == "rejected":

                raise serializers.ValidationError({
                    "quotation":
                        "A rejected quotation cannot be converted to a Sales Order."
                })

            # Ensure unique quotation per company
            if company:
                existing_so = SalesOrder.objects.filter(
                    company=company,
                    quotation=quotation
                )
                if self.instance:
                    existing_so = existing_so.exclude(pk=self.instance.pk)
                if existing_so.exists():
                    raise serializers.ValidationError({
                        "quotation": "A Sales Order has already been created for this quotation. Each quotation can only be converted into one Sales Order."
                    })
        else:
            if not customer:
                customer_name = attrs.get(
                    "customer_name", getattr(self.instance, "customer_name", "")
                )
                if not customer_name.strip():
                    raise serializers.ValidationError({
                        "customer": "Select a customer or enter a name for a new customer."
                    })

                if not self.instance:
                    for order_field, customer_field in (
                        ("customer_name", "customer_name"),
                        ("customer_phone", "phno"),
                    ):
                        max_length = Customer._meta.get_field(customer_field).max_length
                        if len(attrs.get(order_field, "")) > max_length:
                            raise serializers.ValidationError({
                                order_field: f"Ensure this field has no more than {max_length} characters."
                            })

            if customer and company and customer.company_id != company.id:
                raise serializers.ValidationError({
                    "customer": "Customer does not belong to the selected company."
                })

        items = attrs.get("items")
        if items is not None:
            item_errors = [{} for _ in items]
            for index, item in enumerate(items):
                product = item.get("product")
                if product and product.company_id != company.id:
                    item_errors[index]["product"] = "Product does not belong to the selected company."
                if not quotation:
                    item.pop("quotation_item", None)
            if any(item_errors):
                raise serializers.ValidationError({"items": item_errors})
        elif self.instance and company.id != self.instance.company_id:
            if self.instance.items.filter(product__isnull=False).exclude(
                product__company=company
            ).exists():
                raise serializers.ValidationError({
                    "items": "Products must belong to the selected company."
                })

        # -----------------------------------------------------
        # WAREHOUSE COMPANY VALIDATION
        # -----------------------------------------------------

        if warehouse and company:

            if warehouse.company_id != company.id:

                raise serializers.ValidationError({
                    "warehouse":
                        "Warehouse does not belong to the selected company."
                })

        # -----------------------------------------------------
        # DATE VALIDATION
        # -----------------------------------------------------

        order_date = attrs.get(
            "order_date",
            getattr(self.instance, "order_date", None)
        )

        delivery_date = attrs.get(
            "delivery_date",
            getattr(self.instance, "delivery_date", None)
        )

        due_date = attrs.get(
            "due_date",
            getattr(self.instance, "due_date", None)
        )

        if order_date and delivery_date:

            if delivery_date < order_date:

                raise serializers.ValidationError({
                    "delivery_date":
                        "Delivery date cannot be before order date."
                })

        if order_date and due_date:

            if due_date < order_date:

                raise serializers.ValidationError({
                    "due_date":
                        "Due date cannot be before order date."
                })

        # -----------------------------------------------------
        # COMPANY USER ISOLATION
        # -----------------------------------------------------

        if user:
            is_super_admin = (
                getattr(user, "is_super_admin", False)
                or getattr(user, "is_superadmin", False)
            )

            if not is_super_admin:

                user_company = getattr(
                    user,
                    "company",
                    None
                )

                if (
                    not user_company
                    or company.id != user_company.id
                ):

                    raise serializers.ValidationError({
                        "company":
                            "You cannot create a Sales Order for another company."
                    })

        return attrs

    # ---------------------------------------------------------
    # SNAPSHOT COMPANY
    # ---------------------------------------------------------

    def set_company_snapshot(self, sales_order):

        company = sales_order.company

        sales_order.company_name = (
            getattr(company, "name", "")
            or ""
        )

        sales_order.company_email = (
            getattr(company, "email", "")
            or ""
        )

        sales_order.company_phone = (
            getattr(company, "contact_number", "")
            or ""
        )

        address_parts = []

        company_address = getattr(
            company,
            "address",
            ""
        )

        if company_address:
            address_parts.append(
                str(company_address)
            )

        location = getattr(
            company,
            "location",
            ""
        )

        if location:
            address_parts.append(
                str(location)
            )

        sales_order.company_address = ", ".join(
            address_parts
        )

    # ---------------------------------------------------------
    # SNAPSHOT CUSTOMER
    # ---------------------------------------------------------

    def set_customer_snapshot(self, sales_order):

        customer = sales_order.customer
        if not customer:
            return

        sales_order.customer_name = (
            getattr(customer, "customer_name", "")
            or ""
        )

        sales_order.customer_email = (
            getattr(customer, "admin_email", "")
            or getattr(customer, "financial_email", "")
            or ""
        )

        sales_order.customer_phone = (
            getattr(customer, "phone", "")
            or getattr(customer, "phno", "")
            or ""
        )

        address_parts = []

        billing_address = getattr(
            customer,
            "billing_address",
            ""
        )

        if billing_address:
            address_parts.append(
                str(billing_address)
            )

        city = getattr(customer, "city", "")

        if city:
            address_parts.append(str(city))

        state = getattr(customer, "state", "")

        if state:
            address_parts.append(str(state))

        country = getattr(customer, "country", "")

        if country:
            address_parts.append(str(country))

        postal_code = getattr(
            customer,
            "postal_code",
            ""
        )

        if postal_code:
            address_parts.append(
                str(postal_code)
            )

        sales_order.customer_address = ", ".join(
            address_parts
        )

    # ---------------------------------------------------------
    # CREATE ITEM FROM QUOTATION
    # ---------------------------------------------------------

    def create_item_from_quotation(
        self,
        sales_order,
        quotation_item
    ):

        item = SalesOrderItem.objects.create(

            sales_order=sales_order,

            quotation_item=quotation_item,

            product=quotation_item.product,

            service_name=quotation_item.service_name,

            description=quotation_item.description,

            quantity=quotation_item.quantity,

            delivered_quantity=Decimal("0.00"),

            hs_code=quotation_item.hs_code,

            rate=quotation_item.rate,

            vat_percentage=quotation_item.vat_percentage,
        )

        return item
    
    def reserve_product_stock(self, sales_order):
        """
        Deduct ordered quantity from current_stock
        and add the same quantity to reserved_qty.
        """

        for item in sales_order.items.select_related("product").all():

            product = item.product

            # Services do not require stock reservation
            if not product or product.product_type == "service":
                continue

            quantity = int(item.quantity)

            # Lock product row to prevent simultaneous stock updates
            locked_product = (
                Product.objects
                .select_for_update()
                .get(pk=product.pk)
            )

            if locked_product.current_stock < quantity:
                raise serializers.ValidationError({
                    "stock": (
                        f"Insufficient stock for "
                        f"{locked_product.product_name}. "
                        f"Available: {locked_product.current_stock}, "
                        f"Required: {quantity}"
                    )
                })

            locked_product.current_stock -= quantity
            locked_product.reserved_qty += quantity

            locked_product.save(
                update_fields=[
                    "current_stock",
                    "reserved_qty",
                ]
            )

    # ---------------------------------------------------------
    # CREATE
    # ---------------------------------------------------------

    @transaction.atomic
    def create(self, validated_data):

        items_data = validated_data.pop(
            "items",
            []
        )

        request = self.context.get("request")

        quotation = validated_data.get(
            "quotation"
        )

        # -----------------------------------------------------
        # CREATED BY
        # -----------------------------------------------------

        if request and request.user:

            validated_data["created_by"] = request.user

        # -----------------------------------------------------
        # SNAPSHOT
        # -----------------------------------------------------

        sales_order = SalesOrder(
            **validated_data
        )

        if not sales_order.customer:
            customer_name = sales_order.customer_name.strip()
            customer = Customer.objects.filter(
                company=sales_order.company,
                customer_name__iexact=customer_name,
            ).first()
            if customer is None:
                customer = Customer.objects.create(
                    company=sales_order.company,
                    customer_name=customer_name,
                    company_name=customer_name,
                    billing_address=sales_order.customer_address,
                    phno=sales_order.customer_phone,
                    financial_email=sales_order.customer_email,
                    industry="other",
                    currency="SAR",
                    created_by=sales_order.created_by,
                )
            sales_order.customer = customer

        self.set_company_snapshot(
            sales_order
        )

        self.set_customer_snapshot(
            sales_order
        )

        sales_order.save()

        # -----------------------------------------------------
        # ITEMS
        #
        # If frontend doesn't send items,
        # automatically copy quotation items.
        # -----------------------------------------------------

        if items_data:

            for item_data in items_data:

                quotation_item = item_data.get(
                    "quotation_item"
                )

                if quotation_item:

                    if quotation and quotation_item.quotation_id != quotation.id:
                        matched = quotation.items.filter(
                            product=item_data.get("product")
                        ).first()
                        item_data["quotation_item"] = matched

                elif quotation:
                    matched = quotation.items.filter(
                        product=item_data.get("product")
                    ).first()
                    if matched:
                        item_data["quotation_item"] = matched

                SalesOrderItem.objects.create(
                    sales_order=sales_order,
                    **item_data
                )

        elif quotation:

            quotation_items = (
                quotation.items
                .select_related("product")
                .all()
            )

            for quotation_item in quotation_items:

                self.create_item_from_quotation(
                    sales_order,
                    quotation_item
                )

        # -----------------------------------------------------
        # CALCULATE TOTALS
        # -----------------------------------------------------

        sales_order.calculate_totals()

        sales_order.update_delivery_status()

        # Reserve product stock
        self.reserve_product_stock(sales_order)

        # -----------------------------------------------------
        # MARK QUOTATION AS CONVERTED
        # -----------------------------------------------------

        if quotation:

            if quotation.status != "converted":

                quotation.status = "converted"

                quotation.save(
                    update_fields=["status"]
                )

        return sales_order

    # ---------------------------------------------------------
    # UPDATE
    # ---------------------------------------------------------

    @transaction.atomic
    def update(
        self,
        instance,
        validated_data
    ):

        items_data = validated_data.pop(
            "items",
            None
        )

        # -----------------------------------------------------
        # UPDATE NORMAL FIELDS
        # -----------------------------------------------------

        for attr, value in validated_data.items():

            setattr(
                instance,
                attr,
                value
            )

        self.set_company_snapshot(
            instance
        )

        self.set_customer_snapshot(
            instance
        )

        instance.save()

        # -----------------------------------------------------
        # REPLACE ITEMS IF PROVIDED
        # -----------------------------------------------------

        if items_data is not None:

            instance.items.all().delete()

            for item_data in items_data:

                quotation_item = item_data.get(
                    "quotation_item"
                )

                if quotation_item:

                    if (
                        instance.quotation_id
                        and quotation_item.quotation_id != instance.quotation_id
                    ):
                        matched = QuotationItem.objects.filter(
                            quotation_id=instance.quotation_id,
                            product=item_data.get("product")
                        ).first()
                        item_data["quotation_item"] = matched

                elif instance.quotation_id:
                    matched = QuotationItem.objects.filter(
                        quotation_id=instance.quotation_id,
                        product=item_data.get("product")
                    ).first()
                    if matched:
                        item_data["quotation_item"] = matched

                SalesOrderItem.objects.create(
                    sales_order=instance,
                    **item_data
                )

        elif "quotation" in validated_data and instance.quotation_id is None:
            instance.items.filter(quotation_item__isnull=False).update(quotation_item=None)

        # -----------------------------------------------------
        # TOTALS
        # -----------------------------------------------------

        instance.calculate_totals()

        instance.update_delivery_status()

        return instance


class SalesOrderProductSerializer(serializers.ModelSerializer):
    class Meta:
        model = Product
        fields = (
            "id",
            "code",
            "product_name",
            "product_type",
            "sku",
            "unit",
            "description",
            "hsn_sac_code",
            "selling_price",
            "tax_rate",
            "tax_type",
        )
        read_only_fields = fields


# =========================================================
# LIST SERIALIZER
# =========================================================

class SalesOrderListSerializer(
    serializers.ModelSerializer
):

    quote_reference = serializers.SerializerMethodField()

    created_by_name = serializers.SerializerMethodField()

    created_by_role = serializers.SerializerMethodField()

    class Meta:

        model = SalesOrder

        fields = [

            "id",

            "so_number",

            "customer",

            "customer_name",

            "quote_reference",

            "order_date",

            "delivery_date",

            "due_date",

            "order_value",

            "order_status",

            "delivery_status",

            "payment_terms",

            "warehouse",

            "created_by_name",

            "created_by_role",

            "created_at",
        ]

    def get_quote_reference(self, obj):
        if obj.quotation:
            return getattr(obj.quotation, "quote_number", "") or ""
        return ""

    def get_created_by_name(self, obj):

        return get_user_name(
            obj.created_by
        )

    def get_created_by_role(self, obj):

        return get_user_role(
            obj.created_by
        )


# =========================================================
# QUOTATION PREFILL SERIALIZER
# =========================================================

class SalesOrderQuotationSerializer(
    serializers.ModelSerializer
):

    company_name = serializers.CharField(
        source="company.name",
        read_only=True
    )

    company_email = serializers.EmailField(
        source="company.email",
        read_only=True
    )

    company_phone = serializers.CharField(
        source="company.contact_number",
        read_only=True
    )

    customer_name = serializers.CharField(
        source="customer.customer_name",
        read_only=True
    )

    customer_email = serializers.SerializerMethodField()

    customer_phone = serializers.SerializerMethodField()

    customer_address = serializers.SerializerMethodField()

    items = serializers.SerializerMethodField()

    class Meta:

        model = Quotation

        fields = [

            "id",
            "quote_number",

            "company",
            "company_name",
            "company_email",
            "company_phone",

            "customer",
            "customer_name",
            "customer_email",
            "customer_phone",
            "customer_address",

            "issue_date",
            "valid_till",
            "status",

            "sub_total",
            "total_vat",
            "discount",
            "round_off",
            "quote_amount",
            "negotiation_amount",

            "notes",

            "items",
        ]

    def get_customer_email(self, obj):

        customer = obj.customer

        return (
            getattr(customer, "admin_email", "")
            or getattr(customer, "financial_email", "")
            or ""
        )

    def get_customer_phone(self, obj):

        customer = obj.customer

        return (
            getattr(customer, "phone", "")
            or getattr(customer, "phno", "")
            or ""
        )

    def get_customer_address(self, obj):

        customer = obj.customer

        parts = []

        for field in [
            "billing_address",
            "city",
            "state",
            "country",
            "postal_code",
        ]:

            value = getattr(
                customer,
                field,
                ""
            )

            if value:
                parts.append(
                    str(value)
                )

        return ", ".join(parts)

    def get_items(self, obj):

        items = obj.items.select_related(
            "product"
        ).all()

        return [

            {
                "quotation_item": item.id,

                "product": (
                    item.product_id
                    if item.product
                    else None
                ),

                "product_name": (
                    item.product.product_name
                    if item.product
                    else ""
                ),

                "service_name": item.service_name,

                "description": item.description,

                "quantity": item.quantity,

                "hs_code": item.hs_code,

                "rate": item.rate,

                "vat_percentage":
                    item.vat_percentage,

                "vat_amount":
                    item.vat_amount,

                "amount":
                    item.amount,
            }

            for item in items
        ]
    
class CustomerSalesOrderSerializer(serializers.ModelSerializer):
    quotation_ref = serializers.CharField(
        source="quotation.quote_number",
        read_only=True,
    )

    invoice_status = serializers.SerializerMethodField()

    class Meta:
        model = SalesOrder
        fields = [
            "id",
            "so_number",
            "quotation_ref",
            "order_date",
            "delivery_date",
            "order_value",
            "order_status",
            "delivery_status",
            "invoice_status",
        ]

    def get_invoice_status(self, obj):
        invoices = obj.invoices.all()

        if not invoices.exists():
            return "Not Invoiced"

        statuses = set(
            invoices.values_list("payment_status", flat=True)
        )

        if statuses and statuses.issubset({"paid"}):
            return "Paid"

        if "overdue" in statuses:
            return "Overdue"

        if "partially_paid" in statuses:
            return "Partially Paid"

        if "pending" in statuses:
            return "Pending"

        return ", ".join(
            sorted(
                status.replace("_", " ").title()
                for status in statuses
            )
        )
