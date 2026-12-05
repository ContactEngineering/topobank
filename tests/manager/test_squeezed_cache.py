"""When `Topography.read` may use the squeezed datafile (#1438)."""

from unittest import mock

import pytest

from topobank.manager.models import Topography
from topobank.manager.steps import SqueezedStep
from topobank.testing.factories import Topography1DFactory


def _record(topo):
    return topo.processing_steps.get(name=SqueezedStep.name)


def _reads_squeezed(topo):
    """Whether `read` takes the heights from the squeezed datafile."""
    topo = Topography.objects.get(pk=topo.pk)
    with mock.patch.object(
        Topography, "_read_squeezed", wraps=topo._read_squeezed
    ) as read_squeezed:
        topo.read()
    return read_squeezed.called


@pytest.mark.django_db
def test_a_processed_measurement_is_read_from_its_squeezed_datafile():
    topo = Topography1DFactory()

    record = _record(topo)
    assert record.version == SqueezedStep.version
    assert record.parameters_digest == topo.inspection_parameters().data_digest()
    assert topo.squeezed_datafile_is_current()
    assert _reads_squeezed(topo)


@pytest.mark.django_db
def test_an_edit_of_the_data_is_read_at_once():
    """Before the run that renews the squeezed datafile is recorded."""
    topo = Topography1DFactory(unit="um")
    before = topo.read()
    # As an edit leaves the row until the run it dispatches is recorded
    Topography.objects.filter(pk=topo.pk).update(unit="nm")
    topo = Topography.objects.get(pk=topo.pk)

    assert not topo.squeezed_datafile_is_current()
    assert not _reads_squeezed(topo)
    assert topo.read().unit == "nm"
    assert before.unit != "nm"


@pytest.mark.django_db
def test_a_new_name_keeps_the_squeezed_datafile():
    topo = Topography1DFactory()
    Topography.objects.filter(pk=topo.pk).update(name="renamed")

    assert Topography.objects.get(pk=topo.pk).squeezed_datafile_is_current()


@pytest.mark.django_db
def test_another_version_of_the_step_makes_the_squeezed_datafile_out_of_date():
    topo = Topography1DFactory()

    with mock.patch.object(SqueezedStep, "version", "3-st0"):
        assert not Topography.objects.get(pk=topo.pk).squeezed_datafile_is_current()


@pytest.mark.django_db
def test_files_of_unknown_parameters_are_not_read():
    """Written before the digest was recorded, say."""
    topo = Topography1DFactory()
    _record(topo).__class__.objects.filter(pk=_record(topo).pk).update(
        parameters_digest=""
    )

    assert not _reads_squeezed(topo)


def test_the_version_follows_surfacetopography():
    import SurfaceTopography

    assert SqueezedStep.version.endswith(SurfaceTopography.__version__)
    assert not SqueezedStep.required


@pytest.mark.django_db
def test_a_derived_folder_has_its_index():
    topo = Topography1DFactory()

    index = topo.derived.index()
    assert {item["filename"] for item in index["files"]} >= {
        "squeezed.nc",
        "thumbnail.jpeg",
    }
    assert index["parameters_digest"]
