
from decimal import Decimal

from django.db import models
from django.conf import settings
from django.core.validators import MinValueValidator
from django.db.models import Sum

from shared.models import TimeStampedModel


class Product(TimeStampedModel):

    PRODUCT_TYPE_CHOICES = (
        ("product", "Product"),
        ("service", "Service"),
    )

    STATUS_CHOICES = (
        ("active", "Active"),
        ("inactive", "Inactive"),
    )

    UNIT_CHOICES = (
        ("PCS", "Piece (PCS)"),
        ("Box", "Box"),
        ("Pack", "Pack"),
        ("Month", "Month"),
        ("Project", "Project"),
        ("Set", "Set"),
        ("Kg", "Kilogram (Kg)"),
        ("Meter", "Meter"),
        ("Other", "Other"),
    )

    TAX_TYPE_CHOICES = (
        ("vat", "VAT"),
        ("inclusive", "Inclusive"),
        ("exclusive", "Exclusive"),
        ("exempt", "Exempt"),
        ("none", "None"),
    )

    id = models.BigAutoField(primary_key=True)

    company = models.ForeignKey(
        "superadmin.Company",
        on_delete=models.CASCADE,
        related_name="products"
    )

    code = models.CharField(max_length=50, blank=True)

    product_name = models.CharField(max_length=200)

    product_type = models.CharField(
        max_length=20,
        choices=PRODUCT_TYPE_CHOICES,
        default="product"
    )

    sku = models.CharField(
        max_length=100,
        blank=True,
        default=""
    )

    category = models.ForeignKey(
        "category.Category",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="products"
    )

    sub_category = models.ForeignKey(
        "category.Category",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sub_category_products"
    )

    # Legacy field retained for existing records and API compatibility.
    # New warehouse allocation is maintained in ProductBatch.
    warehouse = models.ForeignKey(
        "warehouse.Warehouse",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="products"
    )

    brand = models.CharField(
        max_length=100,
        blank=True,
        default=""
    )

    supplier = models.CharField(
        max_length=150,
        blank=True,
        default=""
    )

    unit = models.CharField(
        max_length=50,
        choices=UNIT_CHOICES,
        default="PCS"
    )

    hsn_sac_code = models.CharField(
        max_length=50,
        blank=True,
        default=""
    )

    # Legacy product-level prices.
    # New batch transactions must use ProductBatch prices.
    cost_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00")
    )

    selling_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00")
    )

    # Legacy stock fields.
    opening_stock_qty = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00")
    )

    quantity = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00")
    )

    current_stock = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00")
    )

    reserved_qty = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00")
    )

    reorder_level = models.IntegerField(default=10)

    tax_type = models.CharField(
        max_length=20,
        choices=TAX_TYPE_CHOICES,
        default="vat"
    )

    tax_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0.00")
    )

    description = models.TextField(
        blank=True,
        default=""
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="active"
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_products"
    )

    
    def get_total_stock(self):

        if self.product_type == "service":
            return Decimal("0.00")

        if self.batches.exists():

            return self.batches.filter(
                status="active"
            ).aggregate(
                total=Sum("current_stock")
            )["total"] or Decimal("0.00")

        return self.current_stock


    def get_total_reserved_stock(self):
        if self.product_type == "service":
            return Decimal("0.00")

        batch_count = self.batches.exists()

        if batch_count:
            return self.batches.filter(
                status="active"
            ).aggregate(
                total=Sum("reserved_qty")
            )["total"] or Decimal("0.00")

        return self.reserved_qty

    @property
    def stock_status(self):

        if self.product_type == "service":
            return "In Stock"

        stock = self.get_total_stock()

        if stock <= 0:
            return "Out of Stock"

        if stock < self.reorder_level:
            return "Low Stock"

        return "In Stock"

    @property
    def inventory_value(self):
        """
        Inventory value is based on batch cost prices,
        not selling prices.
        """

        if self.product_type == "service":
            return Decimal("0.00")

        batches = self.batches.filter(status="active")

        if batches.exists():
            value = Decimal("0.00")

            for batch in batches:
                value += batch.current_stock * batch.cost_price

            return value

        return self.current_stock * self.cost_price

    def save(self, *args, **kwargs):

        if not self.code or not str(self.code).strip():
            from .utils import generate_next_product_code
            self.code = generate_next_product_code(self.company)

        if self.pk is None:

            if self.current_stock == 0:
                self.current_stock = (
                    self.opening_stock_qty + self.quantity
                )

            elif (
                self.quantity > 0
                and self.current_stock == self.opening_stock_qty
            ):
                self.current_stock = (
                    self.opening_stock_qty + self.quantity
                )

        else:

            try:
                old_instance = Product.objects.get(pk=self.pk)

                if self.quantity != old_instance.quantity:
                    qty_diff = (
                        self.quantity - old_instance.quantity
                    )

                    self.current_stock += qty_diff

            except Product.DoesNotExist:
                pass

        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.code} - {self.product_name}"

    class Meta:
        db_table = "finance_product"
        ordering = ["-created_at"]

        constraints = [
            models.UniqueConstraint(
                fields=["company", "code"],
                name="unique_product_code_per_company"
            )
        ]


class ProductBatch(TimeStampedModel):

    STATUS_CHOICES = (
        ("active", "Active"),
        ("closed", "Closed"),
        ("expired", "Expired"),
    )

    id = models.BigAutoField(primary_key=True)

    product = models.ForeignKey(
        Product,
        on_delete=models.PROTECT,
        related_name="batches"
    )

    batch_number = models.CharField(
        max_length=100,
        blank=True,
        default="",
    )

    warehouse = models.ForeignKey(
        "warehouse.Warehouse",
        on_delete=models.PROTECT,
        related_name="product_batches"
    )

    cost_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[
            MinValueValidator(Decimal("0.00"))
        ]
    )

    selling_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[
            MinValueValidator(Decimal("0.00"))
        ]
    )

    opening_stock_qty = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[
            MinValueValidator(Decimal("0.00"))
        ]
    )

    current_stock = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[
            MinValueValidator(Decimal("0.00"))
        ]
    )

    reserved_qty = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[
            MinValueValidator(Decimal("0.00"))
        ]
    )

    expiry_date = models.DateField(
        null=True,
        blank=True
    )

    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default="active"
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_product_batches"
    )

    @property
    def available_quantity(self):
        return max(
            self.current_stock - self.reserved_qty,
            Decimal("0.00")
        )

    def save(self, *args, **kwargs):

        if self._state.adding:
            self.current_stock = self.opening_stock_qty

        super().save(*args, **kwargs)

    def __str__(self):
        return (
            f"{self.product.product_name} - "
            f"{self.batch_number or 'NO-BATCH'} - "
            f"{self.warehouse.warehouse_name}"
        )

    class Meta:
        db_table = "finance_product_batch"
        ordering = ["created_at", "id"]

        constraints = [
            models.UniqueConstraint(
                fields=[
                    "product",
                    "warehouse",
                    "batch_number"
                ],
                name="unique_product_batch_warehouse"
            ),

            models.CheckConstraint(
                check=models.Q(current_stock__gte=0),
                name="batch_current_stock_nonnegative"
            ),

            models.CheckConstraint(
                check=models.Q(reserved_qty__gte=0),
                name="batch_reserved_qty_nonnegative"
            ),
        ]
