from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("manager", "0096_topography_scan_line_detrend_modes"),
    ]

    operations = [
        migrations.AddField(
            model_name="surface",
            name="data_version",
            field=models.PositiveIntegerField(default=1, editable=False),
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
