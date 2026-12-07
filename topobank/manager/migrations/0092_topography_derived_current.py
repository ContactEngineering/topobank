"""
Add `Topography.derived_current`.

The derived files that are there are taken to be current unless the
measurement has a change that is yet to be announced (`data_changed`): until
now, such a change was announced by the run that wrote the files anew.
"""

from django.db import migrations, models


def mark_current(apps, schema_editor):
    Topography = apps.get_model("manager", "Topography")
    Topography._base_manager.filter(
        derived__isnull=False, data_changed=False
    ).update(derived_current=True)


class Migration(migrations.Migration):
    dependencies = [
        ("manager", "0091_pyramid_step_records"),
    ]

    operations = [
        migrations.AddField(
            model_name="topography",
            name="derived_current",
            field=models.BooleanField(default=False, editable=False),
        ),
        migrations.RunPython(mark_current, migrations.RunPython.noop),
    ]
