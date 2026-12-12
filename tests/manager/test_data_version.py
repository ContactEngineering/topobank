"""What a measurement's data version (`Topography.data_version`) and the version
of its derived files (`derived_version`) are in the less common cases: stale or
edited instances, and inspections that find other values without replacing
the files."""

import pytest
from topobank_file_processing.schemas import InspectionResult

from topobank.manager.models import Topography
from topobank.testing.factories import Topography1DFactory


def _fresh(topo):
    return Topography.objects.get(pk=topo.pk)


def _request(topo):
    return topo.processing_request(topo.processing_folder("run"))


@pytest.mark.django_db
def test_an_instance_loaded_before_another_edit_gives_runs_no_version():
    """It saved an edit of its own, which brought its version up to date, but
    it still has the other instance's change undone."""
    topo = Topography1DFactory(unit="um")
    stale = _fresh(topo)
    version = stale.data_version
    other = _fresh(topo)
    other.detrend_mode = "curvature"
    other.save()

    stale.unit = "nm"
    stale.save(update_fields=["unit"])

    assert stale.data_version == version + 2
    assert _request(stale).data_version is None
    stale.refresh_cache()
    assert not _fresh(topo).derived_files_are_current()
    # An instance with the parameters of the row has its version
    assert _request(_fresh(topo)).data_version == version + 2


@pytest.mark.django_db
def test_unsaved_edits_give_runs_and_reruns_no_version():
    topo = _fresh(Topography1DFactory(unit="um"))
    topo.unit = "nm"

    assert _request(topo).data_version is None
    topo.make_squeezed()
    assert not _fresh(topo).derived_files_are_current()
    assert not _fresh(topo).squeezed_datafile_is_current()


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.django_db
def test_other_values_found_without_new_files_are_a_new_version(failed):
    """A failed inspection, or one that found the metadata incomplete, keeps the
    derived files, which were computed from the values before."""
    topo = _fresh(Topography1DFactory(unit="um"))
    version = topo.data_version
    assert topo.derived_version == version
    result = InspectionResult(fields={"unit": "mm"})
    topo._record(result, topo.processing_folder("run"), failed=failed)

    stored = _fresh(topo)
    assert stored.unit == "mm"
    assert (stored.data_version, stored.derived_version) == (version + 1, version)
    assert not stored.squeezed_datafile_is_current()


@pytest.mark.django_db
def test_the_same_values_found_again_keep_the_version():
    topo = _fresh(Topography1DFactory(unit="um"))
    version = topo.data_version

    topo._record(InspectionResult(fields={"unit": "um"}), topo.processing_folder("run"))

    assert _fresh(topo).data_version == version
    assert _fresh(topo).squeezed_datafile_is_current()
