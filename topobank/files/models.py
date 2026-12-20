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
from django.db import models, transaction
from django.db.models import Case, F, Q, Value, When
from django.db.models.functions import Coalesce
from django.dispatch import Signal
from django.utils import timezone
from storages.utils import clean_name

from ..authorization.mixins import PermissionMixin
from ..authorization.models import AuthorizedManager
from ..settings import defaults
from ..supplib.json import ExtendedJSONEncoder
from .missing import missing_file_guard
from .utils import confined_key, file_storage_path, is_folder_filename, is_storage_key

_log = logging.getLogger(__name__)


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


#: Sent by `Manifest.confirm_upload` when it confirms an upload that had not
#: been confirmed (``sender=Manifest, manifest=...``), inside the transaction
#: that records the confirmation: what a receiver writes commits with it, or
#: neither does. A file stored by the application (`save_file`) is not an
#: upload and sends nothing.
upload_confirmed = Signal()


def cached_content_max_bytes():
    """Largest file of which a copy is kept in the database (see
    `Manifest.cached_content`)."""
    return getattr(
        settings,
        "TOPOBANK_MANIFEST_CACHED_CONTENT_MAX_BYTES",
        defaults.TOPOBANK_MANIFEST_CACHED_CONTENT_MAX_BYTES,
    )


