"""How the application stores files (`Manifest.save_file`): every write under
a key of its own, the file it displaces deleted once committed, and a file
and its entry in the folder published together."""

import io
import json
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.admin.sites import site
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction

from topobank.files.models import Manifest, ManifestSet

PermissionSet = apps.get_model("authorization", "PermissionSet")


@pytest.fixture
def folder(db):
    return ManifestSet.objects.create(permissions=PermissionSet.objects.create())


@pytest.mark.django_db(transaction=True)
def test_a_failed_replacement_keeps_the_old_file(folder, mocker):
    """Outside a transaction, as in a worker: the new file is stored before the
    old one is touched, so when storing fails the old file stays."""
    folder.save_json("a.json", {"v": 1})
    old_name = Manifest.objects.get(folder=folder, filename="a.json").file.name
    # Whichever storage backend the tests run with (`__class__` of the lazy
    # `default_storage` is that of the backend)
    mocker.patch.object(
        default_storage.__class__, "_save", side_effect=OSError("storage is down")
    )
    with pytest.raises(OSError):
        folder.save_json("a.json", {"v": 2})
    mocker.stopall()
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    assert manifest.file.name == old_name
    assert default_storage.exists(old_name)


@pytest.mark.django_db(transaction=True)
def test_a_replacement_gets_a_key_of_its_own_and_deletes_the_old_file(folder):
    folder.save_json("a.json", {"v": 1})
    old_name = Manifest.objects.get(folder=folder, filename="a.json").file.name
    folder.save_json("a.json", {"v": 2})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    assert manifest.file.name != old_name
    assert not default_storage.exists(old_name)
    with default_storage.open(manifest.file.name) as fobj:
        assert json.load(fobj) == {"v": 2}


@pytest.mark.django_db(transaction=True)
def test_a_rolled_back_replacement_leaves_the_old_file(folder):
    """Storage is not transactional: the old file is deleted only after the
    replacement is committed, so the reference a rollback restores still has
    its file."""
    folder.save_json("a.json", {"v": 1})
    old_name = Manifest.objects.get(folder=folder, filename="a.json").file.name

    class Rollback(Exception):
        pass

    with pytest.raises(Rollback):
        with transaction.atomic():
            folder.save_json("a.json", {"v": 2})
            raise Rollback
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    assert manifest.file.name == old_name
    assert default_storage.exists(old_name)
    with default_storage.open(old_name) as fobj:
        assert json.load(fobj) == {"v": 1}


@pytest.mark.django_db
def test_admin_metadata_edit_keeps_a_file_replaced_meanwhile(folder, rf, admin_user):
    """A form loaded before a worker replaced the file does not bring the old
    file back when it saves only a note."""
    folder.save_json("a.json", {"v": 1})
    loaded = Manifest.objects.get(folder=folder, filename="a.json")
    folder.save_json("a.json", {"v": 2})
    replaced = Manifest.objects.get(pk=loaded.pk).file.name
    request = rf.get("/")
    request.user = admin_user
    loaded.note = "checked"
    site._registry[Manifest].save_model(
        request, loaded, SimpleNamespace(changed_data=["note"]), change=True
    )
    manifest = Manifest.objects.get(pk=loaded.pk)
    assert manifest.note == "checked"
    assert manifest.file.name == replaced


@pytest.fixture
def overwriting_storage(mocker):
    """Storage that overwrites a key that exists, as S3 does with
    `AWS_S3_FILE_OVERWRITE = True` (the S3 job of the tests runs so)."""
    default_storage.exists  # set up the lazy storage
    storage = default_storage._wrapped
    if hasattr(storage, "_allow_overwrite"):
        mocker.patch.object(storage, "_allow_overwrite", True)
    return storage


@pytest.mark.django_db(transaction=True)
def test_a_replacement_gets_a_key_of_its_own_on_storage_that_overwrites(
    folder, overwriting_storage
):
    folder.save_json("a.json", {"v": 1})
    old_name = Manifest.objects.get(folder=folder, filename="a.json").file.name
    folder.save_json("a.json", {"v": 2})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    assert manifest.file.name != old_name
    assert manifest.filename == "a.json"
    assert manifest.file.name.endswith("/a.json")
    assert not default_storage.exists(old_name)
    with default_storage.open(manifest.file.name) as fobj:
        assert json.load(fobj) == {"v": 2}


