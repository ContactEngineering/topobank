"""
Record the height pyramids that exist as written by the processing step
`pyramid`.

Version 2 of the step `deepzoom` wrote the JPEG deep zoom images and the height
pyramid (`pyramid.ozx`). The pyramid is now written by a step of its own,
`pyramid`, whose version 1 writes the same file; the JPEG images are a step of
the deployment that shows them. Without this, every map would count as lacking
the step `pyramid` and be processed again by `reprocess_outdated`.

The records of `deepzoom` are kept: a deployment that lists a step of that name
finds them, and a processing replaces them otherwise.
"""

from django.db import migrations, models

_BATCH_SIZE = 2000


def record_pyramids(apps, schema_editor):
    Record = apps.get_model("manager", "ProcessingStepRecord")
    # With step options, the version was recorded as "2+<digest of the options>"
    with_pyramid = (
        Record.objects.filter(name="deepzoom", succeeded=True)
        .filter(models.Q(version="2") | models.Q(version__startswith="2+"))
        .order_by("pk")
        .values_list("topography_id", flat=True)
    )
    batch = []
    for topography_id in with_pyramid.iterator(chunk_size=_BATCH_SIZE):
        batch.append(
            Record(
                topography_id=topography_id,
                name="pyramid",
                version="1",
                succeeded=True,
            )
        )
        if len(batch) >= _BATCH_SIZE:
            Record.objects.bulk_create(batch, ignore_conflicts=True)
            batch = []
    if batch:
        Record.objects.bulk_create(batch, ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ("manager", "0090_topography_data_changed"),
    ]

    operations = [
        migrations.RunPython(record_pyramids, migrations.RunPython.noop),
    ]
