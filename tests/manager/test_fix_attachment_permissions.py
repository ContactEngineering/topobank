"""
Tests for the fix_attachment_permissions command (topobank#1414).

The broken states are built the way the old deepcopy code left them: a
published (copied) dataset whose attachment folder still carries the private
original's permission set, either as a copy of the folder (Surface) or as the
very same folder (Topography).
"""

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command

from topobank.files.models import Manifest, ManifestSet
from topobank.manager.management.commands import fix_attachment_permissions as cmd
from topobank.manager.models import Surface, Topography
from topobank.testing.factories import SurfaceFactory, Topography2DFactory


def _attach(obj, filename="notes.txt", content=b"Some notes"):
    obj.attachments.save_file(filename, "att", ContentFile(content))


def _visible_folder_ids(user):
    return set(ManifestSet.objects.for_user(user, "view").values_list("id", flat=True))


def _run(*args):
    call_command("fix_attachment_permissions", *args)


@pytest.fixture
def original(user_alice):
    """Alice's private surface with an attachment."""
    surface = SurfaceFactory(created_by=user_alice)
    _attach(surface)
    return surface


@pytest.fixture
def published(user_bob):
    """Stands in for the published copy; bob may see it, as may the public."""
    return SurfaceFactory(created_by=user_bob)


@pytest.fixture
def surface_with_foreign_permissions(original, published):
    # What Surface.deepcopy did before 9b7acdd9: copy the folder, keeping the
    # original's permission set
    folder = original.attachments.deepcopy()
    Surface.all_objects.filter(pk=published.pk).update(attachments=folder)
    published.refresh_from_db()
    assert published.attachments.permissions_id == original.permissions_id
    return published


@pytest.mark.django_db
def test_copies_unshared_folder_for_its_surface(
    user_alice, user_bob, original, surface_with_foreign_permissions
):
    published = surface_with_foreign_permissions
    folder_id = published.attachments_id
    assert folder_id not in _visible_folder_ids(user_bob)  # the reported 404

    _run()

    published.refresh_from_db()
    # Copied rather than switched in place, so that only checked bytes, at
    # storage paths nobody can write to, become visible
    assert published.attachments_id != folder_id
    assert published.attachments.permissions_id == published.permissions_id
    (copied_file,) = published.attachments.files.all()
    assert copied_file.permissions_id == published.permissions_id
    with copied_file.file.open("rb") as f:
        assert f.read() == b"Some notes"
    assert published.attachments_id in _visible_folder_ids(user_bob)
    # The old folder is kept, and stays private
    assert ManifestSet.objects.filter(pk=folder_id).exists()
    assert folder_id not in _visible_folder_ids(user_bob)
    # Alice keeps her own attachments
    assert original.attachments_id in _visible_folder_ids(user_alice)


@pytest.mark.django_db
def test_copies_folder_shared_with_original_topography(
    user_alice, user_bob, original, published
):
    original_topography = Topography2DFactory(surface=original)
    _attach(original_topography, "private.txt", b"Alice only")
    copied_topography = Topography2DFactory(surface=published)
    # What Topography.deepcopy did before 9b7acdd9: keep the original's folder
    Topography.all_objects.filter(pk=copied_topography.pk).update(
        attachments=original_topography.attachments
    )
    shared_folder_id = original_topography.attachments_id

    _run()

    copied_topography.refresh_from_db()
    original_topography.refresh_from_db()
    # The copy has a folder of its own, with its permissions and the same files
    copied_folder = copied_topography.attachments
    assert copied_folder.id != shared_folder_id
    assert copied_folder.permissions_id == copied_topography.permissions_id
    (copied_file,) = copied_folder.files.all()
    assert copied_file.filename == "private.txt"
    assert copied_file.permissions_id == copied_topography.permissions_id
    with copied_file.file.open("rb") as f:
        assert f.read() == b"Alice only"
    assert copied_folder.id in _visible_folder_ids(user_bob)
    # The original folder is unchanged, so it does not become visible to bob
    assert original_topography.attachments_id == shared_folder_id
    assert original_topography.attachments.permissions_id == original.permissions_id
    assert shared_folder_id not in _visible_folder_ids(user_bob)
    assert shared_folder_id in _visible_folder_ids(user_alice)


@pytest.mark.django_db
def test_dry_run_changes_nothing(surface_with_foreign_permissions):
    published = surface_with_foreign_permissions
    folder_permissions = published.attachments.permissions_id

    _run("--dry-run")

    published.refresh_from_db()
    assert published.attachments.permissions_id == folder_permissions