@pytest.mark.django_db(transaction=True)
def test_concurrent_replacements_use_keys_of_their_own(folder, overwriting_storage):
    """Two writers that loaded the manifest with the same file each store
    their own object; the last update wins."""
    folder.save_json("a.json", {"v": 1})
    first = Manifest.objects.get(folder=folder, filename="a.json")
    second = Manifest.objects.get(pk=first.pk)
    first.save_file(ContentFile(b'{"v": 2}'))
    second.save_file(ContentFile(b'{"v": 3}'))
    manifest = Manifest.objects.get(pk=first.pk)
    assert manifest.file.name not in (first.file.name, "")
    with default_storage.open(manifest.file.name) as fobj:
        assert json.load(fobj) == {"v": 3}
    # The first writer's object was displaced under the lock and deleted
    assert not default_storage.exists(first.file.name)


@pytest.mark.django_db(transaction=True)
def test_only_the_file_displaced_under_the_lock_is_deleted(folder, mocker):
    """A stale instance deletes the file the row has when it is replaced, not
    the one it was loaded with, which may be another writer's by now."""
    folder.save_json("a.json", {"v": 1})
    stale = Manifest.objects.get(folder=folder, filename="a.json")
    loaded_with = stale.file.name
    folder.save_json("a.json", {"v": 2})
    displaced = Manifest.objects.get(pk=stale.pk).file.name
    delete = mocker.patch("topobank.files.models._delete_from_storage")
    stale.save_file(ContentFile(b'{"v": 3}'))
    delete.assert_called_once_with({displaced})
    # Nor does the new file take the key that was freed, which the stale
    # instance still names
    assert Manifest.objects.get(pk=stale.pk).file.name != loaded_with


@pytest.mark.django_db(transaction=True)
def test_a_failed_first_write_leaves_no_entry_in_the_folder(folder, mocker):
    mocker.patch.object(
        default_storage.__class__, "_save", side_effect=OSError("storage is down")
    )
    with pytest.raises(OSError):
        folder.save_json("a.json", {"v": 1})
    mocker.stopall()
    assert not folder.exists("a.json")
    assert not Manifest.objects.filter(filename="a.json").exists()


@pytest.mark.django_db
def test_the_size_of_a_stream_that_cannot_tell_comes_from_storage(folder):
    class Unseekable(io.RawIOBase):
        def __init__(self, data):
            self._data = io.BytesIO(data)

        def readable(self):
            return True

        def readinto(self, buffer):
            chunk = self._data.read(len(buffer))
            buffer[: len(chunk)] = chunk
            return len(chunk)

    from django.core.files.base import File

    folder.save_file("a.bin", "der", File(Unseekable(b"0123456789")))
    assert Manifest.objects.get(folder=folder, filename="a.bin").size_bytes == 10


@pytest.mark.django_db
def test_the_size_of_text_is_counted_in_bytes(folder):
    folder.save_file("a.txt", "der", ContentFile("µm"))
    manifest = Manifest.objects.get(folder=folder, filename="a.txt")
    assert manifest.size_bytes == len("µm".encode("utf-8")) == 3


@pytest.mark.django_db(transaction=True)
def test_a_manifest_deleted_while_its_file_is_stored_fails_the_write(folder, mocker):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    stored = []
    save = default_storage.__class__.save

    def save_then_delete_the_row(storage, name, content, max_length=None):
        stored.append(save(storage, name, content, max_length=max_length))
        Manifest.objects.filter(pk=manifest.pk).delete()
        return stored[-1]

    mocker.patch.object(default_storage.__class__, "save", save_then_delete_the_row)
    with pytest.raises(Manifest.DoesNotExist):
        manifest.save_file(ContentFile(b'{"v": 2}'))
    mocker.stopall()
    # The object stored for it is not left behind
    assert stored and not default_storage.exists(stored[0])


