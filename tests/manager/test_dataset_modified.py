"""
A dataset counts as modified when its measurements are: lists order datasets by
`Surface.updated_at` and show it. Processing a measurement is nobody's change
and leaves the date alone.
"""

import threading
from datetime import datetime, timezone
from unittest import mock

import pytest
from django.db import connection, transaction
from django.db.models.signals import pre_save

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
def committed(django_capture_on_commit_callbacks):
    """Runs what a block leaves for the commit of its transaction, as a save
    of single fields does with modifying the dataset; without a transaction
    that is done at once, but a test runs in one."""
    return lambda: django_capture_on_commit_callbacks(execute=True)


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
def test_editing_single_fields_modifies_the_dataset(surface, topo, committed):
    topo.name = "Another name"
    with committed():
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
def test_removing_and_restoring_a_measurement_modify_the_dataset(
    surface, topo, committed
):
    # Both save single fields
    with committed():
        topo.lazy_delete(deleted_by=UserFactory())
    assert _modified(surface)

    _age(surface)
    with committed():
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


@pytest.fixture
def moved(surface, topo):
    """A measurement that moved after `stale` was loaded: the instance that was
    loaded before the move, the dataset it left and the one it is in."""
    stale = Topography.objects.get(pk=topo.pk)
    destination = SurfaceFactory(created_by=surface.created_by)
    topo = Topography.objects.get(pk=topo.pk)
    topo.surface = destination
    topo.save()
    _age(surface, destination)
    return stale, surface, destination


@pytest.mark.django_db
def test_a_save_that_leaves_the_dataset_alone_modifies_the_one_it_is_in(
    surface, topo, committed
):
    """Whatever dataset the instance carries."""
    unrelated = SurfaceFactory(created_by=surface.created_by)
    _age(surface, unrelated)
    topo = Topography.objects.get(pk=topo.pk)
    topo.surface = unrelated
    topo.name = "Another name"
    with committed():
        topo.save(update_fields=["name"])
    assert Topography.objects.get(pk=topo.pk).surface_id == surface.pk
    assert _modified(surface)
    assert not _modified(unrelated)


@pytest.mark.django_db
def test_editing_single_fields_of_a_moved_measurement(moved, committed):
    stale, left, destination = moved
    stale.name = "Another name"
    with committed():
        stale.save(update_fields=["name"])
    assert _modified(destination)
    assert not _modified(left)


@pytest.mark.django_db
def test_editing_single_fields_of_a_measurement_that_moves_during_the_save(
    surface, topo, committed
):
    """A move that commits after the save read the row and before it writes it:
    the edit is written to the measurement in the dataset it moved to."""
    destination = SurfaceFactory(created_by=surface.created_by)
    _age(surface, destination)
    topo = Topography.objects.get(pk=topo.pk)

    def move(sender, instance, **kwargs):
        # `pre_save` is sent between the save's read of the row and its
        # write. An update of the row alone, so that only the save under test
        # can have modified a dataset
        Topography.all_objects.filter(pk=instance.pk).update(surface=destination)

    pre_save.connect(move, sender=Topography)
    try:
        topo.name = "Another name"
        with committed():
            topo.save(update_fields=["name"])
    finally:
        pre_save.disconnect(move, sender=Topography)

    stored = Topography.objects.get(pk=topo.pk)
    assert (stored.name, stored.surface_id) == ("Another name", destination.pk)
    assert _modified(destination)
    assert not _modified(surface)


@pytest.mark.django_db(transaction=True)
def test_editing_single_fields_in_a_transaction_leaves_the_dataset_unlocked():
    """The save locks the measurement's row. Its dataset is not locked after
    it, which a reorder that holds the dataset and waits for the measurement
    would deadlock with, but modified when the transaction is committed."""
    surface = SurfaceFactory()
    topo = Topography1DFactory(surface=surface)
    _age(surface)
    topo = Topography.objects.get(pk=topo.pk)
    locked = []

    def lock_the_dataset():
        # As a reorder does first; raises if the row is locked
        try:
            with transaction.atomic():
                locked.append(
                    Surface.all_objects.select_for_update(nowait=True)
                    .get(pk=surface.pk)
                    .pk
                )
        finally:
            connection.close()

    with transaction.atomic():
        topo.measurement_date = LONG_AGO.date()
        topo.save(update_fields=["measurement_date"])
        thread = threading.Thread(target=lock_the_dataset)
        thread.start()
        thread.join()
        assert locked == [surface.pk]
        assert not _modified(surface)
    assert _modified(surface)


@pytest.mark.django_db
def test_moving_a_measurement_that_moved_meanwhile(moved):
    """A full save of the stale instance moves it back: out of the dataset the
    row is in, not the one the instance was loaded with."""
    stale, left, destination = moved
    stale.save()
    assert Topography.objects.get(pk=stale.pk).surface_id == left.pk
    assert _modified(destination)
    assert _modified(left)


@pytest.mark.django_db
def test_deleting_a_moved_measurement_modifies_the_dataset_it_is_in(moved):
    stale, left, destination = moved
    stale.delete()
    assert _modified(destination)
    assert not _modified(left)


@pytest.mark.django_db
def test_tagging_a_moved_measurement_modifies_the_dataset_it_is_in(moved):
    stale, left, destination = moved
    stale.tags.add("a-tag")
    assert _modified(destination)
    assert not _modified(left)


@pytest.mark.django_db
def test_tagging_a_moved_measurement_writes_only_the_dataset_it_is_in(moved):
    """The dataset it left is not written, so not locked: locking that one and
    then the other could deadlock with a move the other way."""
    stale, left, destination = moved
    with mock.patch.object(
        Surface, "update_search_vector", autospec=True
    ) as update_search_vector, mock.patch.object(
        Surface, "measurements_modified"
    ) as measurements_modified:
        stale.tags.add("a-tag")
    written = {call.args[0].pk for call in update_search_vector.call_args_list}
    written |= {pk for call in measurements_modified.call_args_list for pk in call.args}
    assert written == {destination.pk}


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
