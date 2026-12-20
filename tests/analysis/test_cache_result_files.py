"""The management command `cache_result_files`."""

import json

import pytest
from django.core.management import call_command

from topobank.files.models import Manifest
from topobank.testing.factories import TopographyAnalysisFactory


@pytest.mark.django_db
def test_cache_result_files_command(db):
    analysis = TopographyAnalysisFactory()
    folder = analysis.folder
    folder.save_json("series-0.json", {"x": [1]})
    folder.save_json("series-1.json", {"x": [2]})
    folder.save_json("other.json", {"x": [3]})

    call_command("cache_result_files", "--dry-run")
    assert not Manifest.objects.filter(cached_content__isnull=False).exists()

    call_command("cache_result_files")
    copied = {
        m.filename: m.cached_content for m in Manifest.with_content.filter(folder=folder)
    }
    assert json.loads(copied["series-0.json"]) == {"x": [1]}
    assert json.loads(copied["series-1.json"]) == {"x": [2]}
    assert copied["other.json"] is None

    # Only results of the given workflows
    call_command(
        "cache_result_files",
        "--filename-regex",
        r"^other\.json$",
        "--workflow",
        "some.other.workflow",
    )
    assert (
        Manifest.with_content.get(folder=folder, filename="other.json").cached_content
        is None
    )
    call_command(
        "cache_result_files",
        "--filename-regex",
        r"^other\.json$",
        "--workflow",
        analysis.workflow_name,
    )
    assert json.loads(
        Manifest.with_content.get(folder=folder, filename="other.json").cached_content
    ) == {"x": [3]}


@pytest.mark.django_db
def test_too_large_files_are_not_read(settings, mocker):
    analysis = TopographyAnalysisFactory()
    analysis.folder.save_json("series-0.json", {"x": list(range(100))})
    settings.TOPOBANK_MANIFEST_CACHED_CONTENT_MAX_BYTES = 10
    storage_open = mocker.patch("django.db.models.fields.files.FieldFile.open")

    call_command("cache_result_files")

    storage_open.assert_not_called()
    assert (
        Manifest.with_content.get(folder=analysis.folder, filename="series-0.json")
        .cached_content
        is None
    )


@pytest.mark.django_db
def test_the_limit_counts_copies_only(settings):
    analysis = TopographyAnalysisFactory()
    # The first file in line is too large; the limit is not used up by it
    analysis.folder.save_json("series-0.json", {"x": list(range(100))})
    analysis.folder.save_json("series-1.json", {"x": [1]})
    settings.TOPOBANK_MANIFEST_CACHED_CONTENT_MAX_BYTES = 20

    call_command("cache_result_files", "--limit", "1", "--batch-size", "1")

    copied = {
        m.filename: m.cached_content
        for m in Manifest.with_content.filter(folder=analysis.folder)
    }
    assert copied["series-0.json"] is None
    assert json.loads(copied["series-1.json"]) == {"x": [1]}


@pytest.mark.django_db
def test_a_file_replaced_while_read_gets_no_copy(mocker):
    from topobank.analysis.management.commands import cache_result_files

    analysis = TopographyAnalysisFactory()
    analysis.folder.save_json("series-0.json", {"x": [1]})
    content_for_db = cache_result_files.content_for_db

    def lose_reference_then_copy(content, filename=None):
        # A writer clears the reference before it stores the replacement, after
        # the file was read
        Manifest.objects.filter(folder=analysis.folder, filename=filename).update(
            file=""
        )
        return content_for_db(content, filename=filename)

    mocker.patch.object(cache_result_files, "content_for_db", lose_reference_then_copy)

    call_command("cache_result_files", "--threads", "1")

    assert (
        Manifest.with_content.get(folder=analysis.folder, filename="series-0.json")
        .cached_content
        is None
    )


@pytest.mark.django_db
def test_a_file_saved_under_the_same_key_while_read_gets_no_copy(mocker):
    """Storage that overwrites keeps the key of a file replaced in the admin,
    and the admin does not confirm it anew; the save still changes
    `updated_at`."""
    from topobank.analysis.management.commands import cache_result_files

    analysis = TopographyAnalysisFactory()
    analysis.folder.save_json("series-0.json", {"x": [1]})
    content_for_db = cache_result_files.content_for_db

    def save_then_copy(content, filename=None):
        manifest = Manifest.objects.get(folder=analysis.folder, filename=filename)
        manifest.save()  # As `FileManifestAdmin` does, keeping key and confirmation
        return content_for_db(content, filename=filename)

    mocker.patch.object(cache_result_files, "content_for_db", save_then_copy)

    call_command("cache_result_files", "--threads", "1")

    assert (
        Manifest.with_content.get(folder=analysis.folder, filename="series-0.json")
        .cached_content
        is None
    )


@pytest.mark.django_db
def test_the_size_is_that_of_the_file_in_storage(settings, mocker):
    analysis = TopographyAnalysisFactory()
    analysis.folder.save_json("series-0.json", {"x": list(range(100))})
    # The size of a file since replaced, as `ManifestSet.save_file` leaves it
    Manifest.objects.filter(folder=analysis.folder).update(size_bytes=1)
    settings.TOPOBANK_MANIFEST_CACHED_CONTENT_MAX_BYTES = 10
    storage_open = mocker.patch("django.db.models.fields.files.FieldFile.open")

    call_command("cache_result_files")

    storage_open.assert_not_called()


@pytest.mark.django_db
def test_a_file_opened_for_writing_while_read_gets_no_copy(mocker):
    from topobank.analysis.management.commands import cache_result_files

    analysis = TopographyAnalysisFactory()
    analysis.folder.save_json("series-0.json", {"x": [1]})
    content_for_db = cache_result_files.content_for_db

    def write_then_copy(content, filename=None):
        # A writer replaces the file in place after it was read
        manifest = Manifest.objects.get(folder=analysis.folder, filename=filename)
        with manifest.open("wb") as f:
            f.write(b'{"x": [2]}')
        return content_for_db(content, filename=filename)

    mocker.patch.object(cache_result_files, "content_for_db", write_then_copy)

    call_command("cache_result_files", "--threads", "1")

    manifest = Manifest.with_content.get(
        folder=analysis.folder, filename="series-0.json"
    )
    assert manifest.cached_content is None
    assert json.loads(manifest.read()) == {"x": [2]}
