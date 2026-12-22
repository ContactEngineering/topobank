"""The data migration that gives results of old analyses, whose files lie under
`analyses/<id>/` with no folder, a folder
(`analysis/0069_collect_legacy_result_folders`). It replaces
`WorkflowResult.fix_folder`, which did this the first time a result was read."""

import importlib

import pytest
from django.apps import apps
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection
from django.db.migrations.state import ProjectState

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


def _migrate():
    """Applies the migration the way `migrate` does, in a transaction or not as
    `Migration.atomic` says"""
    instance = migration.Migration("0069_collect_legacy_result_folders", "analysis")
    with connection.schema_editor(atomic=instance.atomic) as schema_editor:
        instance.apply(ProjectState.from_apps(apps), schema_editor)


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
    assert analysis.result == {"name": "x"}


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
def test_the_files_of_each_result_go_into_its_own_folder(monkeypatch):
    """Over several batches, whose files are listed in parallel"""
    monkeypatch.setattr(migration, "BATCH_SIZE", 2)
    analyses = [TopographyAnalysisFactory() for _ in range(5)]
    for analysis in analyses:
        _make_legacy(analysis, {f"{analysis.pk}.json": b"{}"})

    migration.collect_legacy_folders(apps, None)

    for analysis in analyses:
        analysis = WorkflowResult.objects.get(pk=analysis.pk)
        (manifest,) = analysis.folder.files.all()
        assert manifest.file.name == f"analyses/{analysis.pk}/{analysis.pk}.json"
        assert analysis.folder.permissions_id == analysis.permissions_id


@pytest.mark.django_db(transaction=True)
def test_an_interrupted_migration_continues_where_it_stopped(monkeypatch):
    """Without a transaction around the test, so that only what the migration
    committed is left after the interruption"""
    monkeypatch.setattr(migration, "BATCH_SIZE", 1)
    first, second = sorted(
        (TopographyAnalysisFactory() for _ in range(2)), key=lambda a: a.pk
    )
    for analysis in (first, second):
        _make_legacy(analysis, {"result.json": b"{}"})
    list_files = migration._list_files

    def fail_on_second(pk):
        if pk == second.pk:
            raise OSError("storage unavailable")
        return list_files(pk)

    monkeypatch.setattr(migration, "_list_files", fail_on_second)
    with pytest.raises(OSError, match="storage unavailable"):
        _migrate()

    first_folder_id = WorkflowResult.objects.get(pk=first.pk).folder_id
    assert first_folder_id is not None
    assert WorkflowResult.objects.get(pk=second.pk).folder_id is None

    monkeypatch.setattr(migration, "_list_files", list_files)
    _migrate()

    assert WorkflowResult.objects.get(pk=first.pk).folder_id == first_folder_id
    assert WorkflowResult.objects.get(pk=second.pk).folder.files.count() == 1


@pytest.mark.django_db
def test_a_result_given_a_folder_during_the_listing_keeps_it(monkeypatch):
    """The previous version still serves while the migration runs, and gives a
    result a folder when it is read"""
    analysis = TopographyAnalysisFactory()
    folder_id = analysis.folder_id
    _make_legacy(analysis, {"result.json": b"{}"})
    nb_folders = ManifestSet.objects.count()

    class Executor:
        """Lists in this thread, which may use the database"""

        def __init__(self, max_workers):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def map(self, func, pks):
            WorkflowResult.objects.filter(pk__in=pks).update(folder=folder_id)
            return [func(pk) for pk in pks]

    monkeypatch.setattr(migration, "ThreadPoolExecutor", Executor)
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
