from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("manager", "0095_topography_detected_processing"),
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
