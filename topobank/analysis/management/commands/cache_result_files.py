"""
Keep a copy of files of existing workflow results in the database.

A workflow asks for a copy of the files it writes (`save_file(...,
cache_in_db=True)`), so results computed before it did have none, and every
read of them goes to storage. This copies the files of existing results that
match `--filename-regex` (by default the data series, `series-<n>.json`) into
`Manifest.cached_content`, reading each from storage once. Files that are not
text or larger than `TOPOBANK_MANIFEST_CACHED_CONTENT_MAX_BYTES` are skipped,
as when they are written.

The command can be stopped and run again: it only looks at files without a
copy. A file that is replaced while it is read keeps the new file's state.
"""

import logging
from concurrent.futures import ThreadPoolExecutor

from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand

from topobank.analysis.models import WorkflowResult
from topobank.files.missing import missing_file_guard
from topobank.files.models import Manifest, cached_content_max_bytes, content_for_db

_log = logging.getLogger(__name__)

DEFAULT_FILENAME_REGEX = r"^series-[0-9]+\.json$"


#: Returned by `_read` for a file too large to be copied, which is not read
TOO_LARGE = object()


def _read(manifest):
    """The content of `manifest`'s file in storage, `TOO_LARGE` for a file
    larger than a copy may be, or the exception reading it raised.

    The size is checked before the file is read: storage backends like S3
    download the whole object when it is opened. It is asked from storage, as
    `size_bytes` may still be that of a file since replaced."""
    try:
        with missing_file_guard(manifest):
            size = default_storage.size(manifest.file.name)
            if size > cached_content_max_bytes():
                return TOO_LARGE
            with manifest.file.open(mode="rb") as f:
                return f.read(cached_content_max_bytes() + 1)
    except Exception as exc:  # noqa: BLE001 - reported per file, the rest goes on
        return exc


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument(
            "--workflow",
            action="append",
            dest="workflows",
            default=[],
            help="Only results of this workflow (can be given several times). "
            "Default: results of all workflows.",
        )
        parser.add_argument(
            "--filename-regex",
            default=DEFAULT_FILENAME_REGEX,
            help="Only files whose name matches this (PostgreSQL) regular "
            f"expression. Default: '{DEFAULT_FILENAME_REGEX}'.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Copy at most this many files. Files that are skipped or cannot "
            "be read do not count.",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=200,
            help="Number of files read from storage per batch. Default: 200.",
        )
        parser.add_argument(
            "--threads",
            type=int,
            default=16,
            help="Number of files read from storage at the same time. Default: 16.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Only count the files that would be copied.",
        )

    def handle(self, *args, **options):
        results = WorkflowResult.objects.filter(task_state=WorkflowResult.SUCCESS)
        if options["workflows"]:
            results = results.filter(workflow_name__in=options["workflows"])
        manifests = (
            Manifest.objects.filter(
                folder__in=results.values("folder"),
                kind="der",
                confirmed_at__isnull=False,
                cached_content__isnull=True,
                filename__regex=options["filename_regex"],
            )
            .exclude(file="")
            .exclude(file__isnull=True)
            .order_by("pk")
        )

        if options["dry_run"]:
            self.stdout.write(f"{manifests.count()} files would be copied.")
            return

        limit = options["limit"]
        batch_size = options["batch_size"]
        nb_copied = nb_skipped = nb_failed = 0
        last_pk = 0
        with ThreadPoolExecutor(max_workers=options["threads"]) as executor:
            while limit is None or nb_copied < limit:
                size = batch_size
                if limit is not None:
                    size = min(size, limit - nb_copied)
                batch = list(manifests.filter(pk__gt=last_pk)[:size])
                if not batch:
                    break
                last_pk = batch[-1].pk
                for manifest, content in zip(batch, executor.map(_read, batch)):
                    if content is TOO_LARGE:
                        nb_skipped += 1
                        continue
                    if isinstance(content, Exception):
                        _log.warning(
                            "Could not read manifest %s: %s", manifest.pk, content
                        )
                        nb_failed += 1
                        continue
                    text = content_for_db(content, filename=manifest.filename)
                    if text is None:
                        nb_skipped += 1
                        continue
                    # Only if the file is still the one that was read: a file
                    # stored meanwhile has a key of its own and is confirmed
                    # anew (see `Manifest.save_file`), and any other save of
                    # the manifest, such as a replacement in the admin that
                    # may reuse the key, changes `updated_at`
                    nb_copied += Manifest.objects.filter(
                        pk=manifest.pk,
                        file=manifest.file.name,
                        confirmed_at=manifest.confirmed_at,
                        updated_at=manifest.updated_at,
                        cached_content__isnull=True,
                    ).update(cached_content=text)
                self.stdout.write(
                    f"{nb_copied} copied, {nb_skipped} skipped (not text or too "
                    f"large), {nb_failed} failed so far..."
                )

        self.stdout.write(
            self.style.SUCCESS(
                f"Done: {nb_copied} files copied, {nb_skipped} skipped, "
                f"{nb_failed} could not be read."
            )
        )
