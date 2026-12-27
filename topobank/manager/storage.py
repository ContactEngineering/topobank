"""Derived files in Django's file storage: writing, listing and deleting them.

`DjangoStorage` is the storage `Topography.refresh_cache` hands to
`topobank_file_processing.handler.run`. Listing and batch deletion are what
cleaning up after a processing run needs; a run itself does neither.
"""

import logging
import os
import posixpath
import shutil

_log = logging.getLogger(__name__)


class DjangoStorage:
    """A Django storage backend as the storage of a processing run
    (`topobank_file_processing.storage.Storage`)."""

    def __init__(self, storage):
        self.storage = storage

    def download(self, key, path):
        try:
            with self.storage.open(key, "rb") as source, open(path, "wb") as target:
                shutil.copyfileobj(source, target)
        except FileNotFoundError:
            raise
        except Exception as exc:
            # An object store reports a missing object only once it is read,
            # with an error of its client (botocore's `ClientError`)
            response = getattr(exc, "response", None)
            error = response.get("Error", {}) if isinstance(response, dict) else {}
            if str(error.get("Code", "")) in ("404", "NoSuchKey", "NotFound"):
                raise FileNotFoundError(key) from exc
            raise

    def upload(self, path, key):
        with open(path, "rb") as fobj:
            stored = self.storage.save(key, fobj)
        if stored != key:
            # The backend stored it under another name: the key is taken, or
            # not one the backend accepts as it is. A run writes into a folder
            # of its own, under names cleaned before, so neither should happen.
            delete_keys(self.storage, [stored])
            raise OSError(f"The storage did not store '{key}' under its key.")
        return os.path.getsize(path)

    def delete(self, keys):
        """Delete `keys`; failures are logged, never raised."""
        delete_keys(self.storage, keys)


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

    Returns the keys that could not be deleted, in the order given, so that a
    caller can keep them and try again; the empty list if all are gone.
    """
    keys = list(keys)
    failed = []
    bucket = _bucket(storage)
    if bucket is None:
        for key in keys:
            try:
                storage.delete(key)
            except Exception as exc:  # deleting is cleanup; never fail on it
                _log.warning("Could not delete derived file %s: %s", key, exc)
                failed.append(key)
        return failed
    # Positions in `keys` of those not deleted: a key may fail before its
    # request, with it or in it, and they are returned in the order given
    failed = set()
    for start in range(0, len(keys), _DELETE_BATCH_SIZE):
        batch, object_keys = [], []
        for position in range(start, min(start + _DELETE_BATCH_SIZE, len(keys))):
            try:
                object_key = _object_key(storage, keys[position])
            except Exception as exc:
                # Not a key of this storage (`../a.txt` leaves its location):
                # a failure of this key alone, the others are still deleted
                _log.warning(
                    "Could not delete derived file %s: %s", keys[position], exc
                )
                failed.add(position)
                continue
            batch.append(position)
            object_keys.append(object_key)
        if not batch:
            continue
        try:
            response = bucket.delete_objects(
                Delete={
                    "Objects": [{"Key": object_key} for object_key in object_keys],
                    "Quiet": True,
                }
            )
        except Exception as exc:  # deleting is cleanup; never fail on it
            _log.warning(
                "Could not delete %d derived file(s), e.g. %s: %s",
                len(batch),
                keys[batch[0]],
                exc,
            )
            failed.update(batch)
            continue
        not_deleted = set()
        for error in response.get("Errors", []):
            not_deleted.add(error.get("Key", ""))
            _log.warning(
                "Could not delete derived file %s: %s",
                _storage_key(storage, error.get("Key", "")),
                error.get("Message"),
            )
        failed.update(
            position
            for position, object_key in zip(batch, object_keys)
            if object_key in not_deleted
        )
    return [keys[position] for position in sorted(failed)]
