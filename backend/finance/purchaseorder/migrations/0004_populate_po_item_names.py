from django.db import migrations


def populate_item_names(apps, schema_editor):
    PurchaseOrderItem = apps.get_model(
        "purchaseorder",
        "PurchaseOrderItem",
    )

    PurchaseOrderItem.objects.filter(
        item_name=""
    ).update(
        item_name="Previously Added Item"
    )


class Migration(migrations.Migration):

    dependencies = [
        (
            "purchaseorder",
            "0003_remove_purchaseorder_warehouse_and_more",
        ),
    ]

    operations = [
        migrations.RunPython(
            populate_item_names,
            migrations.RunPython.noop,
        ),
    ]