@pytest.mark.django_db
def test_is_idempotent_and_leaves_correct_folders_alone(
    capsys, original, surface_with_foreign_permissions
):
    folder_before = (original.attachments_id, original.attachments.permissions_id)
    _run()
    capsys.readouterr()

    _run()

    out = capsys.readouterr().out
    assert "Folders copied for an object: 0" in out
    original.refresh_from_db()
    assert (original.attachments_id, original.attachments.permissions_id) == folder_before


#
# Attachments added after publication must stay private (review of #1429)
#


@pytest.fixture
def bytes_as_old_as_rows(monkeypatch):
    """Storage cannot be backdated (on S3 at least), so take a file's bytes to
    be written when its (backdated) row was last changed."""
    monkeypatch.setattr(cmd, "_written_at", cmd._last_change)


def _age(obj, days):
    """Backdate an object (a surface, topography or manifest) by `days`."""
    from django.utils import timezone

    then = timezone.now() - timezone.timedelta(days=days)
    fields = {"created_at": then}
    if hasattr(obj, "confirmed_at"):
        fields.update(updated_at=then, confirmed_at=then)
    type(obj).objects.filter(pk=obj.pk).update(**fields)


@pytest.mark.django_db
def test_files_added_to_shared_folder_after_publication_are_not_copied(
    bytes_as_old_as_rows, capsys, user_bob, original, published
):
    original_topography = Topography2DFactory(surface=original)
    _attach(original_topography, "published.txt", b"Part of the publication")
    copied_topography = Topography2DFactory(surface=published)
    Topography.all_objects.filter(pk=copied_topography.pk).update(
        attachments=original_topography.attachments
    )
    # The copy was made two days ago, from a folder with one older file ...
    for manifest in original_topography.attachments.files.all():
        _age(manifest, days=3)
    _age(published, days=2)
    _age(copied_topography, days=2)
    # ... and the owner added a private file to their original afterwards
    _attach(original_topography, "private.txt", b"Added after publication")

    _run()

    copied_topography.refresh_from_db()
    filenames = set(copied_topography.attachments.files.values_list("filename", flat=True))
    assert filenames == {"published.txt"}
    assert "NEEDS REVIEW" in capsys.readouterr().out
    # The private file stays in the private original only
    original_topography.refresh_from_db()
    assert original_topography.attachments.files.filter(filename="private.txt").exists()
    assert original_topography.attachments_id not in _visible_folder_ids(user_bob)


@pytest.mark.django_db
def test_folder_with_files_newer_than_publication_is_not_copied(
    bytes_as_old_as_rows, capsys, user_bob, surface_with_foreign_permissions
):
    published = surface_with_foreign_permissions
    for manifest in published.attachments.files.all():
        _age(manifest, days=3)
    _age(published, days=2)
    _attach(published, "later.txt", b"Added after publication")
    folder_permissions = published.attachments.permissions_id

    _run()

    published.refresh_from_db()
    # Copying would publish the dataset without the newer file, so the folder
    # is left for review
    assert published.attachments.permissions_id == folder_permissions
    assert published.attachments_id not in _visible_folder_ids(user_bob)
    out = capsys.readouterr().out
    assert "NEEDS REVIEW" in out and "later.txt" in out


@pytest.mark.django_db
def test_a_topographys_cutoff_is_its_surfaces_creation_time(
    bytes_as_old_as_rows, capsys, user_bob, original, published
):
    """Migration 0072 gave every older topography the migration's time as its
    `created_at`; the surface's creation time is the copy's. A file added to
    the shared folder between the copy and the migration stays private."""
    original_topography = Topography2DFactory(surface=original)
    _attach(original_topography, "published.txt", b"Part of the publication")
    copied_topography = Topography2DFactory(surface=published)
    Topography.all_objects.filter(pk=copied_topography.pk).update(
        attachments=original_topography.attachments
    )
    for manifest in original_topography.attachments.files.all():
        _age(manifest, days=30)
    _age(published, days=20)  # copied 20 days ago ...
    _attach(original_topography, "private.txt", b"Added after publication")
    for manifest in original_topography.attachments.files.filter(
        filename="private.txt"
    ):
        _age(manifest, days=10)  # ... a private file added 10 days ago ...
    _age(copied_topography, days=1)  # ... and the migration ran yesterday

    _run()

    copied_topography.refresh_from_db()
    filenames = set(copied_topography.attachments.files.values_list("filename", flat=True))
    assert filenames == {"published.txt"}
    assert "private.txt" in capsys.readouterr().out


