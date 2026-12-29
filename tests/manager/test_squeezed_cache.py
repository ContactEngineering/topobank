"""Whether a measurement's derived files are current, and when `Topography.read`
may use the squeezed datafile (#1438).

A measurement's data has a version (`Topography.data_version`), which an edit of
what the data is computed from increments. A run hands back the version it was
given, and the derived files are recorded as of that version
(`derived_version`): they are current while it is the measurement's. Every
reader checks that (e.g. `squeezed_datafile_is_current`); the step versions
only decide what `reprocess_outdated` renews.
"""

from unittest import mock

import pytest
from topobank_file_processing.schemas import InspectionResult
from topobank_file_processing.steps import SqueezedStep

from topobank.files.models import Manifest
from topobank.manager import models
from topobank.manager.models import Topography
from topobank.manager.reprocessing import outdated_topographies
from topobank.testing.factories import (
    SurfaceFactory,
    Topography1DFactory,
    Topography2DFactory,
)


def _fresh(topo):
    return Topography.objects.get(pk=topo.pk)


def _reads_squeezed(topo):
    """Whether `read` takes the heights from the squeezed datafile (rather than
    trying it and falling back to the raw file)."""
    topo = _fresh(topo)
    read_squeezed = topo._read_squeezed
    found = []

    def spy():
        heights, reader = read_squeezed()
        found.append(heights is not None)
        return heights, reader

    with mock.patch.object(topo, "_read_squeezed", spy):
        topo.read()
    return any(found)


@pytest.mark.django_db
def test_a_processed_measurement_is_read_from_its_squeezed_datafile():
    topo = Topography1DFactory()

    assert _fresh(topo).derived_version == _fresh(topo).data_version
    assert _reads_squeezed(topo)
    assert topo not in outdated_topographies()


@pytest.mark.django_db
def test_an_edit_of_the_data_is_read_at_once():
    """Before the run that renews the squeezed datafile is recorded."""
    topo = Topography1DFactory(unit="um")
    before = topo.read()

    edited = _fresh(topo)
    edited.unit = "nm"
    edited.save()

    assert not _fresh(topo).squeezed_datafile_is_current()
    assert not _reads_squeezed(topo)
    assert _fresh(topo).read().unit == "nm"
    assert before.unit != "nm"


@pytest.mark.parametrize(
    "name,value",
    [
        ("data_source", 1),
        ("instrument_type", Topography.INSTRUMENT_TYPE_CONTACT_BASED),
        ("size_x", 2),
        ("size_y", 2),
        ("unit", "um"),
        ("height_scale", 2.5),
        ("is_periodic", True),
        ("fill_undefined_data_mode", Topography.FILL_UNDEFINED_DATA_MODE_HARMONIC),
        ("detrend_mode", "curvature"),
    ],
)
@pytest.mark.django_db
def test_an_edit_of_any_significant_field_is_a_new_version_of_the_data(name, value):
    topo = Topography2DFactory(size_x=1, size_y=1)
    assert _fresh(topo).squeezed_datafile_is_current()
    assert getattr(topo, name) != value

    edited = _fresh(topo)
    version = edited.data_version
    setattr(edited, name, value)
    edited.save()

    assert _fresh(topo).data_version == version + 1
    assert not _fresh(topo).derived_files_are_current()
    assert not _fresh(topo).squeezed_datafile_is_current()
    assert topo in outdated_topographies()


def test_the_edits_tested_are_those_of_every_significant_field():
    params = test_an_edit_of_any_significant_field_is_a_new_version_of_the_data
    (mark,) = [mark for mark in params.pytestmark if mark.name == "parametrize"]
    assert {name for name, _ in mark.args[1]} == set(Topography._significant_fields)


@pytest.mark.django_db
def test_concurrent_edits_each_count():
    topo = Topography1DFactory(unit="um")
    first, second = _fresh(topo), _fresh(topo)
    version = first.data_version

    first.unit = "nm"
    first.save()
    second.detrend_mode = "curvature"
    second.save()

    assert second.data_version == version + 2
    assert _fresh(topo).data_version == version + 2


@pytest.mark.django_db
def test_an_edit_of_something_else_keeps_the_version():
    topo = Topography1DFactory()
    edited = _fresh(topo)
    version = edited.data_version
    edited.description = "Another description"
    edited.save()

    assert _fresh(topo).data_version == version
    assert _fresh(topo).squeezed_datafile_is_current()


@pytest.mark.django_db
def test_an_update_of_the_squeezed_datafile_after_an_edit_is_current_again():
    topo = Topography1DFactory(unit="um")
    edited = _fresh(topo)
    version = edited.data_version
    edited.unit = "nm"
    edited.save()

    _fresh(topo).refresh_cache()

    assert (_fresh(topo).data_version, _fresh(topo).derived_version) == (
        version + 1,
        version + 1,
    )
    assert _reads_squeezed(topo)
    assert _fresh(topo).read().unit == "nm"


@pytest.mark.django_db
def test_a_new_name_keeps_the_squeezed_datafile():
    topo = Topography1DFactory()
    edited = _fresh(topo)
    edited.name = "renamed"
    edited.save()

    assert _fresh(topo).squeezed_datafile_is_current()


@pytest.mark.django_db
def test_another_version_of_the_step_is_reprocessed_but_still_read():
    """A SurfaceTopography upgrade, say: `read` keeps the file until
    `reprocess_outdated` has renewed it, which then announces the change."""
    topo = Topography1DFactory()

    with mock.patch.object(SqueezedStep, "version", "3-st0"):
        assert topo in outdated_topographies()
        assert _fresh(topo).squeezed_datafile_is_current()
        assert _reads_squeezed(topo)


