"""Whether a measurement's derived files are current, and when `Topography.read`
may use the squeezed datafile (#1438).

That is decided where the files change: a run that wrote them all with the
measurement's data parameters marks them current, an edit of these parameters
marks them stale (`Topography.derived_current`). Every reader checks that (e.g.
`squeezed_datafile_is_current`); the step versions only decide what
`reprocess_outdated` renews.
"""

from unittest import mock

import pytest

from topobank_file_processing.schemas import InspectionResult

from topobank.files.models import Manifest
from topobank.manager import models
from topobank.manager.models import Topography
from topobank.manager.reprocessing import outdated_topographies
from topobank.manager.steps import SqueezedStep
from topobank.testing.factories import (
    SurfaceFactory,
    Topography1DFactory,
    Topography2DFactory,
)


def _fresh(topo):
    return Topography.objects.get(pk=topo.pk)


def _reads_squeezed(topo):
    """Whether `read` takes the heights from the squeezed datafile."""
    topo = _fresh(topo)
    with mock.patch.object(
        Topography, "_read_squeezed", wraps=topo._read_squeezed
    ) as read_squeezed:
        topo.read()
    return read_squeezed.called


@pytest.mark.django_db
def test_a_processed_measurement_is_read_from_its_squeezed_datafile():
    topo = Topography1DFactory()

    assert _fresh(topo).derived_current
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
def test_an_edit_of_any_data_field_makes_the_squeezed_datafile_stale(name, value):
    topo = Topography2DFactory(size_x=1, size_y=1)
    assert _fresh(topo).squeezed_datafile_is_current()
    assert getattr(topo, name) != value

    edited = _fresh(topo)
    setattr(edited, name, value)
    edited.save()

    assert not _fresh(topo).derived_current
    assert topo in outdated_topographies()


def test_the_edits_tested_are_those_of_every_data_field():
    from topobank_file_processing.schemas import InspectionParameters

    # `kind` is found by the inspection and never edited
    assert set(InspectionParameters.DATA_FIELDS) - {"kind"} == {
        "data_source",
        "size_x",
        "size_y",
        "unit",
        "height_scale",
        "is_periodic",
        "fill_undefined_data_mode",
        "detrend_mode",
    }
    assert set(InspectionParameters.DATA_FIELDS) - {"kind"} <= set(
        Topography._significant_fields
    )


@pytest.mark.django_db
def test_an_update_of_the_squeezed_datafile_after_an_edit_is_current_again():
    topo = Topography1DFactory(unit="um")
    edited = _fresh(topo)
    edited.unit = "nm"
    edited.save()

    _fresh(topo).refresh_cache()

    assert _fresh(topo).squeezed_datafile_is_current()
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
    "complete,wrote,digest,before,after",
    [
        # A whole run makes them current if it wrote with the parameters
        (True, True, "mine", False, True),
        (True, True, "other", True, False),
        (True, True, None, True, False),
        # So it does if all its steps failed: the folder holds what it should
        (True, False, "mine", False, True),
        # A rerun of single steps keeps the others' files: it cannot make
        # them current, and makes them stale unless it wrote with the
        # parameters
        (False, True, "mine", False, False),
        (False, True, "mine", True, True),
        (False, True, "other", True, False),
        (False, True, None, True, False),
        # A rerun that wrote nothing changes nothing
        (False, False, None, True, True),
        (False, False, None, False, False),
    ],
)
@pytest.mark.django_db
def test_which_results_make_the_derived_files_current(
    complete, wrote, digest, before, after
):
    topo = _fresh(Topography1DFactory())
    entry = {"version": SqueezedStep.version}
    if wrote:
        entry["files"] = [{"filename": "squeezed.nc"}]
    else:
        entry["error"] = "failed"
    if digest == "mine":
        digest = topo.inspection_parameters().data_digest()

    result = InspectionResult(
        derived={SqueezedStep.name: entry}, complete=complete, data_digest=digest
    )

    assert topo._derived_written(result, before) is after


@pytest.mark.django_db
def test_an_edit_makes_every_derived_file_stale_until_processed_as_a_whole():
    topo = Topography1DFactory(unit="um")
    edited = _fresh(topo)
    edited.unit = "nm"
    edited.save()

    # Renewing single files leaves the others as they were before the edit
    _fresh(topo).make_squeezed()
    _fresh(topo).make_thumbnail()
    assert not _fresh(topo).derived_current

    _fresh(topo).refresh_cache()
    assert _fresh(topo).derived_current


@pytest.mark.django_db
def test_a_squeezed_datafile_that_failed_to_be_written_is_not_read():
    topo = Topography1DFactory()

    with mock.patch.object(SqueezedStep, "write", side_effect=RuntimeError("no")):
        _fresh(topo).refresh_cache()

    assert _fresh(topo).derived_file("squeezed.nc") is None
    # The other files are current; there is no squeezed datafile to read
    assert _fresh(topo).derived_current
    assert not _fresh(topo).squeezed_datafile_is_current()
    assert not _reads_squeezed(topo)


@pytest.mark.django_db
def test_files_renewed_alone_keep_the_derived_files_current():
    topo = Topography1DFactory()

    _fresh(topo).make_thumbnail()

    assert _fresh(topo).derived_current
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
    Topography.objects.filter(pk=stale.pk).update(derived_current=False)

    assert stale._read_squeezed() == (None, None)


@pytest.mark.django_db
def test_a_copy_has_no_squeezed_datafile_until_processed():
    topo = Topography1DFactory()

    copy = topo.deepcopy(SurfaceFactory(created_by=topo.surface.created_by))

    assert not copy.squeezed_datafile_is_current()
