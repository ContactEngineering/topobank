import pytest
from django.apps import apps
from django.core.files.storage import default_storage

from topobank.files.models import Manifest, ManifestSet
from topobank.files.utils import file_storage_path
from topobank.testing.factories import ManifestFactory

PermissionSet = apps.get_model('authorization', 'PermissionSet')


@pytest.mark.django_db
def test_direct_file_delete(django_capture_on_commit_callbacks):
    folder = ManifestSet.objects.create(permissions=PermissionSet.objects.create())
    folder.save_json("a.json", {"v": 1})
    manifest = folder.find_file("a.json")
    name = manifest.file.name
    assert default_storage.exists(name)
    # The file is deleted once the deletion is committed
    with django_capture_on_commit_callbacks(execute=True):
        manifest.delete()
    assert not default_storage.exists(name)


@pytest.mark.django_db
def test_file_delete_via_folder(django_capture_on_commit_callbacks):
    folder = ManifestSet.objects.create(permissions=PermissionSet.objects.create())
    folder.save_json("a.json", {"v": 1})
    folder.save_json("b.json", {"v": 2})
    names = [m.file.name for m in folder.files.all()]
    # A manifest without a file has nothing to delete
    Manifest.objects.create(permissions=folder.permissions, filename="c.txt", folder=folder)
    with django_capture_on_commit_callbacks(execute=True):
        folder.remove_files()
        folder.delete()
    assert Manifest.objects.count() == 0
    assert not any(default_storage.exists(name) for name in names)


@pytest.mark.django_db
def test_deleting_a_stale_instance_deletes_the_file_the_row_has(
    django_capture_on_commit_callbacks,
):
    """An instance loaded before its file was replaced deletes the file the
    row references when it is deleted, not the one it was loaded with, which
    the replacement deleted already: the replacement is not left behind."""
    folder = ManifestSet.objects.create(permissions=PermissionSet.objects.create())
    folder.save_json("a.json", {"v": 1})
    stale = folder.find_file("a.json")
    with django_capture_on_commit_callbacks(execute=True):
        folder.save_json("a.json", {"v": 2})
    replacement = folder.find_file("a.json").file.name
    assert replacement != stale.file.name
    with django_capture_on_commit_callbacks(execute=True):
        stale.delete()
    assert not default_storage.exists(replacement)
    assert not default_storage.exists(stale.file.name)


@pytest.mark.django_db
def test_deepcopy():
    manifest = ManifestFactory(permissions=PermissionSet.objects.create())
    assert manifest.exists()
    assert PermissionSet.objects.count() == 1

    manifest2 = manifest.deepcopy()
    assert PermissionSet.objects.count() == 1
    assert manifest2.exists()
    # Stored by the application, under a key of its own in the copy's
    # directory: the plain key is left to a direct upload
    plain = file_storage_path(manifest2, manifest2.filename)
    assert manifest2.file.name != plain
    assert manifest2.file.name.startswith(plain.rsplit("/", 1)[0] + "/")
    assert manifest2.file.name.endswith(f"/{manifest2.filename}")

    manifest.delete()
    assert PermissionSet.objects.count() == 1
    assert manifest2.exists()

    manifest3 = manifest2.deepcopy(manifest2.permissions)
    assert PermissionSet.objects.count() == 1
    assert manifest3.exists()


