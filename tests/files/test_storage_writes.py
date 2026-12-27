"""How the application stores files (`Manifest.save_file`): every write under
a key of its own, the file it displaces deleted once committed, and a file
and its entry in the folder published together."""

import io
import json
import re
import threading
import time
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.contrib.admin.sites import site
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.utils import timezone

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
    with default_storage.open(manifest.file.name, "rb") as f:
        assert f.read() == "µm".encode("utf-8")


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


def test_the_admin_does_not_edit_what_is_written_with_the_file(rf, admin_user):
    """A form compares these with the row as it is on submit: editable, an edit
    of the note would write back those of a file replaced after it was shown."""
    request = rf.get("/")
    request.user = admin_user
    readonly = site._registry[Manifest].get_readonly_fields(request)
    assert {"confirmed_at", "size_bytes"} <= set(readonly)


@pytest.mark.django_db
def test_a_manifest_created_with_a_file_stores_it_under_a_key_of_its_own(folder):
    manifest = Manifest.objects.create(
        filename="a.txt",
        folder=folder,
        permissions=folder.permissions,
        kind="raw",
        file=ContentFile(b"abc", name="a.txt"),
    )
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.file.name != manifest.generate_storage_path()
    assert manifest.file.name.endswith("/a.txt")
    assert manifest.read() == b"abc"
    assert manifest.size_bytes == 3
    # Confirmed as the caller set it, not by storing the file
    assert manifest.confirmed_at is None


@pytest.mark.django_db(transaction=True)
def test_a_manifest_created_with_a_file_is_published_with_it(folder, mocker):
    mocker.patch.object(
        default_storage.__class__, "_save", side_effect=OSError("storage is down")
    )
    with pytest.raises(OSError):
        Manifest.objects.create(
            filename="a.txt",
            folder=folder,
            permissions=folder.permissions,
            kind="raw",
            file=ContentFile(b"abc", name="a.txt"),
        )
    assert not Manifest.objects.filter(filename="a.txt").exists()


@pytest.mark.django_db
def test_a_cleared_file_is_not_valid(folder):
    folder.save_json("a.json", {"v": 1})
    folder.save_json("b.json", {"v": 2})
    Manifest.objects.filter(folder=folder, filename="b.json").update(file="")
    Manifest.objects.create(
        filename="c.json", folder=folder, permissions=folder.permissions,
        confirmed_at=Manifest.objects.get(filename="a.json").confirmed_at,
    )
    assert [m.filename for m in folder.get_valid_files()] == ["a.json"]


def _slow_storage(mocker, started, release):
    """Storage whose writes signal `started` and wait for `release`."""
    save = default_storage.__class__._save

    def slow(storage, name, content):
        started.set()
        assert release.wait(timeout=30)
        return save(storage, name, content)

    mocker.patch.object(default_storage.__class__, "_save", slow)


def _in_thread(target):
    errors = []

    def run():
        try:
            target()
        except Exception as exc:  # pragma: no cover - surfaced by the tests
            errors.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def _wait_for_a_lock_wait(thread, timeout=10):
    """Wait until another connection waits for a lock."""
    deadline = time.monotonic() + timeout
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            # The activity is read once per transaction unless cleared
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND datname = current_database() AND pid <> pg_backend_pid()"
            )
            if cursor.fetchone()[0]:
                return
            assert thread.is_alive(), "the thread ended without waiting"
            time.sleep(0.05)
    raise AssertionError("no connection waits for a lock")


@pytest.mark.django_db(transaction=True)
def test_concurrent_first_writes_of_a_file_both_succeed(folder, mocker):
    """The second insert of the entry waits for the first write and then
    replaces its file, rather than failing on the unique folder and name."""
    started, release = threading.Event(), threading.Event()
    _slow_storage(mocker, started, release)
    first, first_errors = _in_thread(lambda: folder.save_json("a.json", {"v": 1}))
    assert started.wait(timeout=30)
    second, second_errors = _in_thread(lambda: folder.save_json("a.json", {"v": 2}))
    # The second waits for the first's entry, which its insert collides with
    _wait_for_a_lock_wait(second)
    release.set()
    first.join(timeout=30)
    second.join(timeout=30)
    assert not first_errors and not second_errors, first_errors + second_errors
    (manifest,) = Manifest.objects.filter(folder=folder, filename="a.json")
    assert json.loads(manifest.read()) in ({"v": 1}, {"v": 2})