def _admin_save(manifest, rf, admin_user, uploaded):
    request = rf.get("/")
    request.user = admin_user
    manifest.file = uploaded or None
    site._registry[Manifest].save_model(
        request, manifest,
        SimpleNamespace(changed_data=["file"], cleaned_data={"file": uploaded}),
        change=True,
    )


@pytest.mark.django_db(transaction=True)
def test_a_rolled_back_admin_replacement_leaves_the_old_file(
    folder, rf, admin_user, overwriting_storage
):
    """A replacement in the admin is stored under a key of its own, so that a
    rollback finds the old file under the old key."""
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    old_name = manifest.file.name
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            _admin_save(manifest, rf, admin_user, ContentFile(b'{"v": 2}', name="a.json"))
            raise RuntimeError("rolled back")
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.file.name == old_name
    assert json.loads(manifest.file.open("rb").read()) == {"v": 1}


@pytest.mark.django_db(transaction=True)
def test_an_admin_replacement_deletes_the_file_it_displaces(folder, rf, admin_user):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    old_name = manifest.file.name
    _admin_save(manifest, rf, admin_user, ContentFile(b'{"v": 2}', name="a.json"))
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.file.name != old_name
    assert json.loads(manifest.file.open("rb").read()) == {"v": 2}
    assert manifest.size_bytes == len(b'{"v": 2}')
    assert not default_storage.exists(old_name)


@pytest.mark.django_db
def test_clearing_the_file_in_the_admin_clears_its_size(folder, rf, admin_user):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    _admin_save(manifest, rf, admin_user, False)
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert not manifest.file
    assert manifest.size_bytes is None


@pytest.mark.django_db(transaction=True)
def test_a_first_write_from_a_stale_instance_does_not_reuse_the_plain_key(
    folder, overwriting_storage
):
    """Two writers that loaded the manifest without a file: the second sees
    the first one's file and takes a key of its own, so that its rollback
    cannot leave the first one's reference with its bytes."""
    Manifest.objects.create(
        filename="a.json", folder=folder, permissions=folder.permissions, kind="der"
    )
    first = Manifest.objects.get(folder=folder, filename="a.json")
    second = Manifest.objects.get(pk=first.pk)
    first.save_file(ContentFile(b'{"v": 1}'))
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            second.save_file(ContentFile(b'{"v": 2}'))
            assert second.file.name != first.file.name
            raise RuntimeError("rolled back")
    manifest = Manifest.objects.get(pk=first.pk)
    assert manifest.file.name == first.file.name
    assert json.loads(manifest.file.open("rb").read()) == {"v": 1}


@pytest.mark.django_db
def test_save_json_knows_the_size_without_asking_storage(folder, mocker):
    default_storage.exists  # set up the lazy storage
    mocker.patch.object(
        default_storage._wrapped, "size", side_effect=AssertionError("asked storage")
    )
    folder.save_json("a.json", {"unit": "µm"})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    assert manifest.size_bytes == len('{"unit": "\\u00b5m"}'.encode())


@pytest.mark.django_db(transaction=True)
def test_a_rolled_back_first_write_is_not_confirmed_as_an_upload(folder):
    """A manifest created ahead of an upload, whose first file the application
    stores and then rolls back: what it stored is not where `confirm_upload`
    looks for the upload, so the next read does not take it for one."""
    manifest = Manifest.objects.create(
        filename="a.json", folder=folder, permissions=folder.permissions, kind="der"
    )
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            manifest.save_file(ContentFile(b'{"v": 1}'))
            assert manifest.file.name != manifest.generate_storage_path()
            raise RuntimeError("rolled back")
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert not manifest.confirm_upload()
    assert not manifest.file


@pytest.mark.django_db
def test_the_application_leaves_the_plain_key_to_uploads(folder):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    assert manifest.file.name != manifest.generate_storage_path()
    assert manifest.file.name.endswith("/a.json")
    assert manifest.filename == "a.json"
