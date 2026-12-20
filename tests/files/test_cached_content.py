"""The copy of a file's content in the database (`Manifest.cached_content`)."""

import io
import json
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.admin.sites import site
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection, transaction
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


class _Unseekable:
    """A stream that cannot be rewound."""

    def __init__(self, data):
        self._data = data

    def read(self, n=-1):
        return self._data

    def seekable(self):
        return False

    def seek(self, *args):
        raise OSError("not seekable")


def test_content_for_db_does_not_read_what_cannot_be_rewound():
    assert content_for_db(_Unseekable(b"abc")) is None


def test_content_for_db_reads_at_most_one_byte_beyond_the_limit(settings):
    settings.TOPOBANK_MANIFEST_CACHED_CONTENT_MAX_BYTES = 4

    class Unsized(io.BytesIO):
        sizes = []

        def read(self, n=-1):
            self.sizes.append(n)
            return super().read(n)

    f = Unsized(b"0123456789")
    assert content_for_db(f) is None
    assert Unsized.sizes == [5]
    assert f.read() == b"0123456789"  # rewound for whoever stores it


@pytest.mark.django_db(transaction=True)
def test_a_failed_replacement_keeps_the_old_file_and_its_copy(folder, mocker):
    """Outside a transaction, as in a worker: the new file is stored before the
    old one is touched, so when storing fails the old file and its copy stay,
    and they agree."""
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    old_name = Manifest.objects.get(folder=folder, filename="a.json").file.name
    # Whichever storage backend the tests run with (`__class__` of the lazy
    # `default_storage` is that of the backend)
    mocker.patch.object(
        default_storage.__class__, "_save", side_effect=OSError("storage is down")
    )
    with pytest.raises(OSError):
        folder.save_json("a.json", {"v": 2}, cache_in_db=True)
    mocker.stopall()
    manifest = Manifest.with_content.get(folder=folder, filename="a.json")
    assert manifest.file.name == old_name
    assert default_storage.exists(old_name)
    assert manifest.cached_content == '{"v": 1}'


@pytest.mark.django_db(transaction=True)
def test_a_replacement_gets_a_key_of_its_own_and_deletes_the_old_file(folder):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    old_name = Manifest.objects.get(folder=folder, filename="a.json").file.name
    folder.save_json("a.json", {"v": 2}, cache_in_db=True)
    manifest = Manifest.with_content.get(folder=folder, filename="a.json")
    assert manifest.file.name != old_name
    assert not default_storage.exists(old_name)
    assert manifest.cached_content == '{"v": 2}'
    with default_storage.open(manifest.file.name) as fobj:
        assert json.load(fobj) == {"v": 2}


@pytest.mark.django_db(transaction=True)
def test_a_rolled_back_replacement_leaves_the_old_file_and_its_copy(folder):
    """Storage is not transactional: the old file is deleted only after the
    replacement is committed, so the reference a rollback restores still has
    its file, and the copy matches it."""
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    old_name = Manifest.objects.get(folder=folder, filename="a.json").file.name

    class Rollback(Exception):
        pass

    with pytest.raises(Rollback):
        with transaction.atomic():
            folder.save_json("a.json", {"v": 2}, cache_in_db=True)
            raise Rollback
    manifest = Manifest.with_content.get(folder=folder, filename="a.json")
    assert manifest.file.name == old_name
    assert default_storage.exists(old_name)
    assert manifest.cached_content == '{"v": 1}'
    with default_storage.open(old_name) as fobj:
        assert json.load(fobj) == {"v": 1}


@pytest.mark.django_db
def test_opening_for_writing_drops_the_copy(folder):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    manifest = folder.find_file("a.json")
    with manifest.open("wb") as f:
        f.write(b'{"v": 2}')
    assert Manifest.with_content.get(pk=manifest.pk).cached_content is None
    assert json.loads(Manifest.objects.get(pk=manifest.pk).read()) == {"v": 2}


@pytest.mark.django_db
def test_reads_continue_where_the_last_stopped(folder):
    folder.save_file("a.txt", "der", ContentFile(b"abc"), cache_in_db=True)
    manifest = folder.find_file("a.txt")
    assert manifest.read(1) == b"a"
    assert manifest.read(1) == b"b"
    assert manifest.read() == b"c"
    assert manifest.read(1) == b""
    # Opening starts from the beginning again
    manifest.open("rb")
    assert manifest.read() == b"abc"


@pytest.mark.django_db
def test_reading_from_a_folder_is_one_query(folder):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    with CaptureQueriesContext(connection) as queries:
        assert folder.read_json("a.json") == {"v": 1}
    assert len(queries) == 1


