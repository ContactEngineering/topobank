"""
Repair attachment folders whose permissions do not match their dataset.

Attachments are visible to exactly the users who may see the surface or
topography they belong to, because folder and files share its permission set.
Copies made before the fixes in 0fbd9a21 (2024-12-11) and 9b7acdd9 (2025-01-23)
broke that (topobank#1414), and copies are how datasets are published:

- Surface.deepcopy copied the attachment folder but kept the permission set of
  the original, private surface;
- Topography.deepcopy did not copy the attachment folder at all, so the copy
  and the original refer to the same folder.

Listing the attachments of such a published dataset is a 404 for everyone who
could not see the original.

Every object whose permissions differ from its folder's gets a copy of the
folder with its own permission set, and the old folder keeps its permissions.
A folder shared between objects with different permission sets cannot simply
be switched: whatever it is switched to, one of them loses access or the other
one's attachments become visible to too many users. A folder used by a single
object is copied too, rather than switched in place, because switching would
make public whatever its files hold at that moment and whatever is written to
them afterwards (e.g. through an upload URL handed out before), while a copy
makes public only bytes that were checked, at storage paths nobody can write
to. The old folder is then no longer used; it stays private and is reported,
like folders of deleted datasets, which are kept too.

Only files that existed when the dataset was published are made visible. The
private original stays editable, so its owner may have added or replaced
attachments in a shared folder after publication; those were never part of the
publication and must not become public. A file created, changed or confirmed
after publication, whose bytes were written after publication, or which is
not confirmed at all, is therefore left out of a copy,
and a folder of a single object that contains such a file is not copied at all
(its other files would be published without it). Both are reported, for an
admin to review.

Uploads do not take any lock this command could wait for, so each file is
checked against the state its age check approved, both before and after it is
copied: if it was replaced at any point after that check, nothing of the folder
is copied and it is reported, for another run.
"""

import logging
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction

from topobank.files.models import Manifest, ManifestSet
from topobank.manager.models import Surface, Topography

_log = logging.getLogger(__name__)

MODELS = (Surface, Topography)

#: Without a publication, a copy counts as made this long after its row was
#: created: copying the files of a dataset happens after the row is saved.
COPY_TOLERANCE = timedelta(hours=1)


def _referrers(folder_id):
    """All surfaces and topographies (including deleted ones) using a folder."""
    return [
        obj
        for model in MODELS
        for obj in model.all_objects.filter(attachments_id=folder_id)
    ]


def _mismatched(model):
    """Objects whose attachment folder or files lack the object's permissions."""
    for obj in model.all_objects.filter(attachments__isnull=False).select_related(
        "attachments"
    ):
        folder = obj.attachments
        if (
            folder.permissions_id != obj.permissions_id
            or folder.files.exclude(permissions_id=obj.permissions_id).exists()
        ):
            yield obj


def _published_at(obj):
    """
    When the dataset of `obj` was published, i.e. when its copy was complete;
    `None` if unknown.

    The publication is created only after the copy has finished, so it is later
    than every file the copy made. Without a publication (e.g. the publication
    plugin is not installed), fall back to the copied surface's creation time,
    also for a topography: a topography's `created_at` was added by migration
    0072 and holds the migration's time for every older topography, while the
    surface's was only renamed and is the copy's.
    """
    surface = obj if isinstance(obj, Surface) else obj.surface
    try:
        published_at = surface.publication.datetime
    except Exception:  # no publication, or no publication plugin
        published_at = None
    if published_at is not None:
        return published_at
    if surface.created_at is not None:
        return surface.created_at + COPY_TOLERANCE
    return None


def _last_change(manifest):
    times = [manifest.created_at, manifest.updated_at, manifest.confirmed_at]
    return max(t for t in times if t is not None)


#: Stands in for the write time of bytes that are missing from storage.
MISSING = "missing from storage"


def _is_missing(exc):
    """Whether `exc` is storage reporting that a file does not exist.

    The file system storage raises `FileNotFoundError`. S3 does so when opening
    a file, but `get_modified_time` passes on botocore's `ClientError` with
    status 404. Any other storage error is not a missing file and propagates.
    """
    if isinstance(exc, FileNotFoundError):
        return True
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    code = response.get("Error", {}).get("Code")
    return status == 404 or code in ("404", "NoSuchKey", "NotFound")


def _written_at(manifest):
    """When the bytes of `manifest` were written to storage; `None` if it has
    none, `MISSING` if its row names bytes that storage does not have (e.g.
    while `ManifestSet.save_file` replaces them: it deletes the old bytes before
    it saves the row)."""
    if not manifest.file.name:
        return None
    try:
        return manifest.file.storage.get_modified_time(manifest.file.name)
    except Exception as exc:
        if _is_missing(exc):
            return MISSING
        raise


def _state(manifest):
    """What identifies a file's content: its stored bytes (their name and when
    they were written) and its row's last change. A replacement changes one of
    them, also one that writes storage but not the row (an upload URL that was
    handed out before and is used again)."""
    return (manifest.file.name, _written_at(manifest)), _last_change(manifest)


