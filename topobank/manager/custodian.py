import logging

from django.conf import settings
from django.utils import timezone

from topobank.files.models import Manifest

from ..taskapp.celeryapp import app
from ..taskapp.utils import custodian_deadline, delete_tolerating_restrict
from .models import Surface, Topography
from .zip_model import ZipContainer

_log = logging.getLogger(__name__)

#: Rows per delete batch for datasets and measurements (see below).
FILE_HEAVY_BATCH_SIZE = 10


@app.task
def periodic_cleanup():
    # Transient artifacts (download bundles, abandoned uploads) get a shorter
    # grace period than user-recoverable soft-deleted datasets.
    temporary_delay = getattr(
        settings, "TOPOBANK_TEMPORARY_DELAY", settings.TOPOBANK_DELETE_DELAY
    )

    # Cheap bulk steps first, so a slow purge below cannot starve them.

    # Delete all ZIP containers (that are just temporary anyway)
    q = ZipContainer.objects.filter(updated_at__lt=timezone.now() - temporary_delay)
    if q.count() > 0:
        _log.info(
            f"Custodian: Deleting {q.count()} temporary ZIP containers."
        )
        q.delete()

    # Delete all Manifests that are not confirmed, have no file, and too old
    q = Manifest.objects.filter(
        created_at__lt=timezone.now() - temporary_delay,
        confirmed_at__isnull=True,
        file__isnull=True,
    )
    if q.count() > 0:
        _log.info(
            f"Custodian: Deleting {q.count()} unlinked Manifests."
        )
        q.delete()

    # The purges share one time budget; whatever they do not reach is picked
    # up by the next run. A downstream RESTRICT or PROTECT (e.g. sds-api's
    # PredictionResult on a measurement's workflow result, or
    # topobank-publication's Publication on a published dataset) must not
    # abort the whole purge and the steps after it. Small batches: a dataset or
    # measurement delete removes every file it owns from storage (deepzoom
    # tiles: dozens to thousands each), so one batch can take minutes, and the
    # budget is only checked between batches.
    deadline = custodian_deadline()

    # Delete all topographies that were marked for deletion
    q = Topography.all_objects.filter(
        deleted_at__lt=timezone.now() - settings.TOPOBANK_DELETE_DELAY
    )
    if q.exists():
        _log.info(
            f"Custodian: Deleting {q.count()} measurements because they were marked for deletion."
        )
        delete_tolerating_restrict(
            q, "soft-deleted measurements", deadline=deadline, batch_size=FILE_HEAVY_BATCH_SIZE
        )

    # Delete all surfaces that were marked for deletion
    q = Surface.all_objects.filter(
        deleted_at__lt=timezone.now() - settings.TOPOBANK_DELETE_DELAY
    )
    if q.exists():
        _log.info(
            f"Custodian: Deleting {q.count()} datasets because they were marked for deletion."
        )
        delete_tolerating_restrict(
            q, "soft-deleted datasets", deadline=deadline, batch_size=FILE_HEAVY_BATCH_SIZE
        )

    # Delete all surfaces without created_by and owned_by
    q = Surface.all_objects.filter(created_by__isnull=True, owned_by__isnull=True)
    if q.exists():
        _log.info(
            f"Custodian: Deleting {q.count()} datasets because they have neither a created_by nor an owned_by."
        )
        delete_tolerating_restrict(
            q, "orphaned datasets", deadline=deadline, batch_size=FILE_HEAVY_BATCH_SIZE
        )
