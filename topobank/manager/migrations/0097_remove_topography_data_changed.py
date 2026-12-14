from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("manager", "0096_data_versions_of_surfaces"),
        # Reads `data_changed` before it goes
        ("analysis", "0072_record_data_versions"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="topography",
            name="data_changed",
        ),
    ]
