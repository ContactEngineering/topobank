import unicodedata

from django.db import migrations, models

BATCH_SIZE = 2000


def _category_key(value):
    # Frozen copy of topobank.properties.categories.category_key as of this
    # migration: a migration must not change when the function does.
    return unicodedata.normalize("NFC", value).strip().lower()


def fill_category_keys(apps, schema_editor):
    # Every query on the database being migrated, which need not be the
    # default one.
    properties = apps.get_model("properties", "Property").objects.using(
        schema_editor.connection.alias
    )
    batch = []
    rows = properties.filter(value_categorical__isnull=False).only(
        "pk", "value_categorical"
    )
    for prop in rows.iterator(chunk_size=BATCH_SIZE):
        prop.category_key = _category_key(prop.value_categorical)
        batch.append(prop)
        if len(batch) >= BATCH_SIZE:
            properties.bulk_update(batch, ["category_key"])
            batch = []
    if batch:
        properties.bulk_update(batch, ["category_key"])


class Migration(migrations.Migration):

    dependencies = [
        ("properties", "0003_add_performance_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="property",
            name="category_key",
            field=models.CharField(blank=True, editable=False, null=True),
        ),
        # Reversing drops the column, so there is nothing to undo.
        migrations.RunPython(fill_category_keys, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="property",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("category_key__isnull", True),
                    ("value_categorical__isnull", True),
                )
                | models.Q(
                    ("category_key__isnull", False),
                    ("value_categorical__isnull", False),
                ),
                name="property_category_key_iff_categorical",
            ),
        ),
    ]