@pytest.mark.parametrize(
    "complete,wrote,written,before,after",
    [
        # A whole run's files are of the version it reports, or unknown
        (True, True, 3, 2, 3),
        (True, True, 1, 2, 1),
        (True, True, None, 2, 0),
        # So they are if all its steps failed: the folder holds what it should
        (True, False, 3, 2, 3),
        # A rerun of single steps keeps the others' files: the folder is of
        # the older version
        (False, True, 3, 2, 2),
        (False, True, 2, 3, 2),
        (False, True, None, 3, 0),
        # A rerun that wrote nothing changes nothing
        (False, False, None, 3, 3),
    ],
)
@pytest.mark.django_db
def test_the_version_of_the_derived_files_after_a_result(
    complete, wrote, written, before, after
):
    topo = _fresh(Topography1DFactory())
    entry = {"version": SqueezedStep.version}
    if wrote:
        entry["files"] = [
            {"filename": "squeezed.nc", "key": "run/squeezed.nc", "size": 1}
        ]
    else:
        entry["error"] = "failed"

    result = InspectionResult(
        derived={SqueezedStep.name: entry}, complete=complete, data_version=written
    )

    assert topo._derived_version_after(result, before) == after


@pytest.mark.django_db
def test_a_run_hands_back_the_version_it_was_given():
    topo = Topography1DFactory(unit="um")
    edited = _fresh(topo)
    version = edited.data_version
    edited.unit = "nm"
    edited.save()

    topo = _fresh(topo)
    request = topo.processing_request(topo.processing_folder("run"))
    assert request.data_version == version + 1
    assert request.model_dump(mode="json")["data_version"] == version + 1


@pytest.mark.django_db
def test_a_run_of_an_older_version_leaves_the_files_out_of_date():
    """Dispatched before an edit that did not supersede it, say."""
    topo = Topography1DFactory()
    Topography.objects.filter(pk=topo.pk).update(data_version=5)

    _fresh(topo).refresh_cache()
    assert _fresh(topo).derived_version == 5

    with mock.patch.object(Topography, "_persisted_data_version", return_value=4):
        _fresh(topo).refresh_cache()

    assert _fresh(topo).derived_version == 4
    assert not _fresh(topo).squeezed_datafile_is_current()
    assert topo in outdated_topographies()


@pytest.mark.django_db
def test_an_edit_makes_every_derived_file_stale_until_processed_as_a_whole():
    topo = Topography1DFactory(unit="um")
    edited = _fresh(topo)
    version = edited.data_version
    edited.unit = "nm"
    edited.save()

    # Renewing single files leaves the others as they were before the edit
    _fresh(topo).make_squeezed()
    _fresh(topo).make_thumbnail()
    assert _fresh(topo).derived_version == version

    _fresh(topo).refresh_cache()
    assert _fresh(topo).derived_version == version + 1


@pytest.mark.django_db
def test_a_squeezed_datafile_that_failed_to_be_written_is_not_read():
    topo = Topography1DFactory()

    with mock.patch.object(SqueezedStep, "write", side_effect=RuntimeError("no")):
        _fresh(topo).refresh_cache()

    assert _fresh(topo).derived_file("squeezed.nc") is None
    # The other files are current; there is no squeezed datafile to read
    assert _fresh(topo).derived_files_are_current()
    assert not _fresh(topo).squeezed_datafile_is_current()
    assert not _reads_squeezed(topo)


@pytest.mark.django_db
def test_files_renewed_alone_keep_the_derived_files_current():
    topo = Topography1DFactory()

    _fresh(topo).make_thumbnail()

    assert _fresh(topo).derived_files_are_current()
    assert _fresh(topo).squeezed_datafile_is_current()


@pytest.mark.django_db
def test_a_squeezed_datafile_renewed_alone_is_read():
    """`make_squeezed` reads the measurement with its parameters as they are,
    so the file it writes is current."""
    topo = _fresh(Topography1DFactory())

    topo.make_squeezed()

    assert _fresh(topo).squeezed_datafile_is_current()
    assert _reads_squeezed(topo)


@pytest.mark.django_db
def test_a_squeezed_datafile_of_data_handed_in_is_not_read():
    """Data of unknown provenance: its file is not trusted to be current."""
    topo = _fresh(Topography1DFactory())

    topo.make_squeezed(st_topo=topo.read(allow_squeezed=False))

    assert not _fresh(topo).squeezed_datafile_is_current()
    assert not _reads_squeezed(topo)


@pytest.mark.django_db
def test_a_measurement_loaded_before_reprocessing_follows_a_current_file():
    """A reader whose file reprocessing has replaced and deleted reads the one
    that replaced it."""
    stale = _fresh(Topography1DFactory())
    old = stale.derived_file("squeezed.nc").pk

    _fresh(stale).make_squeezed()
    new = _fresh(stale).derived_file("squeezed.nc").pk
    assert new != old
    Manifest.objects.filter(pk=old).delete()

    with mock.patch(
        "topobank.manager.models.get_topography_reader",
        wraps=models.get_topography_reader,
    ) as reader:
        stale.read()
    current = _fresh(stale).derived_file("squeezed.nc").file.name
    assert [call.args[0].name for call in reader.call_args_list] == [current]


@pytest.mark.django_db
def test_a_measurement_loaded_before_an_edit_does_not_follow_a_stale_file():
    stale = _fresh(Topography1DFactory())
    stale.derived_file("squeezed.nc").delete()
    Topography.objects.filter(pk=stale.pk).update(derived_version=0)

    assert stale._read_squeezed() == (None, None)


@pytest.mark.django_db
def test_a_copy_has_no_squeezed_datafile_until_processed():
    topo = Topography1DFactory()

    copy = topo.deepcopy(SurfaceFactory(created_by=topo.surface.created_by))

    assert not copy.squeezed_datafile_is_current()