@pytest.mark.django_db
def test_register_stored_files_points_manifests_at_the_given_keys(mocker):
    size = mocker.patch("django.db.models.fields.files.FieldFile.size")
    folder = ManifestSet.objects.create(permissions=PermissionSet.objects.create())

    created = folder.register_stored_files(
        [
            {"filename": "model.nc", "key": "data-lake/workflows/wfr-1/model.nc", "size": 12},
            {"filename": "result.json", "key": "data-lake/workflows/wfr-1/result.json"},
        ],
        prefix="data-lake/workflows/wfr-1",
    )

    assert [m.filename for m in created] == ["model.nc", "result.json"]
    stored = {m.filename: m for m in folder.get_valid_files()}
    assert stored["model.nc"].file.name == "data-lake/workflows/wfr-1/model.nc"
    assert stored["model.nc"].size_bytes == 12
    assert stored["model.nc"].kind == "der"
    assert stored["model.nc"].permissions_id == folder.permissions_id
    assert stored["result.json"].size_bytes is None
    assert all(m.confirmed_at is not None for m in stored.values())
    # The caller vouches for the objects; storage is never asked
    assert size.call_count == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "key",
    [
        "data-lake/workflows/wfr-2/model.nc",  # another folder
        "../data-lake/workflows/wfr-1/model.nc",
        "/data-lake/workflows/wfr-1/model.nc",
        "data-lake/workflows/wfr-1/../wfr-1/model.nc",
        "data-lake\\workflows\\wfr-1\\model.nc",
        "",
        None,
    ],
)
def test_register_stored_files_refuses_a_key_outside_the_prefix(key):
    folder = ManifestSet.objects.create(permissions=PermissionSet.objects.create())

    with pytest.raises(ValueError, match="not a storage key"):
        folder.register_stored_files(
            [{"filename": "model.nc", "key": key}], prefix="data-lake/workflows/wfr-1"
        )
    assert folder.get_files().count() == 0


@pytest.mark.django_db
def test_an_empty_prefix_admits_no_key():
    folder = ManifestSet.objects.create(permissions=PermissionSet.objects.create())

    with pytest.raises(ValueError, match="not a storage key"):
        folder.register_stored_files([{"filename": "a.txt", "key": "anywhere/a.txt"}], prefix="")
    assert folder.get_files().count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "filename", ["", ".", "..", "../b.txt", "/b.txt", "a/./b.txt", "a\\b.txt", "x" * 256, None]
)
def test_register_stored_files_refuses_a_filename_that_is_not_a_relative_path(filename):
    folder = ManifestSet.objects.create(permissions=PermissionSet.objects.create())

    with pytest.raises(ValueError, match="not a valid file name"):
        folder.register_stored_files([{"filename": filename, "key": "p/a.txt"}], prefix="p")
    assert folder.get_files().count() == 0


@pytest.mark.parametrize(
    "key, expected",
    [("a/b.txt", True), (".", False), ("a/./b.txt", False), ("./a", False), ("", False)],
)
def test_is_storage_key(key, expected):
    from topobank.files.utils import is_storage_key

    assert is_storage_key(key) is expected


@pytest.mark.django_db
def test_register_stored_files_without_a_prefix_only_checks_the_key_shape():
    folder = ManifestSet.objects.create(permissions=PermissionSet.objects.create())

    folder.register_stored_files([{"filename": "a.txt", "key": "anywhere/a.txt"}])
    with pytest.raises(ValueError):
        folder.register_stored_files([{"filename": "b.txt", "key": "../b.txt"}])

    assert [m.filename for m in folder.get_files()] == ["a.txt"]


@pytest.mark.django_db
def test_register_stored_files_refuses_duplicate_filenames():
    folder = ManifestSet.objects.create(permissions=PermissionSet.objects.create())
    folder.register_stored_files([{"filename": "a.txt", "key": "p/a.txt"}], prefix="p")

    with pytest.raises(FileExistsError, match="a.txt"):
        folder.register_stored_files(
            [{"filename": "a.txt", "key": "p/a2.txt"}, {"filename": "b.txt", "key": "p/b.txt"}],
            prefix="p",
        )
    with pytest.raises(FileExistsError, match="c.txt"):
        folder.register_stored_files(
            [{"filename": "c.txt", "key": "p/c.txt"}, {"filename": "c.txt", "key": "p/c2.txt"}],
            prefix="p",
        )

    # Nothing of a refused batch is written
    assert [m.filename for m in folder.get_files()] == ["a.txt"]
