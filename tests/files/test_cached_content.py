"""The copy of a file's content in the database (`Manifest.cached_content`)."""

import json

import pytest
from django.apps import apps
from django.core.files.base import ContentFile
from django.db import connection
from django.test.utils import CaptureQueriesContext

from topobank.files.models import Manifest, ManifestSet, content_for_db

PermissionSet = apps.get_model("authorization", "PermissionSet")


@pytest.fixture
def folder(db):
    return ManifestSet.objects.create(permissions=PermissionSet.objects.create())


def _storage_content(manifest):
    with manifest.file.open(mode="rb") as f:
        return f.read()


@pytest.mark.django_db
def test_no_copy_unless_asked(folder):
    folder.save_json("a.json", {"x": [1, 2]})
    manifest = Manifest.with_content.get(folder=folder, filename="a.json")
    assert manifest.cached_content is None
    assert json.loads(manifest.read()) == {"x": [1, 2]}


@pytest.mark.django_db
def test_copy_when_asked(folder):
    folder.save_json("a.json", {"x": [1, 2]}, cache_in_db=True)
    manifest = Manifest.with_content.get(folder=folder, filename="a.json")
    # The copy is byte for byte the file in storage
    assert manifest.cached_content.encode("utf-8") == _storage_content(manifest)


@pytest.mark.django_db
def test_read_uses_copy(folder, mocker):
    folder.save_json("a.json", {"x": [1, 2]}, cache_in_db=True)
    storage_open = mocker.patch("django.db.models.fields.files.FieldFile.open")
    storage_read = mocker.patch("django.db.models.fields.files.FieldFile.read")
    assert folder.read_json("a.json") == {"x": [1, 2]}
    manifest = folder.find_file("a.json")
    assert json.loads(manifest.read()) == {"x": [1, 2]}
    with manifest.open("rb") as f:
        assert json.loads(f.read()) == {"x": [1, 2]}
    with manifest.open("r") as f:
        assert json.load(f) == {"x": [1, 2]}
    storage_open.assert_not_called()
    storage_read.assert_not_called()


@pytest.mark.django_db
def test_default_manager_defers_copy(folder):
    folder.save_json("a.json", {"x": [1, 2]}, cache_in_db=True)
    manifest = folder.find_file("a.json")
    assert "cached_content" in manifest.get_deferred_fields()
    assert "cached_content" in folder.files.get().get_deferred_fields()
    assert "cached_content" in Manifest.objects.get().get_deferred_fields()
    assert "cached_content" not in Manifest.with_content.get().get_deferred_fields()
    # Loaded on first access
    with CaptureQueriesContext(connection) as queries:
        assert manifest.cached_content is not None
    assert len(queries) == 1


@pytest.mark.django_db
def test_replacing_without_copy_clears_it(folder):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    folder.save_json("a.json", {"v": 2})
    manifest = Manifest.with_content.get(folder=folder, filename="a.json")
    assert manifest.cached_content is None
    assert json.loads(manifest.read()) == {"v": 2}


@pytest.mark.django_db
def test_replacing_with_copy_replaces_it(folder):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    folder.save_json("a.json", {"v": 2}, cache_in_db=True)
    manifest = Manifest.with_content.get(folder=folder, filename="a.json")
    assert json.loads(manifest.cached_content) == {"v": 2}


@pytest.mark.django_db
def test_manifest_save_file(folder):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    manifest = folder.find_file("a.json")
    manifest.save_file(ContentFile(b'{"v": 3}'), cache_in_db=True)
    manifest = Manifest.with_content.get(pk=manifest.pk)
    assert manifest.cached_content == '{"v": 3}'
    manifest.save_file(ContentFile(b'{"v": 4}'))
    manifest = Manifest.with_content.get(pk=manifest.pk)
    assert manifest.cached_content is None
    assert manifest.read() == b'{"v": 4}'


@pytest.mark.django_db
def test_too_large_is_not_copied(folder, settings):
    settings.TOPOBANK_MANIFEST_CACHED_CONTENT_MAX_BYTES = 10
    folder.save_json("a.json", {"x": list(range(100))}, cache_in_db=True)
    manifest = Manifest.with_content.get(folder=folder, filename="a.json")
    assert manifest.cached_content is None
    assert json.loads(manifest.read()) == {"x": list(range(100))}


def test_content_for_db():
    assert content_for_db(b"abc") == "abc"
    assert content_for_db("äbc") == "äbc"
    assert content_for_db(b"\xff\xfe") is None  # not UTF-8
    assert content_for_db(b"a\x00b") is None  # PostgreSQL text has no NUL
    f = ContentFile(b"abc")
    f.read(1)
    assert content_for_db(f) == "abc"
    assert f.read() == b"abc"  # rewound for whoever stores it


@pytest.mark.django_db
def test_deepcopy_keeps_copy(folder):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    folder.save_json("b.json", {"v": 2})
    copy = folder.deepcopy()
    a = Manifest.with_content.get(folder=copy, filename="a.json")
    b = Manifest.with_content.get(folder=copy, filename="b.json")
    assert json.loads(a.cached_content) == {"v": 1}
    assert b.cached_content is None
    assert json.loads(b.read()) == {"v": 2}