@pytest.mark.django_db(transaction=True)
def test_a_replacement_holds_no_lock_while_it_uploads(folder, mocker):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    started, release = threading.Event(), threading.Event()
    _slow_storage(mocker, started, release)
    thread, errors = _in_thread(lambda: folder.save_json("a.json", {"v": 2}))
    try:
        assert started.wait(timeout=30)
        with transaction.atomic():
            try:
                Manifest.objects.select_for_update(nowait=True).get(pk=manifest.pk)
            except DatabaseError:
                pytest.fail("the manifest is locked while its file is uploaded")
    finally:
        release.set()
        thread.join(timeout=30)
    assert not errors, errors
    assert json.loads(Manifest.objects.get(pk=manifest.pk).read()) == {"v": 2}


@pytest.mark.django_db(transaction=True)
def test_a_failed_size_lookup_removes_what_was_stored(folder, mocker):
    """The size of a stream that cannot tell is asked from storage once the
    file is stored: should that fail, the object is removed again, and the
    instance keeps the file it had."""
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    old_name = manifest.file.name
    stored = []
    save = default_storage.__class__._save

    def recording(storage, name, content):
        stored.append(save(storage, name, content))
        return stored[-1]

    mocker.patch.object(default_storage.__class__, "_save", recording)
    mocker.patch.object(
        default_storage.__class__, "size", side_effect=OSError("HEAD timed out")
    )

    class Unsized(io.RawIOBase):
        def __init__(self, data):
            self._data = io.BytesIO(data)

        def readable(self):
            return True

        def readinto(self, buffer):
            chunk = self._data.read(len(buffer))
            buffer[: len(chunk)] = chunk
            return len(chunk)

    from django.core.files.base import File

    with pytest.raises(OSError):
        manifest.save_file(File(Unsized(b"new")))
    mocker.stopall()
    assert stored and not default_storage.exists(stored[0])
    assert manifest.file.name == old_name
    assert Manifest.objects.get(pk=manifest.pk).file.name == old_name


@pytest.mark.django_db(transaction=True)
def test_a_file_assigned_to_a_manifest_is_stored_under_a_key_of_its_own(folder):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    old_name = manifest.file.name
    manifest.file = ContentFile(b'{"v": 2}', name="a.json")
    manifest.save()
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.file.name not in (old_name, manifest.generate_storage_path())
    assert manifest.read() == b'{"v": 2}'
    assert manifest.size_bytes == len(b'{"v": 2}')
    assert not default_storage.exists(old_name)


@pytest.mark.django_db
def test_a_manifest_inserted_with_its_id_stores_its_file_under_a_key_of_its_own(
    folder,
):
    manifest = Manifest(
        id=987654,
        filename="a.txt",
        folder=folder,
        permissions=folder.permissions,
        kind="raw",
        file=ContentFile(b"abc", name="a.txt"),
    )
    manifest.save()
    manifest = Manifest.objects.get(pk=987654)
    assert manifest.file.name != manifest.generate_storage_path()
    assert manifest.read() == b"abc"


@pytest.mark.django_db(transaction=True)
def test_an_object_whose_commit_may_have_gone_through_is_kept(folder, mocker):
    """When the connection is lost before the commit is acknowledged, the row
    may reference the new object, which therefore stays in storage."""
    from django.db import OperationalError

    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    commit = connection.commit

    def commit_and_lose_the_connection():
        commit()
        raise OperationalError("connection lost")

    mocker.patch.object(connection, "commit", side_effect=commit_and_lose_the_connection)
    with pytest.raises(OperationalError):
        manifest.save_file(ContentFile(b'{"v": 2}'))
    mocker.stopall()
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.read() == b'{"v": 2}'


