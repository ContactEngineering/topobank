"""The cache in front of storage reads of small derived files
(`topobank.files.cache`)."""

import json
import uuid

import pytest
from django.apps import apps
from django.core.cache import caches
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

from topobank.files import cache as file_cache_module
from topobank.files.cache import cache_key, is_cacheable, read_contents
from topobank.files.missing import MissingFileError
from topobank.files.models import Manifest, ManifestSet

PermissionSet = apps.get_model("authorization", "PermissionSet")


@pytest.fixture
def folder(db):
    return ManifestSet.objects.create(permissions=PermissionSet.objects.create())


@pytest.fixture
def file_cache(settings):
    """A cache of its own, empty, as the file cache."""
    settings.CACHES = {
        **settings.CACHES,
        "files": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": f"files-{uuid.uuid4()}",
        },
    }
    settings.TOPOBANK_FILE_CACHE = "files"
    cache = caches["files"]
    cache.clear()
    return cache


@pytest.fixture
def storage_reads(mocker):
    """The names read from storage by the file cache."""
    names = []
    read = file_cache_module._read_from_storage

    def counting(name):
        names.append(name)
        return read(name)

    mocker.patch.object(file_cache_module, "_read_from_storage", counting)
    return names


def _derived(folder, filename, data):
    folder.save_json(filename, data)
    return Manifest.objects.get(folder=folder, filename=filename)


@pytest.mark.django_db
def test_a_derived_file_is_read_from_storage_once(folder, file_cache, storage_reads):
    manifest = _derived(folder, "a.json", {"v": 1})
    assert json.loads(manifest.read_content()) == {"v": 1}
    assert json.loads(Manifest.objects.get(pk=manifest.pk).read_content()) == {"v": 1}
    assert storage_reads == [manifest.file.name]
    assert file_cache.get(cache_key(manifest)) == b'{"v": 1}'


@pytest.mark.django_db
def test_a_replaced_file_is_read_anew_without_invalidation(
    folder, file_cache, storage_reads
):
    """A replacement has a key of its own: the entry of the old file is not
    found for it, and needs no removal."""
    old = _derived(folder, "a.json", {"v": 1})
    old.read_content()
    new = _derived(folder, "a.json", {"v": 2})
    assert cache_key(new) != cache_key(old)
    assert json.loads(new.read_content()) == {"v": 2}
    assert storage_reads == [old.file.name, new.file.name]


@pytest.mark.django_db
def test_a_file_stored_again_under_its_key_is_not_served_from_the_cache(
    folder, file_cache, storage_reads
):
    """A file of older code, rewritten under the same key, was stored anew: the
    time it was stored is part of the key."""
    manifest = _derived(folder, "a.json", {"v": 1})
    manifest.read_content()
    with default_storage.open(manifest.file.name, "wb") as fobj:
        fobj.write(b'{"v": 2}')
    manifest.confirmed_at = manifest.confirmed_at.replace(microsecond=1)
    Manifest.objects.filter(pk=manifest.pk).update(confirmed_at=manifest.confirmed_at)
    assert json.loads(manifest.read_content()) == {"v": 2}
    assert len(storage_reads) == 2


@pytest.mark.django_db
@pytest.mark.parametrize("kind", ["raw", "att"])
def test_an_uploaded_file_is_not_cached(folder, file_cache, storage_reads, kind):
    """An upload may be posted again under its presigned key: its content is
    never cached."""
    manifest = _derived(folder, "a.json", {"v": 1})
    Manifest.objects.filter(pk=manifest.pk).update(kind=kind)
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert not is_cacheable(manifest)
    manifest.read_content()
    manifest.read_content()
    assert len(storage_reads) == 2


@pytest.mark.django_db
def test_a_large_file_is_not_cached(folder, file_cache, storage_reads, settings):
    settings.TOPOBANK_FILE_CACHE_MAX_BYTES = 4
    manifest = _derived(folder, "a.json", {"v": 1})
    assert not is_cacheable(manifest)
    manifest.read_content()
    manifest.read_content()
    assert len(storage_reads) == 2


