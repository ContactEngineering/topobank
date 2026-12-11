"""The data migration that gives results of old analyses, whose files lie under
`analyses/<id>/` with no folder, a folder
(`analysis/0069_collect_legacy_result_folders`). It replaces
`WorkflowResult.fix_folder`, which did this the first time a result was read."""

import importlib

import pytest
from django.apps import apps
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

from topobank.analysis.models import WorkflowResult
from topobank.files.models import ManifestSet
from topobank.testing.factories import TopographyAnalysisFactory

migration = importlib.import_module(
    "topobank.analysis.migrations.0069_collect_legacy_result_folders"
)


def _make_legacy(analysis, files):
    """`analysis` as an old analysis left it: its files under `analyses/<id>/`,
    and no folder."""
    for filename, content in files.items():
        default_storage.save(f"analyses/{analysis.pk}/{filename}", ContentFile(content))
    WorkflowResult.objects.filter(pk=analysis.pk).update(folder=None)


@pytest.mark.django_db
def test_a_legacy_result_gets_a_folder_with_its_files():
    analysis = TopographyAnalysisFactory()
    _make_legacy(analysis, {"result.json": b'{"name": "x"}', "series-0.json": b"{}"})

    migration.collect_legacy_folders(apps, None)

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.folder is not None
    assert analysis.folder.permissions_id == analysis.permissions_id
    manifests = {m.filename: m for m in analysis.folder.files.all()}
    assert sorted(manifests) == ["result.json", "series-0.json"]
    # Nothing was copied: the manifests point at the files where they are
    assert manifests["result.json"].file.name == f"analyses/{analysis.pk}/result.json"
    assert all(m.kind == "der" and m.confirmed_at is not None for m in manifests.values())
    assert analysis.result_metadata == {"name": "x"}


@pytest.mark.django_db
def test_a_legacy_result_without_files_gets_an_empty_folder():
    analysis = TopographyAnalysisFactory()
    _make_legacy(analysis, {})

    migration.collect_legacy_folders(apps, None)

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.folder is not None
    assert analysis.folder.files.count() == 0


@pytest.mark.django_db
def test_results_with_a_folder_are_left_alone():
    analysis = TopographyAnalysisFactory()
    folder_id = analysis.folder_id
    nb_folders = ManifestSet.objects.count()

    migration.collect_legacy_folders(apps, None)

    assert WorkflowResult.objects.get(pk=analysis.pk).folder_id == folder_id
    assert ManifestSet.objects.count() == nb_folders


@pytest.mark.django_db
def test_reading_a_result_with_an_empty_folder_creates_no_folder():
    """`fix_folder` took a folder without files for a missing one and replaced it
    with a new folder on every read."""
    analysis = TopographyAnalysisFactory()
    analysis.folder.files.all().delete()
    folder_id = analysis.folder_id
    nb_folders = ManifestSet.objects.count()

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result is None
    assert not analysis.has_result_file

    assert WorkflowResult.objects.get(pk=analysis.pk).folder_id == folder_id
    assert ManifestSet.objects.count() == nb_folders
