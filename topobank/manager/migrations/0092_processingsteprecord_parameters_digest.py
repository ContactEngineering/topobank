from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("manager", "0091_pyramid_step_records"),
    ]

    operations = [
        migrations.AddField(
            model_name="processingsteprecord",
            name="parameters_digest",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
    ]
