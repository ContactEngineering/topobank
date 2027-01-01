"""
Basic models for handling files and folders, including upload/download logic.
"""

import io
import json
import logging
import os
import secrets
from tempfile import NamedTemporaryFile

import xarray
from django.conf import settings
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.base import ContentFile, File
from django.core.files.storage import default_storage
from django.db import DatabaseError, models, router, transaction
from django.db.models import Q, Value
from django.db.models.functions import Coalesce
from django.dispatch import Signal
from django.utils import timezone
from storages.utils import clean_name
from topobank_file_processing.json_values import ExtendedJSONEncoder

from ..authorization.mixins import PermissionMixin
from ..authorization.models import AuthorizedManager
from .missing import missing_file_guard
from .utils import (
    USER_UPLOAD_KINDS,
    confined_key,
    file_storage_path,
    is_folder_filename,
    is_storage_key,
)

_log = logging.getLogger(__name__)


def _as_bytes(fobj):
    """`fobj`, with text encoded as UTF-8: storage stores bytes, and S3 storage
    would send the characters of a text stream with the checksum of its bytes,
    which the object store rejects as soon as one is not ASCII."""
    stream = getattr(fobj, "file", fobj)
    if not isinstance(stream, io.TextIOBase):
        return fobj
    try:
        stream.seek(0)
    except (AttributeError, OSError, ValueError):
        # A stream that cannot rewind (a pipe) is read from where it is
        pass
    return ContentFile(stream.read().encode("utf-8"))


def _size_in_bytes(fobj):
    """The size of `fobj` in bytes, if it can tell without being read, else
    None (and storage is asked once the file is stored). A text stream
    counts characters, not bytes; a stream that cannot seek may not know."""
    stream = getattr(fobj, "file", fobj)
    if isinstance(stream, io.TextIOBase):
        return None
    try:
        size = getattr(fobj, "size", None)
    except (AttributeError, OSError, ValueError, TypeError):
        return None
    return size if isinstance(size, int) else None


def _delete_from_storage(names):
    """Delete the replaced files `names` from storage; one that cannot be
    deleted is left behind, unreferenced."""
    for name in names:
        try:
            default_storage.delete(name)
        except Exception as exc:
            _log.warning("Could not delete replaced file %s: %s", name, exc)


