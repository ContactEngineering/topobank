"""
A dataset counts as modified when its measurements are: lists order datasets by
`Surface.updated_at` and show it. Processing a measurement is nobody's change
and leaves the date alone.
"""

from datetime import datetime, timezone

import pytest

from topobank.manager.models import Surface, Topography
from topobank.testing.factories import (
    SurfaceFactory,
    Topography1DFactory,
    Topography2DFactory,
    UserFactory,
)

LONG_AGO = datetime(2020, 1, 1, tzinfo=timezone.utc)


def _age(*surfaces):
    """Set the datasets' modification date back; `update` leaves `auto_now` out."""
    Surface.all_objects.filter(pk__in=[s.pk for s in surfaces]).update(
        updated_at=LONG_AGO
    )


def _modified(surface):
    return Surface.all_objects.get(pk=surface.pk).updated_at > LONG_AGO


@pytest.fixture
def surface():
    return SurfaceFactory()


@pytest.fixture
def topo(surface):
    topo = Topography1DFactory(surface=surface)
    _age(surface)
    return topo


@pytest.mark.django_db
def test_adding_a_measurement_modifies_the_dataset(surface):
    _age(surface)
    Topography1DFactory(surface=surface)
    assert _modified(surface)


@pytest.mark.django_db
def test_editing_a_measurement_modifies_the_dataset(surface, topo):
    topo = Topography.objects.get(pk=topo.pk)
    topo.description = "Another description"
    topo.save()
    assert _modified(surface)


@pytest.mark.django_db
def test_editing_single_fields_modifies_the_dataset(surface, topo):
    topo.name = "Another name"
    topo.save(update_fields=["name"])
    assert _modified(surface)


@pytest.mark.django_db
def test_tagging_a_measurement_modifies_the_dataset(surface, topo):
    topo.tags.add("a-tag")
    assert _modified(surface)


@pytest.mark.django_db
def test_reordering_measurements_modifies_the_dataset(surface, topo):
    other = Topography1DFactory(surface=surface)
    _age(surface)
    surface.set_measurement_order([other, topo])
    assert _modified(surface)


@pytest.mark.django_db
def test_removing_and_restoring_a_measurement_modify_the_dataset(surface, topo):
    topo.lazy_delete(deleted_by=UserFactory())
    assert _modified(surface)

    _age(surface)
    Topography.all_objects.get(pk=topo.pk).restore()
    assert _modified(surface)


@pytest.mark.django_db
def test_deleting_a_measurement_for_good_modifies_the_dataset(surface, topo):
    topo.delete()
    assert not Topography.all_objects.filter(pk=topo.pk).exists()
    assert _modified(surface)


@pytest.mark.django_db
def test_moving_a_measurement_modifies_both_datasets(surface, topo):
    destination = SurfaceFactory(created_by=surface.created_by)
    _age(surface, destination)
    topo = Topography.objects.get(pk=topo.pk)
    topo.surface = destination
    topo.save()
    assert _modified(surface)
    assert _modified(destination)


@pytest.mark.django_db
def test_another_dataset_is_left_alone(surface, topo):
    other = SurfaceFactory()
    _age(other)
    topo.name = "Another name"
    topo.save()
    assert not _modified(other)


@pytest.mark.django_db
def test_processing_a_measurement_leaves_the_dataset_alone(surface):
    """The task columns and the files that processing derives are nobody's edit."""
    topo = Topography2DFactory(surface=surface)
    _age(surface)

    topo = Topography.objects.get(pk=topo.pk)
    topo.refresh_cache()
    assert not _modified(surface)

    topo.task_state = Topography.SUCCESS
    topo.save(update_fields=list(Topography.TASK_RESULT_FIELDS))
    topo.save(update_fields=list(Topography.PENDING_STATE_FIELDS))
    assert not _modified(surface)
