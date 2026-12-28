"""An upload is held to the size ceiling of its kind when it is confirmed."""

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

from topobank.files.models import Manifest, ManifestSet
from topobank.testing.factories import PermissionSetFactory


def uploaded(user, kind, content=b"1 2 3\n", filename="heights.txt"):
    """A manifest whose file a client has put into storage, unconfirmed."""
    permissions = PermissionSetFactory(user=user, allow="full")
    manifest = Manifest.objects.create(
        filename=filename,
        permissions=permissions,
        folder=ManifestSet.objects.create(permissions=permissions),
        created_by=user,
        kind=kind,
    )
    path = manifest.generate_storage_path()
    default_storage.save(path, ContentFile(content))
    return manifest, path


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kind, setting",
    [
        ("raw", "TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES"),
        ("att", "TOPOBANK_MAX_ATTACHMENT_UPLOAD_BYTES"),
    ],
)
def test_an_upload_over_the_ceiling_is_deleted_instead_of_confirmed(
    user_alice, settings, kind, setting
):
    setattr(settings, setting, 4)
    manifest, path = uploaded(user_alice, kind)

    assert manifest.confirm_upload() is False

    assert not default_storage.exists(path)
    manifest.refresh_from_db()
    assert not manifest.file
    assert manifest.confirmed_at is None


@pytest.mark.django_db
def test_an_upload_at_the_ceiling_is_confirmed(user_alice, settings):
    settings.TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES = 6
    manifest, path = uploaded(user_alice, "raw")

    assert manifest.confirm_upload() is True

    assert default_storage.exists(path)
    manifest.refresh_from_db()
    assert manifest.size_bytes == 6


@pytest.mark.django_db
def test_a_file_the_system_writes_has_no_ceiling(user_alice, settings):
    settings.TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES = 4
    settings.TOPOBANK_MAX_ATTACHMENT_UPLOAD_BYTES = 4
    manifest, path = uploaded(user_alice, "der", filename="result.json")

    assert manifest.confirm_upload() is True
    assert default_storage.exists(path)


@pytest.mark.django_db
def test_a_confirmed_file_is_left_alone_when_the_ceiling_is_lowered(
    user_alice, settings
):
    manifest, path = uploaded(user_alice, "raw")
    assert manifest.confirm_upload() is True
    settings.TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES = 4

    assert Manifest.objects.get(pk=manifest.pk).confirm_upload() is True
    assert default_storage.exists(path)


@pytest.mark.django_db
def test_a_stale_instance_does_not_delete_a_file_confirmed_meanwhile(
    user_alice, settings
):
    """Another caller confirmed it, under a ceiling that admitted it."""
    manifest, path = uploaded(user_alice, "raw")
    stale = Manifest.objects.get(pk=manifest.pk)
    assert manifest.confirm_upload() is True
    settings.TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES = 4
    assert not stale.file

    assert stale.confirm_upload() is True

    assert default_storage.exists(path)
    assert stale.file
    assert stale.size_bytes == 6


@pytest.mark.django_db
def test_a_failed_deletion_is_raised_to_a_caller_that_asks_for_storage_errors(
    user_alice, settings, mocker
):
    """So that the sweep keeps the manifest, the only record of the object."""
    settings.TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES = 4
    manifest, path = uploaded(user_alice, "raw")
    mocker.patch(
        "topobank.files.models.default_storage.delete",
        side_effect=OSError("storage is down"),
    )

    with pytest.raises(OSError):
        manifest.confirm_upload(raise_storage_errors=True)
    # Without the flag the upload is unconfirmed, as when storage cannot be asked
    assert manifest.confirm_upload() is False

    manifest.refresh_from_db()
    assert not manifest.file


@pytest.mark.django_db
def test_an_upload_another_caller_deleted_is_not_confirmed(
    user_alice, settings, mocker
):
    """While the ceiling is changed, one caller finds an upload oversized that
    another would admit. If the deletion comes first, the other finds no file:
    both ask storage under the same lock on the row."""
    from topobank.files.models import upload_confirmed

    manifest, path = uploaded(user_alice, "raw")
    other = Manifest.objects.get(pk=manifest.pk)
    sent = mocker.Mock()
    upload_confirmed.connect(sent)
    try:
        settings.TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES = 4
        assert manifest.confirm_upload() is False
        settings.TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES = 100
        assert other.confirm_upload() is False
    finally:
        upload_confirmed.disconnect(sent)

    sent.assert_not_called()
    other.refresh_from_db()
    assert not other.file
    assert other.confirmed_at is None


# Not inside the transaction of the test, which would make the check below
# true wherever storage is asked
@pytest.mark.django_db(transaction=True)
def test_storage_is_asked_with_the_row_locked(user_alice, mocker):
    """So that nobody confirms or deletes the upload between the check and
    what follows from it."""
    from django.db import connection

    manifest, _ = uploaded(user_alice, "raw")
    locked = []
    real_size = default_storage.size

    def size(path):
        locked.append(connection.in_atomic_block)
        return real_size(path)

    mocker.patch("topobank.files.models.default_storage.size", side_effect=size)

    assert manifest.confirm_upload() is True
    assert locked == [True]