@pytest.mark.django_db
def test_a_manifest_added_in_the_admin_with_a_file_is_valid(folder, rf, admin_user):
    request = rf.post("/")
    request.user = admin_user
    manifest = Manifest(
        filename="a.txt",
        folder=folder,
        permissions=folder.permissions,
        kind="att",
        file=ContentFile(b"abc", name="a.txt"),
    )
    site._registry[Manifest].save_model(
        request, manifest, SimpleNamespace(changed_data=["file"]), change=False
    )
    assert [m.filename for m in folder.get_valid_files()] == ["a.txt"]


class _Pipe(io.RawIOBase):
    """A readable stream that cannot seek."""

    def __init__(self, data):
        self._data = io.BytesIO(data)

    def readable(self):
        return True

    def readinto(self, buffer):
        return self._data.readinto(buffer)


@pytest.mark.django_db
def test_text_that_cannot_rewind_is_stored(folder):
    from django.core.files.base import File

    stream = io.TextIOWrapper(
        io.BufferedReader(_Pipe("µm".encode("utf-8"))), encoding="utf-8"
    )
    assert not stream.seekable()
    folder.save_file("a.txt", "der", File(stream))
    manifest = Manifest.objects.get(folder=folder, filename="a.txt")
    assert manifest.read() == "µm".encode("utf-8")
    assert manifest.size_bytes == 3


@pytest.mark.django_db
def test_a_new_manifest_stores_its_file_under_the_name_of_the_file(folder):
    """The importer names the manifest after the measurement: a display name,
    which need not be one storage takes."""
    from django.core.files.base import File

    manifest = Manifest.objects.create(
        filename="Sample 1/",
        folder=folder,
        permissions=folder.permissions,
        kind="raw",
        file=File(io.BytesIO(b"abc"), name="data/measurement.txt"),
    )
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.filename == "Sample 1/"
    assert manifest.file.name.endswith("/measurement.txt")
    assert manifest.read() == b"abc"


@pytest.mark.django_db
def test_a_failed_first_save_leaves_the_instance_as_it_was(folder, mocker):
    manifest = Manifest(
        filename="a.txt",
        folder=folder,
        permissions=folder.permissions,
        kind="raw",
        file=ContentFile(b"abc", name="a.txt"),
    )
    save = mocker.patch.object(
        default_storage.__class__, "_save", side_effect=OSError("storage is down")
    )
    with pytest.raises(OSError):
        manifest.save()
    assert manifest.pk is None
    assert manifest._state.adding
    assert not manifest.file._committed
    mocker.stop(save)
    manifest.save()
    assert Manifest.objects.get(pk=manifest.pk).read() == b"abc"


def _holds_no_lock_while_it_uploads(manifest, mocker, write):
    started, release = threading.Event(), threading.Event()
    _slow_storage(mocker, started, release)
    thread, errors = _in_thread(write)
    try:
        assert started.wait(timeout=30)
        with transaction.atomic():
            try:
                Manifest.objects.select_for_update(nowait=True).get(pk=manifest.pk)
            except DatabaseError:
                pytest.fail("the manifest is locked while its file is uploaded")
    finally:
        release.set()
        thread.join(timeout=30)
    assert not errors, errors


@pytest.mark.django_db(transaction=True)
def test_saving_an_assigned_file_holds_no_lock_while_it_uploads(folder, mocker):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")

    def write():
        writer = Manifest.objects.get(pk=manifest.pk)
        writer.note = "replaced"
        writer.file = ContentFile(b'{"v": 2}', name="a.json")
        writer.save()

    _holds_no_lock_while_it_uploads(manifest, mocker, write)
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert json.loads(manifest.read()) == {"v": 2}
    assert manifest.note == "replaced"


