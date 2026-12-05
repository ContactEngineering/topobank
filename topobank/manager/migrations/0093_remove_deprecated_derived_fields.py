"""
Remove `Topography.thumbnail`, `squeezed_datafile` and `deepzoom`.

These pointed into the measurement's `derived` folder since migration 0089, which
holds the files under names fixed by the processing steps (`squeezed.nc`,
`thumbnail.<format>`, `dzi.json`); readers look the files up there by name. Only
the columns are dropped: the files and their manifests stay in the folder.

Migrating backwards adds the columns again and points them into the folder, as
the model did before.
"""

from django.db import migrations
from django.db.models import Case, Exists, F, OuterRef, Subquery, When

SQUEEZED_FILENAME = "squeezed.nc"
THUMBNAIL_STEM = "thumbnail"
DEEPZOOM_FILENAME = "dzi.json"


def point_into_derived_folder(apps, schema_editor):
    Topography = apps.get_model("manager", "Topography")
    Manifest = apps.get_model("files", "Manifest")
    in_folder = Manifest.objects.filter(folder_id=OuterRef("derived_id"))
    Topography._base_manager.filter(derived__isnull=False).update(
        squeezed_datafile_id=Subquery(
            in_folder.filter(filename=SQUEEZED_FILENAME).values("pk")[:1]
        ),
        thumbnail_id=Subquery(
            in_folder.filter(filename__startswith=f"{THUMBNAIL_STEM}.")
            .order_by("filename")
            .values("pk")[:1]
        ),
        deepzoom_id=Case(
            When(
                Exists(in_folder.filter(filename=DEEPZOOM_FILENAME)),
                then=F("derived_id"),
            ),
            default=None,
        ),
    )


class Migration(migrations.Migration):

    dependencies = [
        ("files", "0012_manifest_manifest_unconfirmed_att_idx"),
        ("manager", "0092_processingsteprecord_parameters_digest"),
    ]

    operations = [
        # Backwards, this runs after the columns have been added again
        migrations.RunPython(migrations.RunPython.noop, point_into_derived_folder),
        migrations.RemoveField(model_name="topography", name="squeezed_datafile"),
        migrations.RemoveField(model_name="topography", name="thumbnail"),
        migrations.RemoveField(model_name="topography", name="deepzoom"),
    ]