def lock_archives(containers, using=None):
    """Lock every manifest that deleting `containers` (a query of ZIP
    containers) deletes: the archives they reference, and whatever else belongs
    to their permission sets, such as the archive of an earlier export.

    A container's permission set, and the manifests with it, are deleted once
    its own row is (in `post_delete`). Called before the first container is
    deleted, this takes the manifests before the containers, the order in which
    deleting a manifest takes them (`pre_delete_manifest`, then the update that
    clears the reference), and all of them in the order of their ids, in which
    Django deletes several manifests. So no two of these can deadlock.
    """
    # Ids rather than subqueries, two of which joined by OR would scan the table
    archives, permissions = set(), set()
    for manifest_id, permissions_id in containers.using(using).values_list(
        "manifest_id", "permissions_id"
    ):
        archives.add(manifest_id)
        permissions.add(permissions_id)
    list(
        Manifest.objects.using(using)
        .select_for_update()
        .filter(
            Q(pk__in=archives - {None}) | Q(permissions_id__in=permissions - {None})
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )


#: Sent by `Manifest.confirm_upload` when it confirms an upload that had not
#: been confirmed (``sender=Manifest, manifest=...``), inside the transaction
#: that records the confirmation: what a receiver writes commits with it, or
#: neither does. A file stored by the application (`save_file`) is not an
#: upload and sends nothing.
upload_confirmed = Signal()

#: Sent by `ManifestSet.delete` (``sender=ManifestSet, instance=..., using=...``)
#: before it looks up what to delete with the folder, in the transaction of
#: the deletion: a receiver can lock what moves files out of the folder (a
#: measurement, of its derived folder), so that the deletion waits for it and
#: then deletes what is in the folder by then. `pre_delete` is too late for
#: that: Django sends it once the files to delete are looked up.
folder_deletion = Signal()


class ManifestSet(PermissionMixin, models.Model):
    #
    # Manager
    #
    objects = AuthorizedManager()

    #
    # Permissions
    #
    permissions = models.ForeignKey(
        getattr(settings, 'TOPOBANK_PERMISSION_MODEL', 'authorization.PermissionSet'),
        on_delete=models.CASCADE, null=True
    )

    #
    # ManifestSet parameters
    #
    read_only = models.BooleanField("read_only", default=True)

    def __str__(self) -> str:
        return "ManifestSet"

    def __len__(self) -> int:
        return self.files.count()

    def __getitem__(self, item):
        return self.files.all()[item]

    def delete(self, using=None, keep_parents=False):
        using = using or router.db_for_write(ManifestSet, instance=self)
        with transaction.atomic(using=using):
            folder_deletion.send(sender=ManifestSet, instance=self, using=using)
            return super().delete(using=using, keep_parents=keep_parents)

    def open_file(self, filename: str, mode: str = "r"):
        try:
            manifest = self.files.get(filename=filename)
        except Manifest.DoesNotExist:
            raise FileNotFoundError(
                f"Manifest for file '{filename}' not found in folder"
            )
        return manifest.open(mode)

    def read_json(self, filename: str) -> dict:
        with self.open_file(filename) as f:
            return json.load(f)

    def read_xarray(self, filename: str) -> xarray.Dataset:
        with self.open_file(filename, mode="rb") as f:
            # We need to wrap this in a BytesIO object because xarray query the `path`
            # property of the stream, which is not supported by the S3 storage backend.
            return xarray.load_dataset(io.BytesIO(f.read()), engine="scipy")

    def save_file(self, filename: str, kind: str, fobj):
        """Store `fobj` as the file `filename` of this folder, replacing a file
        of that name (see `Manifest.save_file`)."""
        fobj.name = filename  # Make sure the filenames are the same
        # The entry is published with its file or not at all: a write that
        # fails leaves no manifest without a file in the folder (nor the
        # metadata of a write that did not happen on one that has a file)
        # The database of the folder, which need not be the default one
        using = router.db_for_write(Manifest, instance=self)
        with transaction.atomic(using=using):
            # Of two first writes of a file, the one whose insert loses waits
            # for the other and then replaces its file (`get_or_create` takes
            # the entry that exists by then)
            manifest, _ = Manifest.objects.using(using).get_or_create(
                folder=self,
                filename=filename,
                defaults={"permissions": self.permissions, "kind": kind},
            )
            # Written with the file, in the update of the locked row once the
            # file is stored, so that no lock is held during the upload
            manifest.permissions = self.permissions
            manifest.kind = kind
            manifest._store_replacing(
                fobj,
                _size_in_bytes(fobj),
                also={"permissions": self.permissions, "kind": kind},
                using=using,
            )

    def save_json(self, filename: str, data):
        """Store `data` as the JSON file `filename` (see `save_file`)."""
        self.save_file(
            filename,
            "der",
            # Bytes, whose size is known without asking storage
            ContentFile(json.dumps(data, cls=ExtendedJSONEncoder).encode("utf-8")),
        )

    def save_xarray(self, filename: str, data: xarray.Dataset):
        with NamedTemporaryFile(delete=False) as f:
            # NetCDF mess: NetCDF closes the file after write, so we need to make sure
            # we can reopen it to store it in the backend.
            # FIXME(pastewka): Think about monkey-patching xarray. Look at NC.py of
            # SurfaceTopography to see how to avoid closing of the stream with the
            # scipy reader.
            data.to_netcdf(f, format="NETCDF3_CLASSIC")
            with open(f.name, "rb") as f2:
                self.save_file(filename, "der", ContentFile(f2.read()))
            # FIXME(pastewka): Starting with Python 3.12, we can simply use
            # delete_on_close=False in NamedTemporaryFile and get rid of explicitly
            # deleting the file.
            os.remove(f.name)

    def register_stored_files(self, files, *, prefix=None):
        """Add derived (`kind="der"`) manifests for files that are already in
        storage, without copying them.

        For a process that writes straight into the storage (a processing
        backend, a workflow running elsewhere) and hands this folder the keys
        afterwards. `files` are dicts with the `filename` the file goes by in
        this folder, the storage `key` the object is at (as the default storage
        names it, so relative to its own location) and, if known, its `size`
        in bytes. The manifests are confirmed as created: the caller vouches
        that the objects are there, and nothing is read from storage here.

        A key is accepted only as the storage would use it (`is_storage_key`)
        and, given a folder `prefix`, only under that folder, so that a result
        from elsewhere cannot point a manifest at an arbitrary object; an
        empty `prefix` admits nothing. A filename must be a relative path of
        the same shape (`is_folder_filename`). A filename this folder already holds, or given
        twice, is refused before anything is written. Returns the manifests
        created.
        """
        files = list(files)
        filenames = [item["filename"] for item in files]
        for item in files:
            key = item["key"]
            if not (confined_key(key, prefix) if prefix is not None else is_storage_key(key)):
                raise ValueError(f"'{key}' is not a storage key under '{prefix}'.")
            if not is_folder_filename(item["filename"]):
                raise ValueError(f"'{item['filename']}' is not a valid file name.")
        duplicates = {name for name in filenames if filenames.count(name) > 1}
        existing = set(self.files.filter(filename__in=filenames).values_list("filename", flat=True))
        if duplicates or existing:
            raise FileExistsError(
                "Files already in this folder: "
                + ", ".join(sorted(duplicates | existing))
            )
        now = timezone.now()
        return Manifest.objects.bulk_create(
            [
                Manifest(
                    permissions=self.permissions,
                    folder=self,
                    filename=item["filename"],
                    kind="der",
                    file=item["key"],
                    confirmed_at=now,
                    size_bytes=item.get("size"),
                )
                for item in files
            ]
        )

    def exists(self, filename: str) -> bool:
        return self.files.filter(filename=filename).count() > 0

    def get_files(self) -> models.QuerySet["Manifest"]:
        return self.files.all()

    def get_valid_files(self) -> models.QuerySet["Manifest"]:
        # NOTE: "files" is the reverse `related_name` for the relation to `FileManifest`
        # Confirmed and with a file: a file that was cleared keeps the time it
        # was confirmed
        return (
            self.get_files()
            .filter(confirmed_at__isnull=False)
            .exclude(file__isnull=True)
            .exclude(file="")
        )

    def find_file(self, filename: str) -> "Manifest":
        return self.files.get(filename=filename)

    def remove_files(self):
        """Clear this folder by removing all files."""
        self.files.all().delete()

    def deepcopy(self, permissions=None):
        copy = ManifestSet.objects.get(pk=self.pk)
        copy.pk = None
        if permissions is not None:
            copy.permissions = permissions
        copy.save()

        for filemanifest in self.get_valid_files():
            filemanifest_copy = filemanifest.deepcopy(permissions=permissions)
            filemanifest_copy.folder = copy
            filemanifest_copy.save()

        return copy


# The Flow for "direct file upload" is heavily inspired from here:
# https://www.hacksoft.io/blog/direct-to-s3-file-upload-with-django
class Manifest(PermissionMixin, models.Model):
    class Meta:
        unique_together = (("folder", "filename"),)
        indexes = [
            # Partial index for the custodian sweep over unconfirmed attachments
            # (kind="att" AND confirmed_at IS NULL), ordered by age. Only reserved
            # uploads that never completed are indexed, so it stays small.
            models.Index(
                fields=["created_at"],
                name="manifest_unconfirmed_att_idx",
                condition=Q(kind="att", confirmed_at__isnull=True),
            ),
        ]

    #
    # Manager
    #
    objects = AuthorizedManager()

    #
    # Permissions
    #
    permissions = models.ForeignKey(
        getattr(settings, 'TOPOBANK_PERMISSION_MODEL', 'authorization.PermissionSet'),
        on_delete=models.CASCADE, null=True
    )

    #
    # Model data
    #

    # Where a file came from. The distinction that matters is *who* produced it:
    # "raw" and "att" are both uploaded by a person, "der" is produced by the
    # system. So "did a user put this here?" is answerable from `kind` alone, and
    # nothing else needs to carry that fact.
    #
    # Do not stamp "att" on generated output. An attachment is a file a user
    # attached to a dataset or measurement - a spec sheet, a photo of a defect, a
    # supplier certificate - and the system does not process it. Anything the
    # system writes is "der", including reports and rendered images, even when it
    # writes them into a `ManifestSet` that also holds user attachments.
    FILE_KIND_CHOICES = [
        ("N/A", "Kind is unknown"),
        ("att", "File attachment uploaded by a user"),
        ("der", "Data derived from a raw data file"),
        ("raw", "Raw data file as uploaded by a user"),
    ]

    # The actual file
    file = models.FileField(
        upload_to=file_storage_path, max_length=512, blank=True, null=True
    )
    # The name of the file without any storage location
    filename = models.CharField(max_length=255)  # The filename

    # User that uploaded this file (if the file is not automatically generated as
    # indicated by file kind "der")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )

    folder = models.ForeignKey(
        ManifestSet, on_delete=models.CASCADE, related_name="files", null=True
    )

    # File kind, indicating where the file came from
    kind = models.CharField(max_length=3, choices=FILE_KIND_CHOICES, default="N/A")

    #
    # Descriptive metadata
    #

    # Free-text annotation supplied by whoever uploaded the file: what it is, why
    # it is attached. Purely informational - nothing reads it to make a decision.
    note = models.TextField(blank=True, default="")

    # Size of the file in bytes, as reported by the client before the upload.
    #
    # Storage remains the source of truth: this is a convenience for listings that
    # would otherwise have to stat every object, and callers that presign an upload
    # can only know the size the client claimed. Overwrite it with `file.size` once
    # the upload is confirmed. None means "not reported" - typically an upload that
    # has been reserved but not yet confirmed.
    size_bytes = models.PositiveBigIntegerField(blank=True, null=True)

    # MIME type the object is stored with.
    #
    # Whoever creates the manifest decides this, and for a presigned upload it is
    # baked into the policy - so it governs what a bare presigned GET serves, and
    # therefore whether a browser will render the file inline. Derive it rather
    # than trusting a client-declared value.
    content_type = models.CharField(max_length=127, blank=True, default="")

    #
    # Dates - all three dates are typically similar
    #

    # The date the upload was confirmed (see `confirm_upload`). This is typically
    # the date the file was uploaded.
    confirmed_at = models.DateTimeField(blank=True, null=True)
    # The date the manifest was created
    created_at = models.DateTimeField(auto_now_add=True)
    # The date the manifest was last updated
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Manifest <{self.filename}>"

    @property
    def url(self):
        return self.file.url

    def confirm_upload(self, *, raise_storage_errors=False, processed_by=None) -> bool:
        """Record the uploaded file on this manifest, once it has arrived.

        A manifest created ahead of a direct-to-storage upload has no file until
        the object turns up at its storage path. This looks for it and, if it is
        there, sets `file`, `confirmed_at` and `size_bytes`. Confirming is done
        once: of concurrent callers one writes the confirmation and the others
        read it back, so `confirmed_at` is never overwritten. The caller that
        confirms sends `upload_confirmed` in the same transaction.

        A file a user uploaded that is larger than the ceiling for its kind
        (`upload.max_upload_bytes`) is not confirmed but deleted: an upload that
        storage itself could not hold to the ceiling, such as a presigned PUT,
        is held to it here.

        Returns whether the manifest has a file. Unlike `exists`, which only
        checks the manifest, this looks in storage. Storage that cannot be asked
        (unreachable, or refusing) leaves the upload unconfirmed, as a missing
        file does, unless `raise_storage_errors` is set: then the storage's
        error is raised, for a caller that must tell the two apart.

        `processed_by` is the id of a measurement that confirms its own data file
        while processing it; the confirmation does not start its processing a
        second time (it is handed to `upload_confirmed`).
        """
        if self.file:
            return True
        if self.pk is None:
            return False
        try:
            storage_path = self.generate_storage_path()
        except SuspiciousFileOperation:
            # Could not create a storage path! This is likely because the file
            # name is invalid
            _log.info(
                f"Manifest {self.id} has no file associated with it, and the "
                f"filename '{self.filename}' appears invalid. Cannot confirm the "
                "upload."
            )
            return False
        _log.debug(
            f"Manifest {self.id} has no file associated with it. Checking if one "
            f"exists at the likely storage location '{storage_path}'..."
        )
        now = timezone.now()
        previous = (self.file, self.size_bytes, self.confirmed_at)
        try:
            with transaction.atomic():
                # Storage is asked, and the upload confirmed or deleted, under
                # a lock on the row: of concurrent callers one decides, and the
                # others find what that one left, also where they would have
                # decided otherwise (a ceiling that is being changed). Not a
                # lock on the key, so that rows referring to the manifest can
                # still be written.
                row = (
                    Manifest.objects.select_for_update(no_key=True)
                    .filter(pk=self.pk)
                    .values_list("file", flat=True)
                )
                if not row:
                    # The manifest is gone
                    return False
                if row[0]:
                    confirmed = False
                else:
                    # One round trip to storage: the size tells whether the
                    # file is there
                    size_bytes = self._stored_size(storage_path, raise_storage_errors)
                    if size_bytes is None:
                        return False
                    if self._is_oversized(size_bytes):
                        self._delete_oversized_upload(
                            storage_path, size_bytes, raise_storage_errors
                        )
                        return False
                    _log.debug("...found file, updating manifest.")
                    # `confirmed_at` is kept where it was already set (a copy
                    # whose file never arrived, say)
                    confirmed = Manifest.objects.filter(pk=self.pk).update(
                        file=storage_path,
                        size_bytes=size_bytes,
                        confirmed_at=Coalesce("confirmed_at", Value(now)),
                    )
                if confirmed:
                    self.file = self.file.field.attr_class(
                        self, self.file.field, storage_path
                    )
                    self.size_bytes = size_bytes
                    if self.confirmed_at is None:
                        self.confirmed_at = now
                    # Whatever the upload starts (the processing of a data file)
                    # commits with its confirmation, so no reader that confirms
                    # it, nor a process that dies after confirming, can leave it
                    # confirmed but never started
                    upload_confirmed.send(
                        sender=Manifest, manifest=self, processed_by=processed_by
                    )
        except BaseException:
            self.file, self.size_bytes, self.confirmed_at = previous
            raise
        if not confirmed:
            # Someone else confirmed it first
            self.refresh_from_db(fields=["file", "confirmed_at", "size_bytes"])
        return bool(self.file)

    def _stored_size(self, storage_path, raise_storage_errors):
        """The size of the object at `storage_path`, or None if it is not there
        or storage cannot be asked (see `confirm_upload`)."""
        try:
            return default_storage.size(storage_path)
        except FileNotFoundError:
            _log.debug("...no file found. Cannot confirm the upload.")
            return None
        except Exception as exc:
            # Storage is unreachable or refuses: not confirmed for now, rather
            # than confirmed on a guess. The next read tries again.
            if raise_storage_errors:
                raise
            _log.warning(
                "Could not check for the file of manifest %s at '%s': %s",
                self.id,
                storage_path,
                exc,
            )
            return None

    def _is_oversized(self, size_bytes) -> bool:
        """Whether a user's upload of this size is over the ceiling of its kind."""
        if self.kind not in USER_UPLOAD_KINDS:
            return False
        from .upload import max_upload_bytes

        return size_bytes > max_upload_bytes(self.kind)

    def _delete_oversized_upload(self, storage_path, size_bytes, raise_storage_errors):
        """Delete an upload that is over the ceiling of its kind. Called with
        the row locked (see `confirm_upload`)."""
        _log.warning(
            "Upload for manifest %s at '%s' has %d bytes, more than allowed for "
            "its kind; deleting it instead of confirming it.",
            self.id,
            storage_path,
            size_bytes,
        )
        try:
            default_storage.delete(storage_path)
        except Exception as exc:
            # The object is still there. A caller that must tell that from a
            # missing file (the sweep, which would otherwise drop the manifest
            # and with it the record of the object) gets the error.
            if raise_storage_errors:
                raise
            _log.warning(
                "Could not delete the oversized upload at '%s': %s",
                storage_path,
                exc,
            )

    def finish_upload(self, file=None):
        """Confirm the upload (see `confirm_upload`), or store `file` as it."""
        if file is None:
            self.confirm_upload()
        else:
            self.save_file(file)

    def exists(self):
        """Whether the manifest has a file.

        Only checks the manifest. An upload that has arrived but is not confirmed
        yet has none; `confirm_upload` looks for it in storage.
        """
        return bool(self.file)

    is_valid = exists

    def _file_or_raise(self):
        """The file, confirming an upload that has arrived (see `confirm_upload`)."""
        if not self.confirm_upload():
            raise OSError(
                f"Manifest {self.id} does not have a file associated with it."
            )
        return self.file

    def open(self, *args, **kwargs):
        file = self._file_or_raise()
        with missing_file_guard(self):
            return file.open(*args, **kwargs)

    def read(self, *args, **kwargs):
        file = self._file_or_raise()
        with missing_file_guard(self):
            return file.read(*args, **kwargs)

    def save(self, *args, **kwargs):
        # A copy (`deepcopy`) is inserted with the state of the row it copies
        adding = self._state.adding or self.pk is None
        update_fields = kwargs.get("update_fields")
        if (
            # A deferred file is not loaded to look: the save writes what is
            # loaded, and would write back a key that was replaced since
            "file" not in self.get_deferred_fields()
            and self.file
            and not self.file._committed
            and (update_fields is None or "file" in update_fields)
        ):
            self._save_with_file(self.file, adding, *args, **kwargs)
            return
        super().save(*args, **kwargs)
        # We have no file but a file name; make sure no file with the same name already
        # exists at the targeted storage location
        if adding and not self.file and self.filename:
            # We just created this manifest and no file was passed on creation
            try:
                storage_path = self.generate_storage_path()
            except SuspiciousFileOperation:
                # We ignore this
                _log.info(
                    f"Manifest {self.id} has no file associated with it, and the "
                    f"filename '{self.filename}' appears invalid."
                )
                return
            if default_storage.exists(storage_path):
                if settings.DELETE_EXISTING_FILES:
                    default_storage.delete(storage_path)
                else:
                    raise RuntimeError(
                        "A new manifest was generated, but an existing file was found "
                        f"at the storage path {storage_path}. Set "
                        f"DELETE_EXISTING_FILES to True to ignore this error."
                    )

    def _save_with_file(self, file, adding, *args, **kwargs):
        """Save the manifest with the file assigned to it, which is not stored
        yet: under a key of its own (`_store_replacing`), never under the plain
        key, which is the direct upload's, and under the file's own name, as
        before keys of their own (the filename may be a display name, as the
        importer's is the measurement's, which storage need not take).

        A new row is inserted first (the key needs its id), without the file,
        and the file stored in the same transaction, so that the manifest is
        published with it. An existing row is written with the file, in the
        update of the locked row that publishes it, so that no lock is held
        while the file is stored. It is confirmed as the caller set it. Should
        saving fail, the instance is as it was: unsaved if it was new, and with
        the file still to store."""
        pk = self.pk
        state_adding = self._state.adding
        using = kwargs.get("using") or router.db_for_write(Manifest, instance=self)
        update_fields = kwargs.pop("update_fields", None)
        # What `Model.save` checks, before anything is stored
        self._prepare_related_fields_for_save(operation_name="save")
        if update_fields is not None:
            unknown = set(update_fields) - self._meta._non_pk_concrete_field_names
            if unknown:
                raise ValueError(
                    "The following fields do not exist in this model, are m2m "
                    "fields, primary keys, or are non-concrete fields: "
                    + ", ".join(sorted(unknown))
                )
        # `update_fields` updates, as `force_update` does: no row is inserted
        update_only = update_fields is not None or bool(kwargs.get("force_update"))
        if update_only and kwargs.get("force_insert"):
            raise ValueError("Cannot force both insert and updating in model saving.")
        if update_only and pk is None:
            raise ValueError("Cannot force an update in save() with no primary key.")
        content = file.file if hasattr(file, "file") else file
        name = os.path.basename(file.name or "") or None
        self.file = None
        try:
            # A row is inserted if asked to (`force_insert`, which fails on a
            # row that exists, as it does without a file), or if the instance
            # is new and no row has its id. A new instance with the id of a row
            # updates that row, as Django has it, and replaces its file: saved
            # without the file first, the row would lose the reference to the
            # file to delete.
            insert = bool(kwargs.get("force_insert")) or (
                adding
                and not (
                    pk is not None
                    and Manifest.objects.using(using).filter(pk=pk).exists()
                )
            )
            if insert and update_only:
                raise DatabaseError("Forced update did not affect any rows.")
            if insert:
                if pk is not None:
                    # Not an update of a row that turned up meanwhile
                    kwargs["force_insert"] = kwargs.get("force_insert") or True
                with transaction.atomic(using=using):
                    super().save(*args, **kwargs)
                    self._store_replacing(
                        content, _size_in_bytes(file), confirm=False,
                        filename=name, using=using,
                    )
            else:
                self._store_replacing(
                    content, _size_in_bytes(file), confirm=False,
                    also=self._values_of(update_fields), filename=name, using=using,
                )
                self._state.adding = False
                self._state.db = using
        except BaseException:
            self.pk = pk
            self._state.adding = state_adding
            self.file = file
            raise

    def _values_of(self, fields=None):
        """The columns of `fields` (all that are loaded if None, as a save
        writes them) as this instance has them, for an update that writes them
        with the file; not the file, nor `updated_at`, which that update
        sets."""
        deferred = self.get_deferred_fields()
        return {
            field.attname: getattr(self, field.attname)
            for field in self._meta.concrete_fields
            if not field.primary_key
            and field.name not in ("file", "updated_at")
            and (
                field.attname not in deferred
                if fields is None
                else field.name in fields or field.attname in fields
            )
        }

    def save_file(self, fobj, size_bytes=None, filename=None, update_fields=()):
        """Store `fobj` as this manifest's file, replacing the file it has.

        The manifest is confirmed with it: a file stored by the application
        itself is as confirmed as an upload that was found in storage. Pass
        `size_bytes` where the caller knows it, so that storage need not be asked,
        and `filename` to store it under another name than the manifest's.
        `update_fields` of the instance are written with the file, in the
        update that publishes it.
        """
        if size_bytes is None:
            size_bytes = _size_in_bytes(fobj)
        self._store_replacing(
            fobj,
            size_bytes,
            filename=filename,
            also=self._values_of(update_fields) if update_fields else None,
        )

    def _with_content_type(self, fobj):
        """`fobj`, told its content type if it is an attachment: a storage
        backend that is not told the type guesses it from the name, and would
        serve an `.html` or `.svg` attachment inline."""
        if self.kind != "att":
            return fobj
        from .upload import storage_content_type

        if not isinstance(fobj, File):
            fobj = File(fobj)
        fobj.content_type = self.content_type or storage_content_type(self.filename)
        return fobj

    def _store_replacing(
        self, fobj, size_bytes, confirm=True, also=None, filename=None, using=None
    ):
        """Store `fobj` as the file, and delete the file it replaces.

        `confirm` confirms the manifest with the file (else `confirmed_at` is
        not written, so that a stale instance cannot undo a confirmation);
        `also` are further columns written with it, in the same update;
        `filename` is the name to store it under, if not the manifest's.

        The file is written first, under a key no other write uses: the name
        of the file in a directory of its own (`_replacement_name`), so that
        two writers storing the file at once, or storage that overwrites,
        cannot put different bytes under one key. Also the first file of a
        manifest: the plain key is left to a direct upload, which
        `confirm_upload` looks for there. The reference then changes in one
        update of the locked row, and the file that update displaces is deleted
        only once it is committed. So the reference always names the bytes it
        was written with: not only when storing fails (the old file stays), but
        also when the transaction is rolled back (the old file is still there
        for the reference that comes back), and when two writers replace the
        file at once (each stores its own object, and the last update wins). A
        rollback leaves the new object behind in storage, unreferenced. A write
        that fails once the object is stored removes it again, and leaves the
        instance with the file it had.
        """
        encoded = _as_bytes(fobj)
        if encoded is not fobj:
            fobj, size_bytes = encoded, encoded.size
        fobj = self._with_content_type(fobj)
        previous = self.file.name if self.file else None
        # Never under the plain key (`generate_storage_path`), which is the
        # direct upload's: `confirm_upload` would take an object a rolled-back
        # write left there for the upload, and serve its bytes
        replacement = self._replacement_name(filename)
        try:
            self.file.save(replacement, fobj, save=False)
        except Exception:
            # Local storage creates the file before it writes it; what was
            # written of it has no manifest to remove it with. The name is
            # this write's own
            _delete_from_storage(
                {self.file.field.generate_filename(self, replacement)}
            )
            raise
        name = self.file.name
        now = timezone.now()
        using = using or router.db_for_write(Manifest, instance=self)
        values = {
            **(also or {}),
            "file": name,
            "updated_at": now,
        }
        if confirm:
            values["confirmed_at"] = now
        # Whether leaving the block below commits: once a commit is attempted,
        # a failure does not tell whether the row references the object
        commits = not transaction.get_connection(using).in_atomic_block
        committing = False
        try:
            if size_bytes is None:
                # What storage holds, for a size the content did not tell
                size_bytes = self.file.size
            values["size_bytes"] = size_bytes
            with transaction.atomic(using=using):
                # The file to delete is the one the row references when the new
                # one takes its place: a concurrent writer may have replaced the
                # one this instance was loaded with, and deleted it
                current = (
                    Manifest.objects.using(using)
                    .select_for_update()
                    .values_list("file", flat=True)
                    .get(pk=self.pk)
                )
                Manifest.objects.using(using).filter(pk=self.pk).update(**values)
                if current and current != name:
                    transaction.on_commit(
                        lambda: _delete_from_storage({current}), using=using
                    )
                committing = commits
        except BaseException:
            if committing:
                # The commit may have gone through (the connection was lost
                # before it was acknowledged): the object stays, as the row
                # may reference it
                _log.warning(
                    "Storing %s for manifest %s: outcome of the commit unknown, "
                    "the object is kept", name, self.pk,
                )
            else:
                # Not published (also when the manifest was deleted while the
                # file was stored): nothing references the object
                _delete_from_storage({name})
            # The instance keeps the file it had
            self.file.name = previous
            raise
        if confirm:
            self.confirmed_at = now
        self.updated_at = now
        self.size_bytes = size_bytes

    def _replacement_name(self, filename=None):
        """The name under which a file the application stores for this manifest
        is stored: its filename (or `filename`) in a directory no other write
        uses. Only the storage key changes; the filename of the manifest
        stays."""
        return f"{secrets.token_hex(8)}/{filename or self.filename}"

    def deepcopy(self, permissions=None):
        copy = Manifest.objects.get(pk=self.pk)
        copy.pk = None  # This will lead to the creation of a new instance on save
        copy.file = None
        # Confirmed once its own file is in place (see `save_file`), not before
        copy.confirmed_at = None
        copy.size_bytes = None
        copy.folder = None  # Caller is responsible for assigning to a folder

        # Set permissions
        if permissions is not None:
            copy.permissions = permissions

        # Save to get a pk
        copy.save()

        # Copy the actual data file; its size is known, storage need not be asked
        with missing_file_guard(self), self.file.open(mode="rb") as file:
            copy.save_file(file, size_bytes=self.size_bytes)

        # Save again
        copy.save()

        return copy

    def generate_storage_path(self):
        """Full path of the file on the storage backend"""
        return self.file.field.generate_filename(self, clean_name(self.filename))
