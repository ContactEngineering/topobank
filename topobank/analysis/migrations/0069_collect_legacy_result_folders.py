"""Give every workflow result a folder.

Results of old analyses were written straight to storage, under
`analyses/<id>/`, and have no folder. Until now `WorkflowResult.fix_folder`
collected such files into a folder the first time a result was read, which
checked every result on every read. This does it once, for all of them.

Nothing is copied in storage: the manifests point at the files where they are.

Finding the files takes one storage listing per result, and an object store
needs 0.1 to 0.2 seconds for each. A deployment can have hundreds of thousands
of such results, so the listings run in parallel. (One listing of everything
under `analyses/` is no alternative: results can hold deep zoom images, whose
millions of tiles it would page through.) Each batch commits on its own, and a
migration that is interrupted continues where it stopped when it is run again.
"""

import logging
from concurrent.futures import ThreadPoolExecutor

from django.db import migrations, transaction
from django.utils import timezone

_log = logging.getLogger(__name__)

#: Results handled per transaction, so that the migration does not hold them all
BATCH_SIZE = 1000

#: Storage listings in flight at the same time
NB_THREADS = 32


def _list_files(pk):
    """The names of the files directly under `analyses/<pk>/`. Runs in a thread
    and must not use the database."""
    from django.core.files.storage import default_storage

    try:
        _, filenames = default_storage.listdir(f"analyses/{pk}")
    except FileNotFoundError:
        # S3 lists a missing prefix as empty, the file system raises
        return []
    return filenames


def collect_legacy_folders(apps, schema_editor):
    WorkflowResult = apps.get_model("analysis", "WorkflowResult")
    ManifestSet = apps.get_model("files", "ManifestSet")
    Manifest = apps.get_model("files", "Manifest")

    now = timezone.now()
    legacy = WorkflowResult.objects.filter(folder__isnull=True).order_by("pk")
    total = legacy.count()
    done = 0
    last_pk = 0
    with ThreadPoolExecutor(max_workers=NB_THREADS) as executor:
        while True:
            pks = list(
                legacy.filter(pk__gt=last_pk).values_list("pk", flat=True)[:BATCH_SIZE]
            )
            if not pks:
                break
            # Listed before the transaction starts, which then is a short one. A
            # listing that fails raises here, before anything of the batch is
            # written.
            filenames = dict(zip(pks, executor.map(_list_files, pks)))
            with transaction.atomic():
                # Without the results that were deleted or given a folder since
                results = list(
                    legacy.filter(pk__in=pks)
                    .select_for_update()
                    .only("pk", "permissions_id")
                )
                folders = ManifestSet.objects.bulk_create(
                    [
                        ManifestSet(permissions_id=result.permissions_id, read_only=True)
                        for result in results
                    ]
                )
                for result, folder in zip(results, folders):
                    result.folder = folder
                Manifest.objects.bulk_create(
                    [
                        Manifest(
                            permissions_id=result.permissions_id,
                            folder=result.folder,
                            filename=filename,
                            kind="der",
                            file=f"analyses/{result.pk}/{filename}",
                            confirmed_at=now,
                        )
                        for result in results
                        for filename in filenames[result.pk]
                    ]
                )
                WorkflowResult.objects.bulk_update(results, ["folder"])
            last_pk = pks[-1]
            done += len(pks)
            _log.info("Collected the files of %d of %d legacy results", done, total)


class Migration(migrations.Migration):
    # Each batch commits on its own
    atomic = False

    dependencies = [
        ("analysis", "0068_task_default_manager"),
        ("files", "0012_manifest_manifest_unconfirmed_att_idx"),
    ]

    operations = [
        # Not reversible in a meaningful way, and nothing needs undoing: the
        # folders only point at files that were there before.
        migrations.RunPython(collect_legacy_folders, migrations.RunPython.noop),
    ]
