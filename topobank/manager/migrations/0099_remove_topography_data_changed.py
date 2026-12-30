"""
Remove `Topography.data_changed` from the model, but not from the database.

The version of the code before this one keeps reading and writing the column
during the deployment, and after a rollback. This version does not write it, so
it gets a default in the database. A later release drops the column, with
`DROP COLUMN IF EXISTS`: this migration dropped it before it was released.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("manager", "0098_data_versions_of_surfaces"),
        # Reads `data_changed` before it goes
        ("analysis", "0073_record_data_versions"),
    ]

    operations = [
        migrations.AlterField(
            model_name="topography",
            name="data_changed",
            field=models.BooleanField(db_default=True, default=True, editable=False),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="topography",
                    name="data_changed",
                ),
            ],
        ),
    ]