def content_for_db(content, filename=None):
    """The copy of a file's `content` to keep in the database, or None if it
    gets none: if it is larger than `cached_content_max_bytes` or not UTF-8
    text.

    `content` is bytes, a str, or a file object. A file object is read from its
    start, at most one byte beyond the limit, and rewound for whoever stores
    it; one that cannot be rewound gets no copy and is not read at all.
    """
    max_bytes = cached_content_max_bytes()
    if hasattr(content, "read"):
        try:
            size = content.size
        except (AttributeError, OSError, ValueError):
            size = None
        if size is not None and size > max_bytes:
            _log.warning(
                "File '%s' (%d bytes) is larger than %d bytes; no copy of it is "
                "kept in the database.",
                filename,
                size,
                max_bytes,
            )
            return None
        seekable = getattr(content, "seekable", None)
        rewound = seekable is None or seekable()
        if rewound:
            # A stream may say it can be rewound, or not say anything, and
            # still fail to; it has not been read from then
            try:
                content.seek(0)
            except (AttributeError, OSError, ValueError):
                rewound = False
        if not rewound:
            _log.warning(
                "File '%s' cannot be rewound; no copy of it is kept in the "
                "database.",
                filename,
            )
            return None
        # A file larger than the limit is only read up to just beyond it. A
        # read may return less than asked for before the end of the file, so
        # it is read until the end or the limit
        chunks = []
        nb_read = 0
        while nb_read <= max_bytes:
            chunk = content.read(max_bytes + 1 - nb_read)
            if not chunk:
                break
            chunks.append(chunk)
            nb_read += len(chunk)
        data = chunks[0][:0].join(chunks) if chunks else b""
        content.seek(0)
    else:
        data = content
    if isinstance(data, str):
        text = data
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            _log.warning(
                "File '%s' is not UTF-8 text; no copy of it is kept in the "
                "database.",
                filename,
            )
            return None
    # The size of the file, not of the decoded text
    nb_bytes = len(data) if isinstance(data, bytes) else len(text.encode("utf-8"))
    if nb_bytes > cached_content_max_bytes():
        _log.warning(
            "File '%s' (%d bytes) is larger than %d bytes; no copy of it is kept "
            "in the database.",
            filename,
            nb_bytes,
            cached_content_max_bytes(),
        )
        return None
    if "\x00" in text:
        # PostgreSQL text cannot hold NUL characters
        _log.warning(
            "File '%s' contains NUL characters; no copy of it is kept in the "
            "database.",
            filename,
        )
        return None
    return text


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

    def open_file(self, filename: str, mode: str = "r"):
        try:
            # With the copy of the content, which is read right away
            manifest = self.files(manager="with_content").get(filename=filename)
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

    def save_file(self, filename: str, kind: str, fobj, cache_in_db: bool = False):
        """Store `fobj` as the file `filename` of this folder, replacing a file
        of that name.

        With `cache_in_db`, a copy of the content is also kept in the database
        (`Manifest.cached_content`), if it is text and small enough, so that
        reading it needs no request to storage. The writer decides: nothing is
        copied unless asked for.
        """
        fobj.name = filename  # Make sure the filenames are the same
        # The entry is published with its file or not at all: a write that
        # fails leaves no manifest without a file in the folder (nor the
        # metadata of a write that did not happen on one that has a file)
        with transaction.atomic():
            try:
                manifest = self.files.get(filename=filename)
            except Manifest.DoesNotExist:
                manifest = Manifest.objects.create(filename=filename)
            manifest.permissions = self.permissions
            manifest.folder = self
            manifest.kind = kind
            manifest.save(update_fields=["permissions", "folder", "kind"])
            # Replaces the file it has, together with the copy of its content
            manifest.save_file(fobj, cache_in_db=cache_in_db)

    def save_json(self, filename: str, data, cache_in_db: bool = False):
        """Store `data` as the JSON file `filename` (see `save_file`)."""
        self.save_file(
            filename,
            "der",
            # Bytes, whose size is known without asking storage
            ContentFile(json.dumps(data, cls=ExtendedJSONEncoder).encode("utf-8")),
            cache_in_db=cache_in_db,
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
        return self.get_files().filter(confirmed_at__isnull=False)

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


class ManifestManager(AuthorizedManager):
    """Default manager of `Manifest`, which defers `cached_content`."""

    def get_queryset(self):
        return super().get_queryset().defer("cached_content")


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
    # Managers
    #
    # The default manager leaves out the copy of the content
    # (`cached_content`): listings and lookups of manifests do not need it. It
    # is loaded when it is first read, or up front with `with_content`.
    objects = ManifestManager()
    with_content = AuthorizedManager()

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

    # A copy of the file's content, kept when the writer of the file asks for it
    # (`save_file(..., cache_in_db=True)`), so that reading the file needs no
    # request to storage. Storage remains the original: the copy is written with
    # the file, cleared whenever the file is replaced without one, and null for
    # every file whose writer did not ask, or that is not text or too large
    # (`TOPOBANK_MANIFEST_CACHED_CONTENT_MAX_BYTES`). It is not meant to be
    # queried: data that should be queryable belongs into the result of a
    # workflow (`WorkflowResult.result_data`).
    cached_content = models.TextField(null=True, blank=True)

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
        # One round trip to storage: the size tells whether the file is there
        try:
            size_bytes = default_storage.size(storage_path)
        except FileNotFoundError:
            _log.debug("...no file found. Cannot confirm the upload.")
            return False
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
            return False
        _log.debug("...found file, updating manifest.")
        now = timezone.now()
        previous = (self.file, self.size_bytes, self.confirmed_at)
        try:
            with transaction.atomic():
                # Only a manifest without a file is confirmed, and `confirmed_at`
                # is kept where it was already set (a copy whose file never
                # arrived, say)
                confirmed = (
                    Manifest.objects.filter(pk=self.pk)
                    .filter(Q(file__isnull=True) | Q(file=""))
                    .update(
                        file=storage_path,
                        size_bytes=size_bytes,
                        confirmed_at=Coalesce("confirmed_at", Value(now)),
                        # An upload has no copy in the database
                        cached_content=None,
                    )
                )
                if confirmed:
                    self.file = self.file.field.attr_class(
                        self, self.file.field, storage_path
                    )
                    self.size_bytes = size_bytes
                    self.cached_content = None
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

    def open(self, mode="rb"):
        """Open the file. A file with a copy in the database (`cached_content`)
        is read from there, without a request to storage.

        Opening it for writing drops the copy, which may then no longer be the
        file's content, and confirms the file anew, so that a copy made of what
        was read before (`cache_result_files`) is not stored. Writers should
        use `save_file`, which replaces a file and its copy together.
        """
        self._cached_stream = None
        if any(c in mode for c in "wax+"):
            now = timezone.now()
            if self.pk is not None:
                Manifest.objects.filter(pk=self.pk).update(
                    cached_content=None,
                    # A file that was not confirmed is not by being written
                    confirmed_at=Case(
                        When(confirmed_at__isnull=False, then=Value(now)),
                        default=F("confirmed_at"),
                    ),
                )
            self.cached_content = None
            if self.confirmed_at is not None:
                self.confirmed_at = now
        elif self.cached_content is not None:
            stream = io.BytesIO(self.cached_content.encode("utf-8"))
            if "b" not in mode:
                # Decoded as storage does it, with universal newlines
                stream = io.TextIOWrapper(stream, encoding="utf-8")
            # Kept, so that `read` continues on it
            self._cached_stream = stream
            return stream
        file = self._file_or_raise()
        with missing_file_guard(self):
            return file.open(mode)

    def read(self, *args, **kwargs):
        """Read from the file from where the last read stopped, as
        `FieldFile.read` does: as bytes, or as text after `open` in text
        mode."""
        if self.cached_content is not None:
            stream = getattr(self, "_cached_stream", None)
            if stream is None or stream.closed:
                stream = self._cached_stream = io.BytesIO(
                    self.cached_content.encode("utf-8")
                )
            return stream.read(*args, **kwargs)
        file = self._file_or_raise()
        with missing_file_guard(self):
            return file.read(*args, **kwargs)

    def refresh_from_db(self, *args, **kwargs):
        # A stream on a copy that is no longer this manifest's is dropped, so
        # that `read` does not continue on the content of a replaced file
        previous = self.__dict__.get("cached_content")
        super().refresh_from_db(*args, **kwargs)
        if self.__dict__.get("cached_content") != previous:
            self._cached_stream = None

    def save(self, *args, **kwargs):
        created = self.pk is not None  # True on creation of the manifest
        file = None
        if not created and self.file:
            # We have a file but no id yet hence cannot create a storage path
            file = self.file
            self.file = None
        super().save(*args, **kwargs)
        if file:
            # Now set the file name; we have an id and can create a storage path and
            # upload the file
            self.file = file
            super().save(update_fields=["file"])
        # We have no file but a file name; make sure no file with the same name already
        # exists at the targeted storage location
        if not created and not self.file and self.filename:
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

    def save_file(self, fobj, size_bytes=None, cache_in_db=False):
        """Store `fobj` as this manifest's file, replacing the file it has.

        The manifest is confirmed with it: a file stored by the application
        itself is as confirmed as an upload that was found in storage. Pass
        `size_bytes` where the caller knows it, so that storage need not be asked.
        With `cache_in_db`, a copy of the content is kept in the database (see
        `cached_content`); otherwise the copy of the file it replaces is cleared.
        """
        if self.kind == "att":
            # A storage backend that is not told the type guesses it from the
            # name, and would serve an `.html` or `.svg` attachment inline
            from .upload import storage_content_type

            if not isinstance(fobj, File):
                fobj = File(fobj)
            fobj.content_type = self.content_type or storage_content_type(
                self.filename
            )
        cached_content = (
            content_for_db(fobj, filename=self.filename) if cache_in_db else None
        )
        self._cached_stream = None
        if size_bytes is None:
            size_bytes = _size_in_bytes(fobj)
        self._store_replacing(fobj, cached_content, size_bytes)

    def _store_replacing(self, fobj, cached_content, size_bytes):
        """Store `fobj` as the file, with `cached_content` as its copy, and
        delete the file it replaces.

        A replacement is written first, under a key no other write uses: the
        name of the file in a directory of its own (`_replacement_name`), so
        that two writers replacing the file at once, or storage that
        overwrites, cannot put different bytes under one key. The first file
        of a manifest keeps the plain key, as an upload does, and is stored while
        the row is locked, so that only one first write takes it. The reference
        and the copy then change together, in one update of the locked row,
        and the file that update displaces is deleted only once it is
        committed. So storage and the copy do not disagree: not when storing
        fails (the old file and its copy stay), not when the transaction is
        rolled back (the old file is still there for the reference that comes
        back), and not when two writers replace the file at once (each stores
        its own object, and the last update wins with its own copy). A
        rollback leaves the new object behind in storage, unreferenced.
        """
        if not self.file:
            with transaction.atomic():
                # Another writer may have stored the first file since this
                # instance was loaded: the row decides, and stays locked until
                # this first file is published, so that two first writes do
                # not both take the plain key
                current = (
                    Manifest.objects.select_for_update()
                    .values_list("file", flat=True)
                    .get(pk=self.pk)
                )
                if not current:
                    self._store_and_publish(
                        fobj, self.filename, cached_content, size_bytes
                    )
                    return
        self._store_and_publish(
            fobj, self._replacement_name(), cached_content, size_bytes
        )

    def _store_and_publish(self, fobj, name, cached_content, size_bytes):
        """Store `fobj` under `name`, then reference it, with `cached_content`,
        in the locked row, and delete the file it displaces once committed."""
        self.file.save(name, fobj, save=False)
        name = self.file.name
        confirmed_at = timezone.now()
        if size_bytes is None:
            # What storage holds, for a size the content did not tell
            size_bytes = self.file.size
        try:
            with transaction.atomic():
                # The file to delete is the one the row references when the new
                # one takes its place: a concurrent writer may have replaced the
                # one this instance was loaded with, and deleted it
                current = (
                    Manifest.objects.select_for_update()
                    .values_list("file", flat=True)
                    .get(pk=self.pk)
                )
                Manifest.objects.filter(pk=self.pk).update(
                    file=name,
                    cached_content=cached_content,
                    confirmed_at=confirmed_at,
                    size_bytes=size_bytes,
                    updated_at=confirmed_at,
                )
                if current and current != name:
                    transaction.on_commit(lambda: _delete_from_storage({current}))
        except Manifest.DoesNotExist:
            # Deleted while the file was stored: nothing references it
            _delete_from_storage({name})
            raise
        self.confirmed_at = confirmed_at
        self.updated_at = confirmed_at
        self.size_bytes = size_bytes
        self.cached_content = cached_content

    def _replacement_name(self):
        """The name under which a file replacing this manifest's is stored:
        its filename in a directory no other write uses. Only the storage key
        changes; the filename of the manifest, and the name a download gets,
        stay."""
        return f"{secrets.token_hex(8)}/{self.filename}"

    def deepcopy(self, permissions=None):
        # With all fields: an instance with deferred ones is saved as an update
        # of them, which it cannot be without a primary key
        copy = Manifest.with_content.get(pk=self.pk)
        # A file with a copy in the database gets one in the clone too
        cache_in_db = copy.cached_content is not None
        copy.pk = None  # This will lead to the creation of a new instance on save
        copy.file = None
        copy.cached_content = None
        # Confirmed once its own file is in place (see `save_file`), not before
        copy.confirmed_at = None
        copy.size_bytes = None
        copy.folder = None  # Caller is responsible for assigning to a folder

        # Set permissions
        if permissions is not None:
            copy.permissions = permissions

        # Save to get a pk
        copy.save()

        # Copy the actual data file; its size is known, storage need not be
        # asked. The copy of its content is made from the bytes stored, not
        # taken from the original's, which may be that of a file since replaced
        with missing_file_guard(self), self.file.open(mode="rb") as file:
            copy.save_file(file, size_bytes=self.size_bytes, cache_in_db=cache_in_db)

        # Save again
        copy.save()

        return copy

    def generate_storage_path(self):
        """Full path of the file on the storage backend"""
        return self.file.field.generate_filename(self, clean_name(self.filename))
