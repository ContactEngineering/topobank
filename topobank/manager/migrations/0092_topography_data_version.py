"""
Add `Topography.data_version` and `derived_version`.

Every measurement's data starts at version 1. Its derived files are taken to be
of that version unless the measurement has a change that is yet to be
announced (`data_changed`): until now, such a change was announced by the run
that wrote the files anew.
"""

from django.db import migrations, models


def mark_current(apps, schema_editor):
    Topography = apps.get_model("manager", "Topography")
    Topography._base_manager.filter(
        derived__isnull=False, data_changed=False
    ).update(derived_version=1)


class Migration(migrations.Migration):
    dependencies = [
        ("manager", "0091_pyramid_step_records"),
    ]

    operations = [
        migrations.AddField(
            model_name="topography",
            name="data_version",
            field=models.PositiveIntegerField(default=1, editable=False),
        ),
        migrations.AddField(
            model_name="topography",
            name="derived_version",
            field=models.PositiveIntegerField(default=0, editable=False),
        ),
        migrations.RunPython(mark_current, migrations.RunPython.noop),
    ]
