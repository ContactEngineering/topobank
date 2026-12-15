from django.db import connection as default_connection
from django.db import migrations, models


def initialize_positions(apps, schema_editor):
    """Number the measurements of each dataset in the order users saw them
    until now: by measurement date (measurements without a date last), then
    by upload order. Soft-deleted measurements are numbered too, so that they
    return to their place if restored."""
    connection = (
        default_connection if schema_editor is None else schema_editor.connection
    )
    Topography = apps.get_model("manager", "Topography")
    table = connection.ops.quote_name(Topography._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            UPDATE {table} AS t
            SET position = numbered.position
            FROM (
                SELECT id, ROW_NUMBER() OVER (
                    PARTITION BY surface_id
                    ORDER BY measurement_date ASC NULLS LAST, id ASC
                ) - 1 AS position
                FROM {table}
            ) AS numbered
            WHERE t.id = numbered.id
            """
        )


class Migration(migrations.Migration):

    dependencies = [
        ("manager", "0098_remove_topography_data_changed"),
    ]

    operations = [
        migrations.AddField(
            model_name="topography",
            name="position",
            field=models.PositiveIntegerField(default=0, editable=False),
            preserve_default=False,
        ),
        migrations.RunPython(initialize_positions, migrations.RunPython.noop),
        migrations.AlterModelOptions(
            name="topography",
            options={
                "default_manager_name": "objects",
                "ordering": ["surface_id", "position", "pk"],
                "verbose_name": "measurement",
                "verbose_name_plural": "measurements",
            },
        ),
        migrations.AddIndex(
            model_name="topography",
            index=models.Index(
                fields=["surface", "position"], name="topography_position_idx"
            ),
        ),
    ]
