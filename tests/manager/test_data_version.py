"""What a measurement's data version (`Topography.data_version`) and the version
of its derived files (`derived_version`) are in the less common cases: stale or
edited instances, inspections that find other values without replacing the
files, and the migration that introduced them."""

import importlib

import pytest
from django.apps import apps
from django.utils import timezone
from topobank_file_processing.schemas import InspectionResult

from topobank.manager.models import Topography
from topobank.testing.factories import Topography1DFactory

migration = importlib.import_module(
    "topobank.manager.migrations.0092_topography_data_version"
)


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
    other = _fresh(topo)
    other.detrend_mode = "curvature"
    other.save()

    stale.unit = "nm"
    stale.save(update_fields=["unit"])

    assert stale.data_version == 3
    assert _request(stale).data_version is None
    stale.refresh_cache()
    assert not _fresh(topo).derived_files_are_current()
    # An instance with the parameters of the row has its version
    assert _request(_fresh(topo)).data_version == 3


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
    result = InspectionResult(fields={"unit": "mm"})
    topo._record(result, topo.processing_folder("run"), failed=failed)

    stored = _fresh(topo)
    assert stored.unit == "mm"
    assert (stored.data_version, stored.derived_version) == (2, 1)
    assert not stored.squeezed_datafile_is_current()


@pytest.mark.django_db
def test_the_same_values_found_again_keep_the_version():
    topo = _fresh(Topography1DFactory(unit="um"))

    topo._record(InspectionResult(fields={"unit": "um"}), topo.processing_folder("run"))

    assert _fresh(topo).data_version == 1
    assert _fresh(topo).squeezed_datafile_is_current()


@pytest.mark.django_db
def test_the_migration_trusts_the_derived_files_of_announced_measurements():
    announced = Topography1DFactory()
    pending = Topography1DFactory()
    without_folder = Topography1DFactory()
    deleted = Topography1DFactory()
    Topography.objects.filter(pk=pending.pk).update(data_changed=True)
    Topography.objects.filter(pk=without_folder.pk).update(derived=None)
    Topography.all_objects.filter(pk=deleted.pk).update(deleted_at=timezone.now())
    # As the migration finds them: all of version 1, nothing known computed
    Topography.all_objects.all().update(data_version=1, derived_version=0)

    migration.mark_current(apps, None)

    versions = dict(
        Topography.all_objects.values_list("pk", "derived_version")
    )
    assert versions[announced.pk] == 1
    assert versions[pending.pk] == 0
    assert versions[without_folder.pk] == 0
    # The manager of the migration includes soft-deleted measurements
    assert versions[deleted.pk] == 1
