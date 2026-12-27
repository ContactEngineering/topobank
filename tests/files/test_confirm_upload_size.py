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
