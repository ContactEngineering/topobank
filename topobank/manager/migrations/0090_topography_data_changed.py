"""
Add `Topography.data_changed`: whether the data of a measurement may have changed
without its analyses having been outdated for it.

Existing measurements whose last processing succeeded start without the flag:
their analyses were outdated when it was recorded. All others (never processed,
in progress, failed) start with it, as new measurements do.
"""

from django.db import migrations, models


def flag_unsettled(apps, schema_editor):
    Topography = apps.get_model("manager", "Topography")
    Topography._base_manager.exclude(task_state="su").update(data_changed=True)


class Migration(migrations.Migration):

    dependencies = [
        ("manager", "0089_backfill_derived_folder_and_kind"),
    ]

    operations = [
        migrations.AddField(
            model_name="topography",
            name="data_changed",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.RunPython(flag_unsettled, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="topography",
            name="data_changed",
            field=models.BooleanField(default=True, editable=False),
        ),
    ]
