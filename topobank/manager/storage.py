"""Derived files in Django's file storage: writing, listing and deleting them.

`StorageWriter` is the writer `Topography.refresh_cache` hands to
`topobank_file_processing.inspection.inspect_datafile`. Listing and batch
deletion are what cleaning up after a processing run needs.
"""

import logging
import os
import posixpath

_log = logging.getLogger(__name__)


class StorageWriter:
    """Writes derived files under a prefix of a Django storage backend."""

    def __init__(self, storage, prefix):
        self.storage = storage
        self.prefix = prefix.rstrip("/")
        self.keys = []

    def save(self, name, path):
        # Cleaned as a file field cleans the names of uploads
        key = self.storage.generate_filename(f"{self.prefix}/{name}")
        with open(path, "rb") as fobj:
            key = self.storage.save(key, fobj)
        self.keys.append(key)
        return {"key": key, "size": os.path.getsize(path)}

    def delete(self, keys=None):
        """Delete `keys` (by default all) that were stored; failures are logged,
        never raised."""
        keys = list(self.keys if keys is None else keys)
        delete_keys(self.storage, keys)
        deleted = set(keys)
        self.keys = [key for key in self.keys if key not in deleted]


# The most keys an object store deletes in one request
_DELETE_BATCH_SIZE = 1000


def _bucket(storage):
    """The bucket of an S3 storage (django-storages' `S3Storage`), or None.

    Recognized by a `bucket` that lists and deletes objects as boto3's does,
    so that this module needs neither Django nor django-storages, and a storage
    with a bucket of another kind (Google Cloud Storage, say) takes the generic
    path.
    """
    bucket = getattr(storage, "bucket", None)
    if hasattr(bucket, "objects") and hasattr(bucket, "delete_objects"):
        return bucket
    return None


def _object_key(storage, key):
    """The object key under which an S3 storage stores the storage key `key`.

    Cleaned as `S3Storage` cleans a name before it normalizes it (django-storages'
    `clean_name`), so that the listing and the deletion name the objects the
    storage's own methods would.
    """
    return storage._normalize_name(posixpath.normpath(key).replace("\\", "/"))


def _storage_key(storage, object_key):
    """The storage key of the object `object_key` (see `_object_key`)."""
    location = getattr(storage, "location", "").strip("/")
    if location and object_key.startswith(f"{location}/"):
        return object_key[len(location) + 1 :]
    return object_key


def list_keys(storage, prefix):
    """The keys stored in the folder `prefix` and its subfolders.

    On an S3 storage, one (paginated) listing of the prefix; elsewhere a walk of
    the folders, which on an object store would be a request per folder.
    """
    bucket = _bucket(storage)
    if bucket is not None:
        folder = _object_key(storage, prefix).rstrip("/") + "/"
        return [
            _storage_key(storage, obj.key) for obj in bucket.objects.filter(Prefix=folder)
        ]
    try:
        folders, files = storage.listdir(prefix)
    except FileNotFoundError:  # a local folder that was never written to
        return []
    keys = [f"{prefix}/{name}" for name in files]
    for name in folders:
        if name not in ("", ".", ".."):  # what a storage may list for "//" or "/./"
            keys += list_keys(storage, f"{prefix}/{name}")
    return keys


def delete_keys(storage, keys):
    """Delete storage `keys`, logging rather than raising a failure.

    On an S3 storage, up to `_DELETE_BATCH_SIZE` keys a request; elsewhere one
    key at a time.
    """
    keys = list(keys)
    bucket = _bucket(storage)
    if bucket is None:
        for key in keys:
            try:
                storage.delete(key)
            except Exception as exc:  # deleting is cleanup; never fail on it
                _log.warning("Could not delete derived file %s: %s", key, exc)
        return
    for start in range(0, len(keys), _DELETE_BATCH_SIZE):
        batch = keys[start : start + _DELETE_BATCH_SIZE]
        try:
            response = bucket.delete_objects(
                Delete={
                    "Objects": [{"Key": _object_key(storage, key)} for key in batch],
                    "Quiet": True,
                }
            )
        except Exception as exc:  # deleting is cleanup; never fail on it
            _log.warning(
                "Could not delete %d derived file(s), e.g. %s: %s",
                len(batch),
                batch[0],
                exc,
            )
            continue
        for error in response.get("Errors", []):
            _log.warning(
                "Could not delete derived file %s: %s",
                _storage_key(storage, error.get("Key", "")),
                error.get("Message"),
            )
