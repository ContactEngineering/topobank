"""The data migration that moves derived files into the `derived` folder
(`manager/0089_backfill_derived_folder_and_kind`), run on legacy rows.

The fields it moved the files out of (`thumbnail`, `squeezed_datafile`,
`deepzoom`) are gone since `manager/0093_remove_deprecated_derived_fields`: the
tests that need them reverse that migration and work with the models of the
state before it (`legacy_apps`)."""

import importlib

import pytest
from django.apps import apps
from django.db import connection
from django.db.migrations.loader import MigrationLoader
from topobank_file_processing.steps import PyramidStep, SqueezedStep, ThumbnailStep

from topobank.files.models import Manifest
from topobank.manager.models import ProcessingStepRecord, Topography
from topobank.testing.factories import Topography1DFactory, Topography2DFactory

migration = importlib.import_module(
    "topobank.manager.migrations.0089_backfill_derived_folder_and_kind"
)


pyramid_migration = importlib.import_module(
    "topobank.manager.migrations.0091_pyramid_step_records"
)

removal_migration = importlib.import_module(
    "topobank.manager.migrations.0093_remove_deprecated_derived_fields"
)

#: The last migration before the deprecated fields were removed
BEFORE_REMOVAL = ("manager", "0092_topography_data_version")
#: The migration that removed them
REMOVAL = ("manager", "0093_remove_deprecated_derived_fields")
#: The last migration of the analysis app that needs none after
#: `BEFORE_REMOVAL`
ANALYSIS_BEFORE = ("analysis", "0071_workflowresult_result_data")
#: The migration that removed `Topography.data_changed`, which the models of
#: `BEFORE_REMOVAL` still have, and the state it was applied to
DATA_CHANGED_REMOVAL = ("manager", "0099_remove_topography_data_changed")
BEFORE_DATA_CHANGED_REMOVAL = [
    ("manager", "0098_data_versions_of_surfaces"),
    ("analysis", "0073_record_data_versions"),
]


@pytest.fixture
def legacy_apps(transactional_db):
    """The apps of the state before the deprecated fields were removed, with the
    database brought back to it for the test. Only the removal is reversed: the
    columns later migrations added stay, so that the current models, which the
    factories and the code under test use, still work alongside."""
    loader = MigrationLoader(connection)
    # The other apps as they are now, but for the analysis app, whose later
    # migrations need later ones of the manager
    others = [
        node
        for node in loader.graph.leaf_nodes()
        if node[0] not in ("manager", "analysis")
    ]
    before = others + [ANALYSIS_BEFORE, BEFORE_REMOVAL]
    state = loader.project_state(before)
    removal = loader.get_migration(*REMOVAL)
    data_changed_state = loader.project_state(others + BEFORE_DATA_CHANGED_REMOVAL)
    data_changed_removal = loader.get_migration(*DATA_CHANGED_REMOVAL)
    with connection.schema_editor() as schema_editor:
        data_changed_removal.unapply(data_changed_state.clone(), schema_editor)
        # The factories, which build measurements of today, know nothing of
        # the column the reversal brings back
        schema_editor.execute(
            "ALTER TABLE manager_topography "
            "ALTER COLUMN data_changed SET DEFAULT false"
        )
        removal.unapply(state.clone(), schema_editor)
    yield state.apps
    with connection.schema_editor() as schema_editor:
        removal.apply(state.clone(), schema_editor)
        data_changed_removal.apply(data_changed_state.clone(), schema_editor)


def _make_legacy(legacy_apps, topo):
    """Back to the state before the migration: thumbnail and squeezed file
    outside any folder, under their old names, the deep zoom folder on its own,
    no derived folder, no kind, no step records. Returns the measurement as a
    model of `legacy_apps`."""
    LegacyTopography = legacy_apps.get_model("manager", "Topography")
    LegacyManifest = legacy_apps.get_model("files", "Manifest")
    # The deprecated fields, as they pointed into the derived folder
    removal_migration.point_into_derived_folder(legacy_apps, None)
    legacy = LegacyTopography.objects.get(pk=topo.pk)
    LegacyManifest.objects.filter(pk=legacy.thumbnail_id).update(
        folder=None, filename="thumbnail.jpeg"
    )
    LegacyManifest.objects.filter(pk=legacy.squeezed_datafile_id).update(
        folder=None, filename=f"{legacy.name}-squeezed.nc"
    )
    LegacyTopography.objects.filter(pk=topo.pk).update(derived=None, kind=None)
    topo.processing_steps.all().delete()
    return LegacyTopography.objects.get(pk=topo.pk)


def test_a_map_gets_its_deep_zoom_folder_as_derived_folder(legacy_apps):
    topo = _make_legacy(legacy_apps, Topography2DFactory(size_x=1, size_y=1))
    ids = topo.thumbnail_id, topo.squeezed_datafile_id, topo.deepzoom_id
    assert None not in ids
    keys = {m.file.name for m in Manifest.objects.filter(pk__in=ids[:2])}

    migration.backfill_kind(legacy_apps, None)
    migration.move_into_derived_folder(legacy_apps, None)

    topo = type(topo).objects.get(pk=topo.pk)
    assert (topo.thumbnail_id, topo.squeezed_datafile_id, topo.deepzoom_id) == ids
    assert topo.derived_id == topo.deepzoom_id
    assert topo.thumbnail.folder_id == topo.derived_id
    assert topo.squeezed_datafile.filename == "squeezed.nc"
    # Nothing was copied in storage
    assert {topo.thumbnail.file.name, topo.squeezed_datafile.file.name} == keys
    assert topo.kind == "topography-map"
    # The folder holds the height pyramid, which version 2 of the step writes
    assert topo.derived.files.filter(filename="pyramid.ozx").exists()
    assert sorted(topo.processing_steps.values_list("name", "version")) == [
        ("deepzoom", "2"),
        ("squeezed", "1"),
        ("thumbnail", "1"),
    ]