@pytest.mark.django_db(transaction=True)
def test_an_admin_replacement_holds_no_lock_while_it_uploads(
    folder, mocker, rf, admin_user
):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")

    def write():
        request = rf.post("/")
        request.user = admin_user
        writer = Manifest.objects.get(pk=manifest.pk)
        writer.note = "replaced"
        uploaded = ContentFile(b'{"v": 2}', name="a.json")
        site._registry[Manifest].save_model(
            request,
            writer,
            SimpleNamespace(
                changed_data=["file", "note"], cleaned_data={"file": uploaded}
            ),
            change=True,
        )

    _holds_no_lock_while_it_uploads(manifest, mocker, write)
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert json.loads(manifest.read()) == {"v": 2}
    assert manifest.note == "replaced"


def _manifest_named_for_display(folder):
    from django.core.files.base import File

    return Manifest.objects.create(
        filename="Sample 1/",
        folder=folder,
        permissions=folder.permissions,
        kind="raw",
        file=File(io.BytesIO(b"abc"), name="measurement.txt"),
    )


@pytest.mark.django_db(transaction=True)
def test_a_file_assigned_to_a_manifest_is_stored_under_its_own_name(folder):
    manifest = _manifest_named_for_display(folder)
    manifest.file = ContentFile(b"def", name="data/other.txt")
    manifest.save()
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.filename == "Sample 1/"
    assert manifest.file.name.endswith("/other.txt")
    assert manifest.read() == b"def"


@pytest.mark.django_db(transaction=True)
def test_an_admin_replacement_is_stored_under_the_name_of_the_upload(
    folder, rf, admin_user
):
    manifest = _manifest_named_for_display(folder)
    _admin_save(manifest, rf, admin_user, ContentFile(b"def", name="other.txt"))
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.filename == "Sample 1/"
    assert manifest.file.name.endswith("/other.txt")
    assert manifest.read() == b"def"


@pytest.mark.django_db
def test_a_stale_instance_does_not_undo_a_confirmation(folder):
    manifest = Manifest.objects.create(
        filename="a.txt", folder=folder, permissions=folder.permissions, kind="raw"
    )
    stale = Manifest.objects.get(pk=manifest.pk)
    assert stale.confirmed_at is None
    Manifest.objects.filter(pk=manifest.pk).update(confirmed_at=timezone.now())
    stale.file = ContentFile(b"abc", name="a.txt")
    stale.save(update_fields=["file"])
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.confirmed_at is not None
    assert manifest.read() == b"abc"


@pytest.mark.django_db(transaction=True)
def test_force_insert_of_a_manifest_that_exists_fails_and_keeps_its_file(folder):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    old_name = manifest.file.name
    stored = set(default_storage.listdir(folder_path := _directory(old_name))[0])
    manifest.file = ContentFile(b'{"v": 2}', name="a.json")
    with pytest.raises(IntegrityError):
        manifest.save(force_insert=True)
    assert not manifest._state.adding
    assert not manifest.file._committed
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.file.name == old_name
    assert manifest.read() == b'{"v": 1}'
    # Nothing is left behind of what was not inserted
    assert set(default_storage.listdir(folder_path)[0]) == stored


def _directory(name):
    """The directory of the directory a file with a key of its own is in."""
    return name.rsplit("/", 2)[0]


@pytest.mark.django_db(transaction=True)
def test_a_new_instance_with_the_id_of_a_manifest_replaces_its_file(folder):
    folder.save_json("a.json", {"v": 1})
    existing = Manifest.objects.get(folder=folder, filename="a.json")
    old_name = existing.file.name
    manifest = Manifest(
        id=existing.pk,
        filename="b.json",
        folder=folder,
        permissions=folder.permissions,
        kind="raw",
        created_at=existing.created_at,
        file=ContentFile(b'{"v": 2}', name="b.json"),
    )
    manifest.save()
    assert not manifest._state.adding
    assert Manifest.objects.filter(folder=folder).count() == 1
    manifest = Manifest.objects.get(pk=existing.pk)
    assert manifest.filename == "b.json"
    assert manifest.file.name != old_name
    assert manifest.read() == b'{"v": 2}'
    # The file it had is deleted, not left behind without a reference
    assert not default_storage.exists(old_name)


