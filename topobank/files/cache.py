"""A cache in front of storage reads of small derived files.

Plots read many small files the system wrote (the data series of an analysis,
say), and each read from an object store is a request of its own. Their
content is kept in Django's cache (Redis in production), not in the database:
it is a copy that exists only to save a request, and the cache evicts it when
memory runs short.

A file is cached under its storage key and the time it was stored
(`Manifest.confirmed_at`). The application never stores other bytes under a key
(`Manifest.save_file`), so an entry never needs to be invalidated: a replaced
file has a key of its own, and the entry of the old one expires. Only files the
system writes are cached (`kind == "der"`), as no direct upload, which could be
posted again under its presigned key, ever writes those; and only files of a
known size that is at most `TOPOBANK_FILE_CACHE_MAX_BYTES`.

Entries expire after `TOPOBANK_FILE_CACHE_TIMEOUT` seconds. The Celery broker
may share the Redis of the cache: an eviction policy that evicts only keys that
expire (`volatile-lru`) then never touches the broker's. A cache that is down
or refuses only makes reads go to storage (`IGNORE_EXCEPTIONS`).
"""

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor

from django.conf import settings
from django.core.cache import caches
from django.core.files.storage import default_storage

from ..settings import defaults
from .missing import MissingFileError, report_missing_file

_log = logging.getLogger(__name__)


def _setting(name):
    return getattr(settings, name, getattr(defaults, name))


def file_cache():
    """The cache that holds file contents (`TOPOBANK_FILE_CACHE`, an alias in
    `CACHES`)."""
    return caches[_setting("TOPOBANK_FILE_CACHE")]


def is_cacheable(manifest):
    """Whether the content of `manifest`'s file is kept in the cache."""
    max_bytes = _setting("TOPOBANK_FILE_CACHE_MAX_BYTES")
    return (
        bool(max_bytes)
        and manifest.kind == "der"
        and bool(manifest.file)
        and manifest.confirmed_at is not None
        and manifest.size_bytes is not None
        and manifest.size_bytes <= max_bytes
    )


def cache_key(manifest):
    """The key of the content of `manifest`'s file in the cache: its storage
    key and when it was stored, hashed into a key any cache backend accepts."""
    identity = f"{manifest.file.name}\0{manifest.confirmed_at.isoformat()}"
    return "topobank-file:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _read_from_storage(name):
    with default_storage.open(name, "rb") as fobj:
        return fobj.read()


def read_content(manifest):
    """The content of `manifest`'s file, as bytes: from the cache, if it is
    there, else from storage (and then kept in the cache if it is cacheable).
    A file missing in storage raises `MissingFileError` (see
    `missing_file_guard`)."""
    cacheable = is_cacheable(manifest)
    if cacheable:
        content = file_cache().get(cache_key(manifest))
        if content is not None:
            return content
    name = manifest._file_or_raise().name
    try:
        content = _read_from_storage(name)
    except FileNotFoundError as exc:
        report_missing_file(manifest, name)
        raise MissingFileError(manifest, name) from exc
    if cacheable:
        file_cache().set(
            cache_key(manifest), content, _setting("TOPOBANK_FILE_CACHE_TIMEOUT")
        )
    return content


def read_contents(manifests, max_workers=None):
    """The contents of the files of `manifests`, as a dict from each manifest's
    id to bytes, read with as few requests as there are: the cached ones in one
    round trip to the cache, the others from storage in parallel (and then kept
    in the cache, those that are cacheable).

    A file that cannot be read (missing in storage, which is reported, or
    storage refusing) is left out, so that a caller can fall back to having the
    client fetch it. Manifests without a file are left out too.
    """
    manifests = [m for m in manifests if m.file]
    if max_workers is None:
        max_workers = _setting("TOPOBANK_FILE_CACHE_READ_WORKERS")
    keys = {m.pk: cache_key(m) for m in manifests if is_cacheable(m)}
    cached = file_cache().get_many(list(keys.values())) if keys else {}
    contents = {
        pk: cached[key] for pk, key in keys.items() if cached.get(key) is not None
    }
    missing = [m for m in manifests if m.pk not in contents]
    if not missing:
        return contents

    def read(manifest):
        # Storage only: no database in these threads
        try:
            return manifest, _read_from_storage(manifest.file.name), None
        except Exception as exc:  # reported below, in the caller's thread
            return manifest, None, exc

    if len(missing) == 1 or max_workers <= 1:
        results = [read(m) for m in missing]
    else:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(missing))) as pool:
            results = list(pool.map(read, missing))

    to_cache = {}
    for manifest, content, exc in results:
        if exc is None:
            contents[manifest.pk] = content
            if manifest.pk in keys:
                to_cache[keys[manifest.pk]] = content
        elif isinstance(exc, FileNotFoundError):
            report_missing_file(manifest, manifest.file.name)
        else:
            _log.warning(
                "Could not read file '%s' of manifest %s: %s",
                manifest.file.name,
                manifest.pk,
                exc,
            )
    if to_cache:
        file_cache().set_many(to_cache, _setting("TOPOBANK_FILE_CACHE_TIMEOUT"))
    return contents
