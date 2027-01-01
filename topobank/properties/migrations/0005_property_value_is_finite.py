from django.db import migrations, models

NOT_FINITE = [float("nan"), float("inf"), float("-inf")]


def delete_properties_that_are_not_finite(apps, schema_editor):
    """Delete the properties whose value is NaN or an infinity: no JSON can
    hold them, so neither the API nor an export could show them."""
    connection = schema_editor.connection
    Property = apps.get_model("properties", "Property")
    # The lock the constraint needs anyway, taken first: no other transaction
    # can add such a value between this deletion and the constraint, which
    # would then fail, and no weaker lock has to be upgraded, which could
    # deadlock. It is released when the migration commits.
    with connection.cursor() as cursor:
        cursor.execute(
            f"LOCK TABLE {connection.ops.quote_name(Property._meta.db_table)} "
            f"IN ACCESS EXCLUSIVE MODE"
        )
    # On the database being migrated, which need not be the default one
    Property.objects.using(connection.alias).filter(
        value_numerical__in=NOT_FINITE
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("properties", "0004_property_category_key"),
    ]

    operations = [
        # Reversing drops the constraint; the deleted properties do not return.
        migrations.RunPython(
            delete_properties_that_are_not_finite, migrations.RunPython.noop
        ),
        migrations.AddConstraint(
            model_name="property",
            constraint=models.CheckConstraint(
                condition=models.Q(("value_numerical__isnull", True))
                | models.Q(
                    ("value_numerical__gt", float("-inf")),
                    ("value_numerical__lt", float("inf")),
                ),
                name="property_value_is_finite",
            ),
        ),
    ]