@pytest.mark.django_db
def test_a_foreign_key_named_by_its_column_is_written_with_the_file(folder):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    permissions = PermissionSet.objects.create()
    manifest.permissions_id = permissions.pk
    manifest.file = ContentFile(b'{"v": 2}', name="a.json")
    manifest.save(update_fields=["file", "permissions_id"])
    manifest = Manifest.objects.get(pk=manifest.pk)
    assert manifest.permissions_id == permissions.pk
    assert manifest.read() == b'{"v": 2}'


def _waits_without_holding(delete, held, free):
    """`delete`, run on another connection while this one holds the row
    `held`, waits for it without holding the row `free`."""
    with transaction.atomic():
        held.__class__._base_manager.select_for_update().get(pk=held.pk)
        thread, errors = _in_thread(delete)
        try:
            _wait_for_a_lock_wait(thread)
            try:
                free.__class__._base_manager.select_for_update(nowait=True).get(
                    pk=free.pk
                )
            except DatabaseError:
                pytest.fail(f"{free!r} is held while waiting for {held!r}")
        finally:
            # Ends the wait of the thread, also when the test fails
            transaction.set_rollback(True)
    thread.join(timeout=30)
    assert not errors, errors


@pytest.fixture
def archive(folder):
    """A ZIP container and the manifest of its archive."""
    from topobank.manager.zip_model import ZipContainer

    folder.save_json("a.zip", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.zip")
    container = ZipContainer.objects.create(
        permissions=PermissionSet.objects.create(), manifest=manifest
    )
    Manifest.objects.filter(pk=manifest.pk).update(permissions=container.permissions)
    return container, manifest


@pytest.mark.django_db(transaction=True)
def test_deleting_a_container_takes_its_archive_before_the_container(archive):
    """As deleting the archive does, which then clears the container's
    reference: the two wait for each other in turn, and cannot deadlock."""
    container, manifest = archive
    _waits_without_holding(
        lambda: container.__class__.objects.get(pk=container.pk).delete(),
        held=manifest,
        free=container,
    )
    assert not Manifest.objects.filter(pk=manifest.pk).exists()
    assert not container.__class__.objects.filter(pk=container.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_deleting_an_archive_takes_it_before_its_container(archive):
    container, manifest = archive
    with transaction.atomic():
        Manifest.objects.get(pk=manifest.pk).delete()
        # What is locked now is what a deletion holds as it clears the reference
        thread, errors = _in_thread(
            lambda: container.__class__.objects.get(pk=container.pk).delete()
        )
        _wait_for_a_lock_wait(thread)
    thread.join(timeout=30)
    assert not errors, errors
    assert not container.__class__.objects.filter(pk=container.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_deleting_a_data_file_takes_it_before_its_measurement():
    """The order in which confirming its upload takes them, which updates
    the manifest and then starts the processing of the measurement."""
    from topobank.testing.factories import Topography1DFactory

    topography = Topography1DFactory()
    manifest = topography.datafile
    _waits_without_holding(
        lambda: Manifest.objects.get(pk=manifest.pk).delete(),
        held=manifest,
        free=topography,
    )
    assert not Manifest.objects.filter(pk=manifest.pk).exists()
    assert topography.__class__.objects.get(pk=topography.pk).datafile_id is None


@pytest.mark.django_db
def test_a_save_that_leaves_the_file_deferred_does_not_load_it(folder):
    folder.save_json("a.json", {"v": 1})
    pk = Manifest.objects.get(folder=folder, filename="a.json").pk
    manifest = Manifest.objects.only("note").get(pk=pk)
    manifest.note = "edited"
    manifest.save()
    assert "file" in manifest.get_deferred_fields()
    assert Manifest.objects.get(pk=pk).note == "edited"


@pytest.mark.django_db
def test_a_file_saved_on_a_partly_loaded_manifest_writes_what_is_loaded(folder):
    folder.save_json("a.json", {"v": 1})
    pk = Manifest.objects.get(folder=folder, filename="a.json").pk
    manifest = Manifest.objects.only("filename", "file").get(pk=pk)
    # Changed since it was loaded, in a column it did not load
    permissions = PermissionSet.objects.create()
    Manifest.objects.filter(pk=pk).update(permissions=permissions, note="kept")
    manifest.file = ContentFile(b'{"v": 2}', name="a.json")
    manifest.save()
    manifest = Manifest.objects.get(pk=pk)
    assert manifest.permissions_id == permissions.pk
    assert manifest.note == "kept"
    assert manifest.read() == b'{"v": 2}'


def _stores_nothing(mocker):
    return mocker.patch.object(
        default_storage.__class__, "_save", side_effect=AssertionError("stored")
    )


@pytest.mark.django_db
def test_an_unsaved_related_object_fails_the_save_before_the_file_is_stored(
    folder, mocker
):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    manifest.permissions = PermissionSet()
    manifest.file = ContentFile(b'{"v": 2}', name="a.json")
    _stores_nothing(mocker)
    with pytest.raises(ValueError, match="unsaved related object"):
        manifest.save()
    assert Manifest.objects.get(pk=manifest.pk).permissions_id == folder.permissions.pk


@pytest.mark.django_db
def test_an_unknown_update_field_fails_the_save_before_the_file_is_stored(
    folder, mocker
):
    folder.save_json("a.json", {"v": 1})
    manifest = Manifest.objects.get(folder=folder, filename="a.json")
    old_name = manifest.file.name
    manifest.file = ContentFile(b'{"v": 2}', name="a.json")
    _stores_nothing(mocker)
    with pytest.raises(ValueError, match="notes"):
        manifest.save(update_fields=["file", "notes"])
    assert Manifest.objects.get(pk=manifest.pk).file.name == old_name


@pytest.mark.django_db
def test_update_fields_with_a_file_never_insert(folder, mocker):
    def new(**kwargs):
        return Manifest(
            filename="a.txt", folder=folder, permissions=folder.permissions,
            kind="raw", file=ContentFile(b"abc", name="a.txt"), **kwargs,
        )

    _stores_nothing(mocker)
    with pytest.raises(ValueError, match="no primary key"):
        new().save(update_fields=["file"])
    with pytest.raises(DatabaseError, match="did not affect any rows"):
        new(id=987654).save(update_fields=["file"])
    with pytest.raises(ValueError, match="both insert and updating"):
        new().save(force_insert=True, update_fields=["file"])
    assert not Manifest.objects.filter(folder=folder).exists()


@pytest.mark.django_db(transaction=True)
def test_the_custodian_keeps_an_upload_confirmed_after_its_sweep(folder, mocker):
    """The sweep found no file, and the upload is confirmed before the
    custodian deletes the manifest: it stays, and so does its file."""
    from topobank.manager import custodian

    manifest = Manifest.objects.create(
        filename="a.txt", folder=folder, permissions=folder.permissions, kind="raw"
    )
    mocker.patch.object(
        custodian,
        "sweep_unconfirmed_uploads",
        return_value=SimpleNamespace(confirmed=[], missing=[manifest]),
    )
    name = default_storage.save(manifest.generate_storage_path(), ContentFile(b"abc"))
    with transaction.atomic():
        # The confirmation, not committed yet
        Manifest.objects.filter(pk=manifest.pk).update(
            file=name, confirmed_at=timezone.now(), size_bytes=3
        )
        thread, errors = _in_thread(custodian.periodic_cleanup)
        _wait_for_a_lock_wait(thread)
    thread.join(timeout=30)
    assert not errors, errors
    assert Manifest.objects.get(pk=manifest.pk).read() == b"abc"


@pytest.mark.django_db
def test_the_custodian_locks_the_archives_before_it_deletes_the_containers(folder):
    from django.conf import settings
    from django.test.utils import CaptureQueriesContext

    from topobank.manager.custodian import periodic_cleanup
    from topobank.manager.zip_model import ZipContainer

    for filename in ("a.zip", "b.zip"):
        folder.save_json(filename, {"v": 1})
        ZipContainer.objects.create(
            permissions=PermissionSet.objects.create(),
            manifest=Manifest.objects.get(folder=folder, filename=filename),
        )
    archives = set(ZipContainer.objects.values_list("manifest_id", flat=True))
    ZipContainer.objects.update(
        updated_at=timezone.now() - 2 * settings.TOPOBANK_TEMPORARY_DELAY
    )
    with CaptureQueriesContext(connection) as queries:
        periodic_cleanup()
    assert not ZipContainer.objects.exists()
    sql = [query["sql"] for query in queries.captured_queries]
    table = Manifest._meta.db_table
    # One query locks the archives of all containers, in the order of their ids
    lock = next(
        i for i, q in enumerate(sql)
        if f'FROM "{table}"' in q and "FOR UPDATE" in q and "ORDER BY" in q
    )
    locked = re.search(r'"id" IN \(([\d, ]+)\)', sql[lock]).group(1)
    assert {int(pk) for pk in locked.split(",")} == archives
    assert lock < next(
        i for i, q in enumerate(sql)
        if q.startswith(f'DELETE FROM "{ZipContainer._meta.db_table}"')
    )


def _exported_twice(container_model, folder, filename):
    """A container of `container_model` that was exported twice, and its
    archives: the earlier one, which only its permission set refers to, and the
    one it references."""
    container = container_model.objects.create(
        permissions=PermissionSet.objects.create()
    )
    archives = []
    for version in ("old", "new"):
        name = f"{version}-{filename}"
        folder.save_json(name, {"v": 1})
        Manifest.objects.filter(folder=folder, filename=name).update(
            folder=None, permissions=container.permissions
        )
        archives.append(Manifest.objects.get(permissions=container.permissions, filename=name))
    container_model.objects.filter(pk=container.pk).update(manifest=archives[-1])
    return container, *archives


def _container_models():
    from topobank.analysis import custodian as analysis_custodian
    from topobank.analysis.zip_model import ResultZipContainer
    from topobank.manager import custodian as manager_custodian
    from topobank.manager.zip_model import ZipContainer

    return {
        "datasets": (ZipContainer, manager_custodian),
        "results": (ResultZipContainer, analysis_custodian),
    }


@pytest.mark.parametrize("kind", ["datasets", "results"])
@pytest.mark.django_db(transaction=True)
def test_deleting_a_container_takes_all_its_archives_in_order(folder, kind):
    """The archive of an earlier export is deleted with the permission set:
    it is locked with the current one, in the order of their ids."""
    model, _ = _container_models()[kind]
    container, old, new = _exported_twice(model, folder, "a.zip")
    assert old.pk < new.pk
    _waits_without_holding(
        lambda: model.objects.get(pk=container.pk).delete(), held=old, free=new
    )
    assert not Manifest.objects.filter(pk__in=[old.pk, new.pk]).exists()
    assert not model.objects.filter(pk=container.pk).exists()


@pytest.mark.parametrize("kind", ["datasets", "results"])
@pytest.mark.django_db(transaction=True)
def test_the_custodian_takes_the_archives_of_all_containers_in_order(folder, kind):
    """Containers whose ids sort differently from those of their archives."""
    from django.conf import settings

    model, custodian = _container_models()[kind]
    first, first_old, first_new = _exported_twice(model, folder, "a.zip")
    second, second_old, second_new = _exported_twice(model, folder, "b.zip")
    # Swapped, so that the container deleted first has the later archives
    for container, old, new in (
        (first, second_old, second_new), (second, first_old, first_new)
    ):
        Manifest.objects.filter(pk__in=[old.pk, new.pk]).update(
            permissions=container.permissions
        )
        model.objects.filter(pk=container.pk).update(manifest=new)
    model.objects.update(updated_at=timezone.now() - 2 * settings.TOPOBANK_TEMPORARY_DELAY)
    others = [first_new, second_old, second_new]
    assert first_old.pk < min(manifest.pk for manifest in others)
    _waits_without_holding(
        custodian.periodic_cleanup, held=first_old, free=second_new
    )
    assert not model.objects.exists()
    assert not Manifest.objects.filter(
        pk__in=[first_old.pk, *(manifest.pk for manifest in others)]
    ).exists()