@pytest.mark.django_db
def test_a_file_replaced_while_it_is_copied_is_not_published(
    capsys, monkeypatch, user_bob, original, published
):
    """The owner replaces a file of the shared folder after its age was
    checked, while it is being copied: the copy is dropped, nothing of the
    folder becomes visible, and the folder is reported for another run."""
    original_topography = Topography2DFactory(surface=original)
    _attach(original_topography, "notes.txt", b"Part of the publication")
    copied_topography = Topography2DFactory(surface=published)
    Topography.all_objects.filter(pk=copied_topography.pk).update(
        attachments=original_topography.attachments
    )
    shared_folder_id = original_topography.attachments_id
    deepcopy = Manifest.deepcopy

    def replaced_while_copying(self, permissions=None):
        copy = deepcopy(self, permissions=permissions)
        # The owner's replacement lands right after the bytes were read
        ManifestSet.objects.get(pk=self.folder_id).save_file(
            self.filename, "att", ContentFile(b"Private replacement")
        )
        return copy

    monkeypatch.setattr(Manifest, "deepcopy", replaced_while_copying)

    _run()

    copied_topography.refresh_from_db()
    assert copied_topography.attachments_id == shared_folder_id  # not copied
    assert shared_folder_id not in _visible_folder_ids(user_bob)
    out = capsys.readouterr().out
    assert "changed since their age was checked" in out
    assert "run the command again" in out


def _before_copying(monkeypatch, action):
    """Run `action(folder)` after the age check, right before the folder is
    copied."""
    copy_folder = cmd._copy_folder

    def acted_upon(folder, approved, permissions):
        action(folder)
        return copy_folder(folder, approved, permissions)

    monkeypatch.setattr(cmd, "_copy_folder", acted_upon)


@pytest.mark.django_db
def test_a_file_replaced_after_the_age_check_is_not_published(
    capsys, monkeypatch, user_bob, original, published
):
    """A replacement that completes between the age check and the copy is
    compared with what the age check approved, not taken as the new baseline."""
    original_topography = Topography2DFactory(surface=original)
    _attach(original_topography, "notes.txt", b"Part of the publication")
    copied_topography = Topography2DFactory(surface=published)
    Topography.all_objects.filter(pk=copied_topography.pk).update(
        attachments=original_topography.attachments
    )
    shared_folder_id = original_topography.attachments_id
    _before_copying(
        monkeypatch,
        lambda folder: folder.save_file(
            "notes.txt", "att", ContentFile(b"Private replacement")
        ),
    )

    _run()

    copied_topography.refresh_from_db()
    assert copied_topography.attachments_id == shared_folder_id  # not copied
    assert shared_folder_id not in _visible_folder_ids(user_bob)
    assert "changed since their age was checked" in capsys.readouterr().out


@pytest.mark.django_db
def test_an_unshared_folders_file_replaced_after_the_age_check_is_not_published(
    capsys, monkeypatch, user_bob, surface_with_foreign_permissions
):
    published = surface_with_foreign_permissions
    folder_id = published.attachments_id
    _before_copying(
        monkeypatch,
        lambda folder: folder.save_file(
            "notes.txt", "att", ContentFile(b"Private replacement")
        ),
    )

    _run()

    published.refresh_from_db()
    assert published.attachments_id == folder_id
    assert folder_id not in _visible_folder_ids(user_bob)
    assert "changed since their age was checked" in capsys.readouterr().out


@pytest.mark.django_db
def test_an_upload_after_the_age_check_is_not_published(
    monkeypatch, user_bob, surface_with_foreign_permissions
):
    """A file uploaded to a single object's folder after it was classified is
    not part of the copy and stays private."""
    published = surface_with_foreign_permissions
    folder_id = published.attachments_id
    _before_copying(
        monkeypatch,
        lambda folder: folder.save_file(
            "late.txt", "att", ContentFile(b"Uploaded after the check")
        ),
    )

    _run()

    published.refresh_from_db()
    assert set(published.attachments.files.values_list("filename", flat=True)) == {
        "notes.txt"
    }
    late = Manifest.objects.get(folder_id=folder_id, filename="late.txt")
    assert late.permissions_id != published.permissions_id
    assert folder_id not in _visible_folder_ids(user_bob)