@pytest.mark.django_db
def test_no_file_is_cached_with_a_limit_of_zero(folder, file_cache, settings):
    settings.TOPOBANK_FILE_CACHE_MAX_BYTES = 0
    assert not is_cacheable(_derived(folder, "a.json", {"v": 1}))


@pytest.mark.django_db
def test_read_json_reads_through_the_cache(folder, file_cache, storage_reads):
    manifest = _derived(folder, "a.json", {"v": 1})
    assert folder.read_json("a.json") == {"v": 1}
    assert folder.read_json("a.json") == {"v": 1}
    assert storage_reads == [manifest.file.name]
    with pytest.raises(FileNotFoundError):
        folder.read_json("b.json")


@pytest.mark.django_db
def test_a_missing_file_is_reported(folder, file_cache, mocker):
    manifest = _derived(folder, "a.json", {"v": 1})
    default_storage.delete(manifest.file.name)
    report = mocker.patch.object(file_cache_module, "report_missing_file")
    with pytest.raises(MissingFileError):
        manifest.read_content()
    report.assert_called_once_with(manifest, manifest.file.name)


@pytest.mark.django_db
def test_read_contents_reads_cached_and_uncached_files_together(
    folder, file_cache, storage_reads, settings
):
    settings.TOPOBANK_FILE_CACHE_READ_WORKERS = 4
    manifests = [_derived(folder, f"series-{i}.json", {"i": i}) for i in range(6)]
    manifests[0].read_content()
    manifests[1].read_content()
    storage_reads.clear()

    contents = read_contents(manifests)

    assert {pk: json.loads(c) for pk, c in contents.items()} == {
        m.pk: {"i": i} for i, m in enumerate(manifests)
    }
    # The cached ones are not read from storage, the others once each
    assert sorted(storage_reads) == sorted(m.file.name for m in manifests[2:])
    # ...and are cached now
    storage_reads.clear()
    read_contents(manifests)
    assert storage_reads == []


@pytest.mark.django_db
def test_read_contents_leaves_out_what_cannot_be_read(folder, file_cache, mocker):
    good = _derived(folder, "good.json", {"v": 1})
    gone = _derived(folder, "gone.json", {"v": 2})
    refused = _derived(folder, "refused.json", {"v": 3})
    empty = Manifest.objects.create(
        filename="empty.json", folder=folder, permissions=folder.permissions, kind="der"
    )
    default_storage.delete(gone.file.name)
    read = file_cache_module._read_from_storage

    def refuse(name):
        if name == refused.file.name:
            raise OSError("storage refuses")
        return read(name)

    mocker.patch.object(file_cache_module, "_read_from_storage", refuse)
    report = mocker.patch.object(file_cache_module, "report_missing_file")

    contents = read_contents([good, gone, refused, empty])

    assert contents == {good.pk: b'{"v": 1}'}
    report.assert_called_once_with(gone, gone.file.name)


@pytest.mark.django_db
def test_read_contents_works_without_a_cache(folder, settings):
    """The dummy cache keeps nothing: every read goes to storage."""
    settings.CACHES = {
        **settings.CACHES,
        "files": {"BACKEND": "django.core.cache.backends.dummy.DummyCache"},
    }
    settings.TOPOBANK_FILE_CACHE = "files"
    manifest = _derived(folder, "a.json", {"v": 1})
    assert read_contents([manifest]) == {manifest.pk: b'{"v": 1}'}
    assert manifest.read_content() == b'{"v": 1}'


@pytest.mark.django_db
def test_a_file_saved_for_a_manifest_is_cacheable(folder, file_cache):
    manifest = Manifest.objects.create(
        filename="a.json", folder=folder, permissions=folder.permissions, kind="der"
    )
    manifest.save_file(ContentFile(b'{"v": 1}'))
    assert is_cacheable(manifest)
    assert manifest.read_content() == b'{"v": 1}'
