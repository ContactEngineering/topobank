from django.core.exceptions import FieldError
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Exists, OuterRef
from topobank_file_processing.files import PYRAMID_FILENAME
from topobank_file_processing.kinds import get_adapters

from topobank.files.models import Manifest
from topobank.manager.models import ProcessingStepRecord, Topography
from topobank.manager.reprocessing import configured_steps

STEP = "pyramid"


def _maps(published=False, surfaces=None):
    """The measurements the pyramid step applies to, and the step's version.

    Only measurements with complete metadata count, as for
    `reprocessing.outdated_topographies`. With `published`, only those of
    published datasets; with `surfaces`, only those of the datasets with these
    ids.
    """
    step, version = next(
        ((step, version) for step, version in configured_steps() if step.name == STEP),
        (None, None),
    )
    if step is None:
        raise CommandError(
            "This deployment does not run the processing step 'pyramid': add it "
            "to TOPOBANK_PROCESSING_STEPS."
        )
    kinds = [kind for kind, adapter in get_adapters().items() if step.applies_to(adapter)]
    queryset = Topography.objects.filter(
        kind__in=kinds,
        resolution_x__isnull=False,
        size_x__isnull=False,
        unit__isnull=False,
    )
    if surfaces:
        queryset = queryset.filter(surface_id__in=surfaces)
    if published:
        try:
            queryset = queryset.filter(surface__publication__isnull=False)
        except FieldError as exc:
            raise CommandError(
                "--published needs the publication plugin, which is not installed."
            ) from exc
    return queryset, version


def measurements_without_pyramid(published=False, surfaces=None, force=False):
    """The measurements the pyramid step applies to that have no height pyramid
    of its current version, or all it applies to with `force`.

    A measurement has one if the step is recorded as having written it and its
    derived folder lists the file: a file that is no longer listed counts as
    missing, whatever the record says. Whether a listed file is still in
    storage is for `measurements_with_lost_pyramid` to tell.
    """
    queryset, version = _maps(published=published, surfaces=surfaces)
    if not force:
        written = ProcessingStepRecord.objects.filter(
            topography=OuterRef("pk"), name=STEP, version=version, succeeded=True
        )
        stored = Manifest.objects.filter(
            folder_id=OuterRef("derived_id"), filename=PYRAMID_FILENAME
        )
        queryset = queryset.exclude(Exists(written) & Exists(stored))
    return queryset


def measurements_with_lost_pyramid(published=False, surfaces=None):
    """The ids of the measurements whose derived folder lists a pyramid that
    is not in storage. Asks storage about each file, which takes a request per
    measurement on an object store."""
    queryset, _ = _maps(published=published, surfaces=surfaces)
    # The folders first, and the files of exactly those: a folder that is
    # replaced meanwhile is not looked up under an id that was not read
    topographies = dict(
        queryset.filter(derived_id__isnull=False).values_list("derived_id", "pk")
    )
    manifests = Manifest.objects.filter(
        folder_id__in=list(topographies), filename=PYRAMID_FILENAME
    )
    lost = []
    for manifest in manifests.iterator():
        name = manifest.file.name if manifest.file else None
        if not name or not manifest.file.storage.exists(name):
            lost.append(topographies[manifest.folder_id])
    return sorted(lost)


class Command(BaseCommand):
    help = """Write the height pyramid (the zoomable map) of measurements that have none.

    Unlike reprocess_outdated, this runs the pyramid step alone and keeps all
    other derived files, and it reads the heights the way analyses do: from the
    squeezed datafile where that is current. So a measurement whose original
    data file is gone gets its pyramid as well, and no analysis is invalidated.
    It runs in this process, one measurement after the other; a measurement
    that fails is reported and the others go on.
    """

    def add_arguments(self, parser):
        parser.add_argument(
            "--published",
            action="store_true",
            help="Only measurements of published datasets.",
        )
        parser.add_argument(
            "--surface",
            type=int,
            action="append",
            dest="surfaces",
            metavar="ID",
            help="Only measurements of the dataset with this id; may be repeated.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Only report how many measurements have no pyramid.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Write at most this many pyramids.",
        )
        parser.add_argument(
            "--check-storage",
            action="store_true",
            help="Also write the pyramid where the file is recorded but no "
            "longer in storage. Asks storage about every pyramid.",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Also write the pyramid of measurements that have a current one.",
        )

    def handle(
        self,
        *args,
        published=False,
        surfaces=None,
        dry_run=False,
        limit=None,
        force=False,
        check_storage=False,
        **options,
    ):
        if limit is not None and limit < 0:
            raise CommandError("--limit must not be negative.")
        queryset = measurements_without_pyramid(
            published=published, surfaces=surfaces, force=force
        )
        # The ids first: writing a pyramid takes the measurement out of the query
        pks = set(queryset.values_list("pk", flat=True))
        total = len(pks)
        self.stdout.write(
            f"{total} measurement(s) "
            + ("to write the pyramid of." if force else "have no current pyramid.")
        )
        if check_storage and not force:
            lost = set(
                measurements_with_lost_pyramid(published=published, surfaces=surfaces)
            )
            self.stdout.write(
                f"{len(lost - pks)} more have a pyramid that is not in storage."
            )
            pks |= lost
        if dry_run:
            return
        pks = sorted(pks)
        if limit is not None:
            pks = pks[:limit]
        written = skipped = 0
        failed = []
        for pk in pks:
            topography = Topography.objects.filter(pk=pk).first()
            if topography is None:
                # Deleted meanwhile
                continue
            try:
                if topography.make_pyramid():
                    written += 1
                else:
                    skipped += 1
            except Exception as exc:
                failed.append(pk)
                self.stderr.write(
                    f"Measurement {pk} ({topography.name}) of dataset "
                    f"{topography.surface_id}: {exc}"
                )
        # Skipped: being processed, or deleted or dispatched meanwhile
        summary = f"Wrote {written} pyramid(s); {skipped} skipped; {len(failed)} failed."
        if failed:
            self.stdout.write(self.style.WARNING(summary))
            self.stdout.write("Failed: " + ", ".join(str(pk) for pk in failed))
        else:
            self.stdout.write(self.style.SUCCESS(summary))
