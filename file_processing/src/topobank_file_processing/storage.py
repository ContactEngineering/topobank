"""Where a run reads its data file from and writes its files to.

A `Storage` moves whole files by key, and nothing else: it does not list,
check existence or read back. It holds no state of a run; `handler.run` builds
every key it uses (`FolderWriter`). A runtime supplies the storage of its
environment: `LocalStorage` for a directory, `s3.S3Storage` for a bucket, and
topobank its own, over Django's file storage.
"""

import logging
import os
import posixpath
import re
import shutil
from typing import Iterable, Protocol

_log = logging.getLogger(__name__)


class Storage(Protocol):
    """A store of files under keys (relative paths with forward slashes)."""

    def download(self, key: str, path: str) -> None:
        """Copy the file stored as `key` to the local `path`. Raises
        FileNotFoundError if there is none."""

    def upload(self, path: str, key: str) -> int:
        """Store the local file `path` as `key`, replacing what is there;
        returns its size in bytes."""

    def delete(self, keys: Iterable[str]) -> None:
        """Delete the files `keys`. A key that is not stored is skipped."""


def clean_filename(name):
    """The name of a derived file as a storage key spells it.

    Each segment of the relative path `name` is stripped of whatever is not a
    letter, a digit, `-`, `_` or `.`, with spaces turned into underscores.
    Raises ValueError for a name that leaves its folder or has a segment of
    which nothing is left.
    """
    name = posixpath.normpath(str(name).replace("\\", "/"))
    segments = [
        re.sub(r"[^-\w.]", "", segment.strip().replace(" ", "_"))
        for segment in name.split("/")
    ]
    if name.startswith("/") or any(s in ("", ".", "..") for s in segments):
        raise ValueError(f"'{name}' does not name a file in a folder.")
    return "/".join(segments)


class FolderWriter:
    """Writes the files of a run into its folder of a storage, and remembers
    their keys.

    The writer an inspection is given (`inspection.Writer`). The one place
    where the keys of derived files are built: the folder, joined to the cleaned
    name (`clean_filename`).
    """

    def __init__(self, storage, folder):
        self.storage = storage
        self.folder = folder.rstrip("/")
        self.keys = []

    @property
    def prefix(self):
        return self.folder

    def key(self, name):
        return f"{self.folder}/{clean_filename(name)}"

    def save(self, name, path):
        key = self.key(name)
        if key in self.keys:
            raise ValueError(f"'{name}' was written before as '{key}'.")
        self.keys.append(key)
        try:
            size = self.storage.upload(path, key)
        except BaseException:
            # It may have stored part of the file, which nothing refers to
            try:
                self.delete([key])
            except Exception:
                # Still remembered, for a later `delete()` of everything
                _log.exception("Could not delete '%s', whose upload failed", key)
            raise
        return {"key": key, "size": size}

    def delete(self, keys=None):
        """Delete `keys` (by default all) that were written."""
        keys = list(self.keys if keys is None else keys)
        self.storage.delete(keys)
        deleted = set(keys)
        self.keys = [key for key in self.keys if key not in deleted]


class LocalStorage:
    """A storage in the directory `root`.

    Links are followed before a key is checked, so that no key reaches a file
    outside of `root` through a link inside of it."""

    def __init__(self, root):
        self.root = os.path.realpath(root)

    def _path(self, key):
        path = os.path.realpath(os.path.join(self.root, *key.split("/")))
        if os.path.commonpath([self.root, path]) != self.root or path == self.root:
            raise ValueError(f"'{key}' is not a key of this storage.")
        return path

    def download(self, key, path):
        shutil.copyfile(self._path(key), path)

    def upload(self, path, key):
        target = self._path(key)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(path, target)
        return os.path.getsize(target)

    def delete(self, keys):
        for key in keys:
            try:
                os.remove(self._path(key))
            except FileNotFoundError:
                pass
