"""
Data versions of datasets, and when the data of datasets and measurements changed.

The version of the code before this one keeps inserting datasets during the
deployment, and after a rollback. It does not know `data_version`, which
therefore gets its default in the database.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("manager", "0097_topography_scan_line_detrend_modes"),
    ]

    operations = [
        migrations.AddField(
            model_name="surface",
            name="data_version",
            field=models.PositiveIntegerField(db_default=1, default=1, editable=False),
        ),
        migrations.AddField(
            model_name="surface",
            name="data_changed_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="topography",
            name="data_changed_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
    ]
