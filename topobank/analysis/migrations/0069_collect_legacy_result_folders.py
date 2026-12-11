"""Give every workflow result a folder.

Results of old analyses were written straight to storage, under
`analyses/<id>/`, and have no folder. Until now `WorkflowResult.fix_folder`
collected such files into a folder the first time a result was read, which
checked every result on every read. This does it once, for all of them.

Nothing is copied in storage: the manifests point at the files where they are.
"""

from django.db import migrations
from django.utils import timezone

#: Results handled per query, so that the migration does not hold them all
BATCH_SIZE = 500


def collect_legacy_folders(apps, schema_editor):
    from django.core.files.storage import default_storage

    WorkflowResult = apps.get_model("analysis", "WorkflowResult")
    ManifestSet = apps.get_model("files", "ManifestSet")
    Manifest = apps.get_model("files", "Manifest")

    now = timezone.now()
    legacy = WorkflowResult.objects.filter(folder__isnull=True).order_by("pk")
    last_pk = 0
    while True:
        batch = list(
            legacy.filter(pk__gt=last_pk).only("pk", "permissions_id")[:BATCH_SIZE]
        )
        if not batch:
            break
        for result in batch:
            folder = ManifestSet.objects.create(
                permissions_id=result.permissions_id, read_only=True
            )
            prefix = f"analyses/{result.pk}"
            try:
                _, filenames = default_storage.listdir(prefix)
            except FileNotFoundError:
                # S3 lists a missing prefix as empty, the file system raises
                filenames = []
            Manifest.objects.bulk_create(
                [
                    Manifest(
                        permissions_id=result.permissions_id,
                        folder=folder,
                        filename=filename,
                        kind="der",
                        file=f"{prefix}/{filename}",
                        confirmed_at=now,
                    )
                    for filename in filenames
                ]
            )
            WorkflowResult.objects.filter(pk=result.pk).update(folder=folder)
        last_pk = batch[-1].pk


class Migration(migrations.Migration):
    dependencies = [
        ("analysis", "0068_task_default_manager"),
        ("files", "0012_manifest_manifest_unconfirmed_att_idx"),
    ]

    operations = [
        # Not reversible in a meaningful way, and nothing needs undoing: the
        # folders only point at files that were there before.
        migrations.RunPython(collect_legacy_folders, migrations.RunPython.noop),
    ]