class _NoSeekable:
    """A stream that does not say whether it can be rewound, and cannot."""

    def __init__(self, data):
        self._data = data
        self.nb_reads = 0

    def read(self, n=-1):
        self.nb_reads += 1
        return self._data

    def seek(self, *args):
        raise io.UnsupportedOperation("seek")


def test_content_for_db_treats_a_failed_rewind_as_no_copy():
    f = _NoSeekable(b"abc")
    assert content_for_db(f) is None
    assert f.nb_reads == 0  # nothing consumed for whoever stores it


def test_content_for_db_reads_until_the_end(settings):
    settings.TOPOBANK_MANIFEST_CACHED_CONTENT_MAX_BYTES = 4

    class Short(io.BytesIO):
        """Returns at most two bytes per read, as a socket may."""

        def read(self, n=-1):
            return super().read(2 if n < 0 else min(n, 2))

    assert content_for_db(Short(b"abc")) == "abc"
    # A file beyond the limit is still recognized as one
    assert content_for_db(Short(b"0123456789")) is None


@pytest.mark.django_db
def test_text_mode_reads_as_storage_does(folder):
    content = b"a\r\nb\rc\n"
    folder.save_file("a.txt", "der", ContentFile(content), cache_in_db=True)
    manifest = folder.find_file("a.txt")
    with manifest.file.open("r") as f:
        from_storage = f.read()
    manifest = folder.find_file("a.txt")
    with manifest.open("r") as f:
        assert f.read() == from_storage == "a\nb\nc\n"


@pytest.mark.django_db
def test_reads_continue_on_a_text_stream(folder):
    folder.save_file("a.txt", "der", ContentFile(b"abc"), cache_in_db=True)
    manifest = folder.find_file("a.txt")
    f = manifest.open("r")
    assert f.read(1) == "a"
    assert manifest.read() == "bc"


@pytest.mark.django_db
def test_refreshing_drops_the_stream_on_a_replaced_copy(folder):
    folder.save_file("a.txt", "der", ContentFile(b"abc"), cache_in_db=True)
    manifest = folder.find_file("a.txt")
    assert manifest.read(1) == b"a"
    folder.save_file("a.txt", "der", ContentFile(b"xyz"), cache_in_db=True)
    manifest.refresh_from_db()
    assert manifest.read() == b"xyz"


@pytest.mark.django_db
def test_admin_does_not_edit_the_copy(folder, rf, admin_user):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    manifest = Manifest.with_content.get(folder=folder, filename="a.json")
    model_admin = site._registry[Manifest]
    request = rf.get("/")
    request.user = admin_user
    form_class = model_admin.get_form(request, manifest)
    assert "cached_content" not in form_class.base_fields
    # A file replaced in the admin has no copy
    uploaded = ContentFile(b'{"v": 2}', name="a.json")
    manifest.file = uploaded
    model_admin.save_model(
        request, manifest,
        SimpleNamespace(changed_data=["file"], cleaned_data={"file": uploaded}),
        change=True,
    )
    assert Manifest.with_content.get(pk=manifest.pk).cached_content is None


@pytest.mark.django_db
def test_deepcopy_takes_the_copy_from_the_file_it_stores(folder):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    manifest = folder.find_file("a.json")
    # A copy that is not (or no longer) that of the file in storage
    Manifest.objects.filter(pk=manifest.pk).update(cached_content='{"v": 0}')
    copy = manifest.deepcopy()
    copy = Manifest.with_content.get(pk=copy.pk)
    assert json.loads(copy.cached_content) == {"v": 1}


@pytest.mark.django_db
def test_admin_metadata_edit_keeps_a_file_replaced_meanwhile(folder, rf, admin_user):
    """A form loaded before a worker replaced the file does not bring the old
    file back when it saves only a note."""
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    loaded = Manifest.objects.get(folder=folder, filename="a.json")
    folder.save_json("a.json", {"v": 2}, cache_in_db=True)
    replaced = Manifest.objects.get(pk=loaded.pk).file.name
    request = rf.get("/")
    request.user = admin_user
    loaded.note = "checked"
    site._registry[Manifest].save_model(
        request, loaded, SimpleNamespace(changed_data=["note"]), change=True
    )
    manifest = Manifest.with_content.get(pk=loaded.pk)
    assert manifest.note == "checked"
    assert manifest.file.name == replaced
    assert manifest.cached_content == '{"v": 2}'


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
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    old_name = Manifest.objects.get(folder=folder, filename="a.json").file.name
    folder.save_json("a.json", {"v": 2}, cache_in_db=True)
    manifest = Manifest.with_content.get(folder=folder, filename="a.json")
    assert manifest.file.name != old_name
    assert manifest.filename == "a.json"
    assert manifest.file.name.endswith("/a.json")
    assert not default_storage.exists(old_name)
    with default_storage.open(manifest.file.name) as fobj:
        assert json.load(fobj) == {"v": 2}