def test_a_line_scan_gets_a_new_derived_folder(legacy_apps):
    topo = _make_legacy(legacy_apps, Topography1DFactory())
    assert topo.deepzoom_id is None

    migration.backfill_kind(legacy_apps, None)
    migration.move_into_derived_folder(legacy_apps, None)

    topo = type(topo).objects.get(pk=topo.pk)
    assert sorted(topo.derived.files.values_list("filename", flat=True)) == [
        "squeezed.nc",
        "thumbnail.jpeg",
    ]
    assert topo.deepzoom_id is None
    # The fixture is a nonuniform line scan, whose periodicity is not editable
    assert topo.kind == "nonuniform-line-scan"


def test_the_migration_can_be_reversed(legacy_apps):
    topo = _make_legacy(legacy_apps, Topography1DFactory())
    migration.move_into_derived_folder(legacy_apps, None)

    migration.move_out_of_derived_folder(legacy_apps, None)

    topo = type(topo).objects.get(pk=topo.pk)
    assert topo.derived_id is None
    assert topo.thumbnail.folder_id is None
    assert topo.squeezed_datafile.folder_id is None


@pytest.mark.django_db
def test_an_uninspected_measurement_keeps_no_kind():
    topo = Topography2DFactory(size_x=1, size_y=1)
    Topography.objects.filter(pk=topo.pk).update(kind=None, resolution_x=None)

    migration.backfill_kind(apps, None)

    assert Topography.objects.get(pk=topo.pk).kind is None


def test_a_deep_zoom_folder_without_the_height_pyramid_is_out_of_date(
    legacy_apps, settings
):
    """Written before version 2 of the step: recorded as version 1, so that the
    measurement gets its pyramid when it is processed again."""
    from topobank.manager.reprocessing import outdated_topographies

    with_pyramid = _make_legacy(legacy_apps, Topography2DFactory(size_x=1, size_y=1))
    without = _make_legacy(legacy_apps, Topography2DFactory(size_x=1, size_y=1))
    Manifest.objects.filter(folder_id=without.deepzoom_id, filename="pyramid.ozx").delete()

    migration.backfill_kind(legacy_apps, None)
    migration.move_into_derived_folder(legacy_apps, None)

    def outdated():
        return [topo.pk for topo in outdated_topographies()]

    def version(topo):
        return topo.processing_steps.get(name="deepzoom").version

    assert version(with_pyramid) == "2"
    assert version(without) == "1"

    # The pyramid became a step of its own, whose version 1 writes the file
    # that version 2 of the deep zoom step wrote
    settings.TOPOBANK_PROCESSING_STEPS = ["squeezed", "thumbnail", "pyramid"]
    assert set(outdated()) == {with_pyramid.pk, without.pk}
    pyramid_migration.record_pyramids(legacy_apps, None)
    pyramid_migration.record_pyramids(legacy_apps, None)  # again: no duplicates
    assert with_pyramid.processing_steps.get(name="pyramid").version == "1"
    assert not without.processing_steps.filter(name="pyramid").exists()
    # Both squeezed datafiles are of a version before the current one, which
    # follows SurfaceTopography's, and so are both thumbnails; taken as
    # current here
    ProcessingStepRecord.objects.filter(name="squeezed").update(
        version=SqueezedStep.version
    )
    ProcessingStepRecord.objects.filter(name="thumbnail").update(
        version=ThumbnailStep.version
    )
    # The pyramid of version 1 lacks how its heights were detrended
    assert set(outdated()) == {with_pyramid.pk, without.pk}
    ProcessingStepRecord.objects.filter(name="pyramid").update(
        version=PyramidStep.version
    )
    assert outdated() == [without.pk]

    # A deployment that keeps the JPEG images lists a step of the old name
    settings.TOPOBANK_PROCESSING_STEPS += ["topobank.testing.steps.DeepZoomStep"]
    assert outdated() == [without.pk]


@pytest.mark.django_db
def test_a_deep_zoom_step_recorded_with_options_wrote_the_pyramid_too():
    """With step options the version is recorded as `2+<digest>`."""
    topo = Topography2DFactory(size_x=1, size_y=1)
    older = Topography2DFactory(size_x=1, size_y=1)
    topo.processing_steps.filter(name="pyramid").delete()
    older.processing_steps.filter(name="pyramid").delete()
    topo.processing_steps.filter(name="deepzoom").update(version="2+0a1b2c3d")
    older.processing_steps.filter(name="deepzoom").update(version="1+0a1b2c3d")

    pyramid_migration.record_pyramids(apps, None)

    assert topo.processing_steps.get(name="pyramid").version == "1"
    assert not older.processing_steps.filter(name="pyramid").exists()
