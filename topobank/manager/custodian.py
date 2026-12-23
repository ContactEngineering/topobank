import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from topobank.files.models import Manifest, lock_manifests

from ..taskapp.celeryapp import app
from ..taskapp.utils import custodian_deadline, delete_tolerating_restrict
from .models import Surface, Topography
from .uploads import sweep_unconfirmed_uploads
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
        with transaction.atomic():
            # The archives of all of them first, in one order (see
            # `lock_manifests`)
            lock_manifests(q.values("manifest_id"))
            q.delete()

    # An upload that arrived but whose notification was lost is confirmed and
    # processed rather than deleted with the uploads that never arrived
    cutoff = timezone.now() - temporary_delay
    swept = sweep_unconfirmed_uploads(cutoff)
    if swept.confirmed:
        _log.info(
            f"Custodian: Confirmed {len(swept.confirmed)} uploads that arrived "
            "unnoticed."
        )

    # Delete the Manifests of the uploads the sweep found missing from storage:
    # not confirmed, no file, and too old. One the sweep could not check (the
    # storage unreachable, say) is left for the next pass; so is one that was
    # confirmed since
    q = Manifest.objects.filter(
        Q(file__isnull=True) | Q(file=""),
        pk__in=[manifest.pk for manifest in swept.missing],
        confirmed_at__isnull=True,
    )
    with transaction.atomic():
        # Locked, and only those that are still without a file then: an upload
        # confirmed since the sweep looked keeps its manifest, and its file,
        # which deleting the manifest removes
        pks = list(
            q.select_for_update().order_by("pk").values_list("pk", flat=True)
        )
        if pks:
            _log.info(f"Custodian: Deleting {len(pks)} unlinked Manifests.")
            Manifest.objects.filter(pk__in=pks).delete()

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