@pytest.mark.django_db
def test_bytes_written_after_publication_under_an_old_row_are_not_published(
    capsys, user_bob, original, published
):
    """An upload URL handed out before publication can overwrite a file's
    bytes without touching its row; the bytes' own age keeps them private."""
    original_topography = Topography2DFactory(surface=original)
    _attach(original_topography, "notes.txt", b"Overwritten later")
    copied_topography = Topography2DFactory(surface=published)
    Topography.all_objects.filter(pk=copied_topography.pk).update(
        attachments=original_topography.attachments
    )
    for manifest in original_topography.attachments.files.all():
        _age(manifest, days=3)  # the row is old ...
    _age(published, days=2)
    # ... but storage reports the bytes as just written

    _run()

    copied_topography.refresh_from_db()
    assert not copied_topography.attachments.files.exists()
    out = capsys.readouterr().out
    assert "NEEDS REVIEW" in out and "notes.txt" in out


#
# Bytes missing from storage (review of #1429): `ManifestSet.save_file` deletes
# a file's bytes before it saves the row of their replacement
#


def _delete_bytes(folder, filename="notes.txt"):
    default_storage.delete(folder.files.get(filename=filename).file.name)


@pytest.mark.django_db
def test_a_file_missing_from_storage_is_reported_in_a_dry_run(
    capsys, surface_with_foreign_permissions
):
    published = surface_with_foreign_permissions
    _delete_bytes(published.attachments)

    _run("--dry-run")

    out = capsys.readouterr().out
    assert "NEEDS REVIEW" in out
    assert "'notes.txt'" in out and "missing from storage" in out


@pytest.mark.django_db
def test_a_file_missing_from_storage_does_not_stop_the_repair(
    capsys, user_alice, user_bob, original, surface_with_foreign_permissions
):
    """The folder with the missing file is left for review; other folders are
    still repaired."""
    broken = surface_with_foreign_permissions
    broken_folder_id = broken.attachments_id
    _delete_bytes(broken.attachments)
    other = SurfaceFactory(created_by=user_bob)
    Surface.all_objects.filter(pk=other.pk).update(
        attachments=original.attachments.deepcopy()
    )

    _run()

    broken.refresh_from_db()
    other.refresh_from_db()
    assert broken.attachments_id == broken_folder_id  # not copied
    assert other.attachments.permissions_id == other.permissions_id  # repaired
    assert "missing from storage" in capsys.readouterr().out


@pytest.mark.django_db
def test_a_file_that_disappears_before_copying_is_not_published(
    capsys, monkeypatch, user_bob, surface_with_foreign_permissions
):
    published = surface_with_foreign_permissions
    folder_id = published.attachments_id
    _before_copying(monkeypatch, _delete_bytes)

    _run()

    published.refresh_from_db()
    assert published.attachments_id == folder_id
    assert folder_id not in _visible_folder_ids(user_bob)
    assert "changed since their age was checked" in capsys.readouterr().out


@pytest.mark.django_db
def test_a_file_that_disappears_while_it_is_copied_is_not_published(
    capsys, monkeypatch, user_bob, surface_with_foreign_permissions
):
    """The bytes vanish after the comparison, before `deepcopy` reads them."""
    published = surface_with_foreign_permissions
    folder_id = published.attachments_id
    deepcopy = Manifest.deepcopy

    def disappearing(self, permissions=None):
        default_storage.delete(self.file.name)
        return deepcopy(self, permissions=permissions)

    monkeypatch.setattr(Manifest, "deepcopy", disappearing)

    _run()

    published.refresh_from_db()
    assert published.attachments_id == folder_id
    assert folder_id not in _visible_folder_ids(user_bob)
    assert "changed since their age was checked" in capsys.readouterr().out


class _ClientError(Exception):
    """Shaped like botocore's ClientError, which S3's `get_modified_time`
    raises for a missing key."""

    def __init__(self, status, code):
        super().__init__(code)
        self.response = {
            "Error": {"Code": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }


def test_missing_files_are_told_apart_from_other_storage_errors():
    assert cmd._is_missing(FileNotFoundError())
    assert cmd._is_missing(_ClientError(404, "404"))
    assert cmd._is_missing(_ClientError(404, "NoSuchKey"))
    assert not cmd._is_missing(_ClientError(403, "AccessDenied"))
    assert not cmd._is_missing(PermissionError())
    assert not cmd._is_missing(ValueError())


@pytest.mark.django_db
def test_other_storage_errors_are_not_swallowed(
    monkeypatch, surface_with_foreign_permissions
):
    from django.core.files.storage import storages

    def denied(self, name):
        raise _ClientError(403, "AccessDenied")

    monkeypatch.setattr(type(storages["default"]), "get_modified_time", denied)

    with pytest.raises(_ClientError):
        _run("--dry-run")