@pytest.mark.django_db(transaction=True)
def test_concurrent_replacements_use_keys_of_their_own(folder, overwriting_storage):
    """Two writers that loaded the manifest with the same file each store
    their own object; the last update wins with a copy of its own bytes."""
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    first = Manifest.objects.get(folder=folder, filename="a.json")
    second = Manifest.objects.get(pk=first.pk)
    first.save_file(ContentFile(b'{"v": 2}'), cache_in_db=True)
    second.save_file(ContentFile(b'{"v": 3}'), cache_in_db=True)
    manifest = Manifest.with_content.get(pk=first.pk)
    assert manifest.file.name not in (first.file.name, "")
    assert manifest.cached_content == '{"v": 3}'
    with default_storage.open(manifest.file.name) as fobj:
        assert json.load(fobj) == {"v": 3}
    # The first writer's object was displaced under the lock and deleted
    assert not default_storage.exists(first.file.name)


@pytest.mark.django_db(transaction=True)
def test_only_the_file_displaced_under_the_lock_is_deleted(folder, mocker):
    """A stale instance deletes the file the row has when it is replaced, not
    the one it was loaded with, which may be another writer's by now."""
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    stale = Manifest.objects.get(folder=folder, filename="a.json")
    loaded_with = stale.file.name
    folder.save_json("a.json", {"v": 2}, cache_in_db=True)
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
    rollback finds the old file under the old key, with its copy."""
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    old_name = manifest.file.name
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            _admin_save(manifest, rf, admin_user, ContentFile(b'{"v": 2}', name="a.json"))
            raise RuntimeError("rolled back")
    manifest = Manifest.with_content.get(pk=manifest.pk)
    assert manifest.file.name == old_name
    assert json.loads(manifest.file.open("rb").read()) == {"v": 1}
    assert json.loads(manifest.cached_content) == {"v": 1}


@pytest.mark.django_db(transaction=True)
def test_an_admin_replacement_deletes_the_file_it_displaces(folder, rf, admin_user):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    old_name = manifest.file.name
    _admin_save(manifest, rf, admin_user, ContentFile(b'{"v": 2}', name="a.json"))
    manifest = Manifest.with_content.get(pk=manifest.pk)
    assert manifest.file.name != old_name
    assert json.loads(manifest.file.open("rb").read()) == {"v": 2}
    assert manifest.cached_content is None
    assert manifest.size_bytes == len(b'{"v": 2}')
    assert not default_storage.exists(old_name)


@pytest.mark.django_db
def test_clearing_the_file_in_the_admin_clears_the_copy(folder, rf, admin_user):
    folder.save_json("a.json", {"v": 1}, cache_in_db=True)
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    _admin_save(manifest, rf, admin_user, False)
    manifest = Manifest.with_content.get(pk=manifest.pk)
    assert not manifest.file
    assert manifest.cached_content is None
    assert manifest.size_bytes is None


@pytest.mark.django_db(transaction=True)
def test_a_first_write_from_a_stale_instance_does_not_reuse_the_plain_key(
    folder, overwriting_storage
):
    """Two writers that loaded the manifest without a file: the second sees
    the first one's file under the row lock and takes a key of its own, so
    that its rollback cannot leave the first one's copy with its bytes."""
    Manifest.objects.create(
        filename="a.json", folder=folder, permissions=folder.permissions, kind="der"
    )
    first = Manifest.objects.get(folder=folder, filename="a.json")
    second = Manifest.objects.get(pk=first.pk)
    first.save_file(ContentFile(b'{"v": 1}'), cache_in_db=True)
    with pytest.raises(RuntimeError):
        with transaction.atomic():
            second.save_file(ContentFile(b'{"v": 2}'), cache_in_db=True)
            assert second.file.name != first.file.name
            raise RuntimeError("rolled back")
    manifest = Manifest.with_content.get(pk=first.pk)
    assert manifest.file.name == first.file.name
    assert json.loads(manifest.file.open("rb").read()) == {"v": 1}
    assert json.loads(manifest.cached_content) == {"v": 1}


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
            manifest.save_file(ContentFile(b'{"v": 1}'), cache_in_db=True)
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