def _split_by_publication(folder, published_at):
    """The files of `folder` from before publication, each with the `_state()`
    that was approved, and those from after publication or of unknown age.

    Both the row and the bytes must predate publication: a row is read before
    its bytes, so bytes written in between are caught by their own age. An
    unfinished upload is of unknown age, as its bytes may arrive at any time,
    and so is a file whose bytes are missing from storage.
    """
    approved, after = {}, []
    for manifest in folder.files.all():
        if (
            published_at is None
            or manifest.confirmed_at is None
            or _last_change(manifest) > published_at
        ):
            after.append(manifest)
            continue
        state = _state(manifest)
        (_, written_at), _ = state
        if written_at is MISSING:
            manifest.missing_from_storage = True  # for the report
            after.append(manifest)
        elif written_at is None or written_at > published_at:
            after.append(manifest)
        else:
            approved[manifest] = state
    return approved, after


class ChangedDuringCopy(Exception):
    """A source file was replaced after its age was checked."""

    def __init__(self, manifest):
        super().__init__(manifest)
        self.manifest = manifest


def _copy_folder(folder, approved, permissions):
    """A copy of `folder` with only the approved files and `permissions`.

    `approved` maps each file whose age was checked to its `_state()` at that
    check. Its owner may replace it at any time after, and storage is outside
    any transaction. So each file is compared with its approved state before
    and after it is copied; if it changed (or is gone, its row or its bytes),
    the copied files are deleted and `ChangedDuringCopy` is raised, for the
    caller's transaction to roll back. The manifest rows are locked meanwhile, so a replacement cannot
    record itself before the comparison has seen its bytes.
    """
    copy = ManifestSet.objects.get(pk=folder.pk)
    copy.pk = None
    copy.permissions = permissions
    copy.save()
    copies = []
    try:
        locked = Manifest.objects.select_for_update().in_bulk(
            [m.pk for m in approved]
        )
        for approved_manifest, approved_state in approved.items():
            manifest = locked.get(approved_manifest.pk)
            if manifest is None or _state(manifest) != approved_state:
                raise ChangedDuringCopy(approved_manifest)
            try:
                manifest_copy = manifest.deepcopy(permissions=permissions)
            except Exception as exc:
                # Its bytes vanished after the comparison above, e.g. in the
                # middle of a replacement
                if _is_missing(exc):
                    raise ChangedDuringCopy(approved_manifest) from exc
                raise
            copies.append(manifest_copy)
            manifest_copy.folder = copy
            manifest_copy.save()
            manifest.refresh_from_db()
            if _state(manifest) != approved_state:
                raise ChangedDuringCopy(manifest)
    except Exception:
        for manifest_copy in copies:
            manifest_copy.file.delete(save=False)
        raise
    return copy


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            dest="dry_run",
            help="Only report what would be changed.",
        )

    def _review(
        self,
        label,
        manifests,
        reason="added or changed after publication or of unknown age",
    ):
        names = ", ".join(
            f"'{m.filename}' (manifest {m.pk}"
            + (f", {MISSING}" if getattr(m, "missing_from_storage", False) else "")
            + ")"
            for m in manifests
        )
        self.stdout.write(
            self.style.WARNING(
                f"{label}: NEEDS REVIEW, {len(manifests)} file(s) {reason} "
                f"were not made visible: {names}"
            )
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        nb_copied = 0
        nb_review = 0

        for model in MODELS:
            for obj in list(_mismatched(model)):
                folder = obj.attachments
                referrers = _referrers(folder.id)
                label = f"{model.__name__} {obj.id} (attachments folder {folder.id})"
                approved, after = _split_by_publication(folder, _published_at(obj))

                shared = len(referrers) > 1
                if not shared and after:
                    # Copying only the older files would publish the dataset
                    # without the newer ones, without anybody deciding that
                    self._review(f"{label}: not copied", after)
                    nb_review += 1
                    continue
                if shared:
                    self.stdout.write(
                        f"{label}: folder is shared with "
                        f"{len(referrers) - 1} other object(s), copying the "
                        f"{len(approved)} file(s) from before publication"
                    )
                    if after:
                        self._review(f"{label}: left out of the copy", after)
                        nb_review += 1
                else:
                    self.stdout.write(
                        f"{label}: copying the folder with its object's "
                        f"permissions; folder {folder.id} stays private and is "
                        "no longer used"
                    )
                nb_copied += 1
                if not dry_run:
                    try:
                        with transaction.atomic():
                            copy = _copy_folder(folder, approved, obj.permissions)
                            # Bypass save() and its signals, only the folder
                            # changes
                            model.all_objects.filter(pk=obj.pk).update(
                                attachments=copy
                            )
                    except ChangedDuringCopy as exc:
                        nb_copied -= 1
                        nb_review += 1
                        self._review(
                            f"{label}: not copied, run the command again",
                            [exc.manifest],
                            reason="changed since their age was checked",
                        )

        self.stdout.write(
            self.style.SUCCESS(f"Folders copied for an object: {nb_copied}")
        )
        self.stdout.write(
            self.style.SUCCESS(f"Folders with files that need review: {nb_review}")
        )
        if dry_run:
            self.stdout.write(
                self.style.WARNING("This was a dry run, nothing has been changed.")
            )
        else:
            self.stdout.write(self.style.SUCCESS("Done."))
