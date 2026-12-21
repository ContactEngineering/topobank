"""The user-defined order of the measurements of a dataset (`position`)."""

import datetime
import importlib
import threading
import time

import pytest
from django.apps import apps
from django.db import DatabaseError, connection, transaction

from topobank.manager.models import Surface, Topography
from topobank.testing.factories import SurfaceFactory, Topography1DFactory

migration = importlib.import_module("topobank.manager.migrations.0096_topography_position")


def _names(surface):
    return list(surface.topography_set.values_list("name", flat=True))


@pytest.mark.django_db
def test_new_measurements_are_appended():
    surface = SurfaceFactory()
    topos = [Topography1DFactory(surface=surface, name=n) for n in "cab"]
    assert [t.position for t in topos] == [0, 1, 2]
    # Listed in the order of upload, not by name or measurement date
    Topography.objects.filter(pk=topos[0].pk).update(
        measurement_date=datetime.date(2030, 1, 1)
    )
    assert _names(surface) == ["c", "a", "b"]


@pytest.mark.django_db
def test_positions_are_per_dataset():
    surface1, surface2 = SurfaceFactory(), SurfaceFactory()
    Topography1DFactory(surface=surface1)
    Topography1DFactory(surface=surface1)
    assert Topography1DFactory(surface=surface2).position == 0


@pytest.mark.django_db
def test_a_measurement_created_with_its_id_is_appended():
    surface = SurfaceFactory()
    Topography1DFactory(surface=surface)
    topo = Topography1DFactory(surface=surface, pk=1000)
    assert topo.position == 1
    topo.refresh_from_db()
    assert topo.position == 1


@pytest.mark.django_db
def test_a_deleted_measurement_keeps_its_place():
    surface = SurfaceFactory()
    topo1 = Topography1DFactory(surface=surface)
    topo2 = Topography1DFactory(surface=surface)
    topo2.lazy_delete()
    # The next upload does not take the place of the deleted one
    assert Topography1DFactory(surface=surface).position == 2
    assert topo1.position == 0


@pytest.mark.django_db
def test_set_measurement_order():
    surface = SurfaceFactory()
    topos = [Topography1DFactory(surface=surface, name=n) for n in "312"]
    surface.set_measurement_order([topos[1], topos[2].pk, topos[0]])
    assert _names(surface) == ["1", "2", "3"]
    # Appended after the reordered ones
    assert Topography1DFactory(surface=surface, name="4").position == 3
    assert _names(surface) == ["1", "2", "3", "4"]


@pytest.mark.django_db
def test_reordering_keeps_the_places_of_deleted_measurements():
    surface = SurfaceFactory()
    a, b, c, d = [Topography1DFactory(surface=surface, name=n) for n in "abcd"]
    b.lazy_delete()
    c.lazy_delete()

    # The order as it is: restored measurements return to where they were
    surface.set_measurement_order([a, d])
    b.restore()
    c.restore()
    assert _names(surface) == ["a", "b", "c", "d"]


@pytest.mark.django_db
def test_reordered_measurements_fill_the_places_of_those_not_deleted():
    surface = SurfaceFactory()
    a, b, c, d = [Topography1DFactory(surface=surface, name=n) for n in "abcd"]
    b.lazy_delete()

    surface.set_measurement_order([d, c, a])
    assert _names(surface) == ["d", "c", "a"]
    b.restore()
    assert _names(surface) == ["d", "b", "c", "a"]


@pytest.mark.django_db
def test_reordering_separates_ties():
    surface = SurfaceFactory()
    a, b, c = [Topography1DFactory(surface=surface, name=n) for n in "abc"]
    # As concurrent uploads may leave them
    Topography.objects.filter(pk__in=[a.pk, b.pk]).update(position=0)

    surface.set_measurement_order([b, a, c])

    assert sorted(
        Topography.objects.filter(surface=surface).values_list("position", flat=True)
    ) == [0, 1, 2]
    assert _names(surface) == ["b", "a", "c"]


@pytest.mark.django_db
def test_a_copied_measurement_is_appended():
    source = Topography1DFactory(name="copied")
    assert source.position == 0
    surface = SurfaceFactory(created_by=source.created_by)
    for n in "abc":
        Topography1DFactory(surface=surface, name=n)

    copy = source.deepcopy(surface)

    assert copy.position == 3
    assert _names(surface) == ["a", "b", "c", "copied"]


@pytest.mark.django_db
def test_a_copied_dataset_keeps_the_order():
    surface = SurfaceFactory()
    a, b, c = [Topography1DFactory(surface=surface, name=n) for n in "abc"]
    surface.set_measurement_order([c, a, b])

    copy = surface.deepcopy()

    assert _names(copy) == ["c", "a", "b"]
    assert list(copy.topography_set.values_list("position", flat=True)) == [0, 1, 2]


@pytest.mark.django_db
def test_a_stale_save_keeps_the_order():
    surface = SurfaceFactory()
    topo1 = Topography1DFactory(surface=surface, name="a")
    topo2 = Topography1DFactory(surface=surface, name="b")
    surface.set_measurement_order([topo2, topo1])
    # Instances loaded before the reorder do not write their position back
    topo1.description = "edited"
    topo1.save()
    assert _names(surface) == ["b", "a"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "order",
    [
        lambda t, other: [t[0]],  # incomplete
        lambda t, other: [t[0], t[1], t[1]],  # duplicate
        lambda t, other: [t[0], t[1], other],  # from another dataset
        lambda t, other: [t[0], t[1], t[2]],  # includes a deleted one
        lambda t, other: [t[0], t[1], Topography(name="unsaved")],  # no id
    ],
)
def test_set_measurement_order_rejects_other_lists(order):
    surface = SurfaceFactory()
    topos = [Topography1DFactory(surface=surface, name=n) for n in "ab"]
    deleted = Topography1DFactory(surface=surface, name="c")
    deleted.lazy_delete()
    other = Topography1DFactory()
    with pytest.raises(ValueError):
        surface.set_measurement_order(order([*topos, deleted], other))
    assert _names(surface) == ["a", "b"]


@pytest.mark.django_db
def test_migration_numbers_measurements_as_listed_before():
    surface1, surface2 = SurfaceFactory(), SurfaceFactory()
    Topography1DFactory(surface=surface1, name="no-date", measurement_date=None)
    Topography1DFactory(
        surface=surface1, name="late", measurement_date=datetime.date(2020, 2, 1)
    )
    Topography1DFactory(
        surface=surface1, name="early", measurement_date=datetime.date(2020, 1, 1)
    )
    Topography1DFactory(
        surface=surface1, name="same-day", measurement_date=datetime.date(2020, 1, 1)
    )
    Topography1DFactory(surface=surface2, name="other")
    Topography.all_objects.update(position=0)

    migration.initialize_positions(apps, None)

    positions = dict(Topography.all_objects.values_list("name", "position"))
    assert positions == {
        "early": 0,
        "same-day": 1,
        "late": 2,
        "no-date": 3,
        "other": 0,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "update_fields",
    [None, ["surface"], ["surface_id"], ("surface",), {"surface"}],
)
def test_a_moved_measurement_is_appended(update_fields):
    source = SurfaceFactory()
    moved = Topography1DFactory(surface=source, name="moved")
    assert moved.position == 0
    target = SurfaceFactory(created_by=source.created_by)
    for name in "ab":
        Topography1DFactory(surface=target, name=name)

    moved = Topography.objects.get(pk=moved.pk)
    moved.surface = target
    moved.save(update_fields=update_fields)

    assert Topography.objects.get(pk=moved.pk).position == 2
    assert _names(target) == ["a", "b", "moved"]


def _in_thread(target):
    """Run `target` in a thread of its own, on a database connection of its
    own; returns the thread and the list that collects what it raised."""
    errors = []

    def run():
        try:
            target()
        except Exception as exc:  # pragma: no cover - surfaced by the tests
            errors.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def _wait_for_a_lock_wait(thread, errors, timeout=10):
    """Wait until another connection waits for a lock."""
    deadline = time.monotonic() + timeout
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            # The activity is read once per transaction unless cleared
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' "
                "AND datname = current_database() AND pid <> pg_backend_pid()"
            )
            if cursor.fetchone()[0]:
                return
            if not thread.is_alive():
                raise AssertionError(f"the thread ended without waiting: {errors}")
            time.sleep(0.05)
    raise AssertionError("no connection waits for a lock")


@pytest.mark.django_db(transaction=True)
def test_a_move_waits_for_a_reorder_of_its_source():
    """A reorder of the source holds the source's lock while it numbers the
    measurements it read; a move out of it must wait for it, or the reorder
    would write the measurement's old place over its new one."""
    source = SurfaceFactory()
    measurement = Topography1DFactory(surface=source)
    target = SurfaceFactory(created_by=source.created_by)
    Topography1DFactory(surface=target)

    def move():
        moving = Topography.objects.get(pk=measurement.pk)
        moving.surface = target
        moving.save(update_fields=["surface"])

    with transaction.atomic():
        # As `set_measurement_order` holds it
        Surface.all_objects.select_for_update().get(pk=source.pk)
        thread, errors = _in_thread(move)
        _wait_for_a_lock_wait(thread, errors)
        assert thread.is_alive()
    thread.join(timeout=30)

    assert not errors, errors
    moved = Topography.objects.get(pk=measurement.pk)
    assert (moved.surface_id, moved.position) == (target.pk, 1)


@pytest.mark.django_db(transaction=True)
def test_an_edit_does_not_hold_its_row_while_it_updates_the_dataset():
    """A save that neither creates nor moves the measurement commits its row
    before the dataset's search vector is updated: a reorder, which holds the
    dataset's lock and then writes the measurements, would otherwise deadlock
    with it."""
    surface = SurfaceFactory()
    measurement = Topography1DFactory(surface=surface)

    def edit():
        editing = Topography.objects.get(pk=measurement.pk)
        editing.description = "edited"
        editing.save(update_fields=["description"])

    with transaction.atomic():
        # As `set_measurement_order` holds it
        Surface.all_objects.select_for_update().get(pk=surface.pk)
        thread, errors = _in_thread(edit)
        # The edit waits for the dataset, to update its search vector
        _wait_for_a_lock_wait(thread, errors)
        try:
            Topography.all_objects.select_for_update(nowait=True).get(
                pk=measurement.pk
            )
        except DatabaseError:
            pytest.fail("the edit holds the measurement's row while it waits")
    thread.join(timeout=30)

    assert not errors, errors
    assert Topography.objects.get(pk=measurement.pk).description == "edited"


@pytest.mark.django_db(transaction=True)
def test_a_full_save_waits_for_a_reorder_of_its_dataset():
    """A full save writes the dataset, and so may move the measurement back to
    the one it was loaded in: whether it does is only known under the
    datasets' locks, which it waits for."""
    surface = SurfaceFactory()
    measurement = Topography1DFactory(surface=surface)

    def save():
        saving = Topography.objects.get(pk=measurement.pk)
        saving.description = "edited"
        saving.save()

    with transaction.atomic():
        # As `set_measurement_order` holds it
        Surface.all_objects.select_for_update().get(pk=surface.pk)
        thread, errors = _in_thread(save)
        _wait_for_a_lock_wait(thread, errors)
        # It waits before it writes anything
        assert Topography.objects.get(pk=measurement.pk).description != "edited"
    thread.join(timeout=30)
    assert not errors, errors
    assert Topography.objects.get(pk=measurement.pk).description == "edited"


@pytest.mark.django_db(transaction=True)
def test_a_move_that_commits_during_a_full_save_is_taken_back_to_the_end(mocker):
    """A move commits after the measurement was loaded and before its full
    save takes the locks under which it reads the row: the save writes the
    dataset it was loaded in back, which moves the measurement there again,
    so that it is appended to it rather than keeping the place it got in the
    other dataset. (No move can commit between that read and the write: the
    row and both datasets are locked by then.)"""
    source = SurfaceFactory()
    measurement = Topography1DFactory(surface=source, name="saved")
    Topography1DFactory(surface=source, name="other")
    target = SurfaceFactory(created_by=source.created_by)
    saving = Topography.objects.get(pk=measurement.pk)

    lock = Topography._lock_with_dataset
    moved = []

    def move_then_lock(self, *also):
        if not moved and self.pk == measurement.pk:
            # The move, committed by another writer before the save locks
            moved.append(True)
            Topography.all_objects.filter(pk=measurement.pk).update(
                surface=target, position=0
            )
        return lock(self, *also)

    mocker.patch.object(Topography, "_lock_with_dataset", move_then_lock)
    saving.save()

    assert moved
    row = Topography.all_objects.get(pk=measurement.pk)
    assert (row.surface_id, row.position) == (source.pk, 2)


@pytest.mark.django_db(transaction=True)
def test_locking_after_a_move_releases_the_dataset_it_locked_first():
    """`_lock_with_dataset` that finds the measurement moved under its locks
    tries again for the new dataset, and holds the old one's lock no longer:
    a reorder of it would otherwise wait for it in vain."""
    source = SurfaceFactory()
    measurement = Topography1DFactory(surface=source)
    target = SurfaceFactory(created_by=source.created_by)
    locked = threading.Event()
    release = threading.Event()
    result = {}

    def lock():
        with transaction.atomic():
            result["surface"] = Topography.objects.get(
                pk=measurement.pk
            )._lock_with_dataset()
            locked.set()
            release.wait(timeout=30)

    with transaction.atomic():
        Surface.all_objects.select_for_update().get(pk=source.pk)
        thread, errors = _in_thread(lock)
        # It read the source and waits for its lock; meanwhile the
        # measurement moves
        _wait_for_a_lock_wait(thread, errors)
        Topography.all_objects.filter(pk=measurement.pk).update(surface=target)
    try:
        assert locked.wait(timeout=30), errors
        assert result["surface"].pk == target.pk
        with transaction.atomic():
            try:
                Surface.all_objects.select_for_update(nowait=True).get(pk=source.pk)
            except DatabaseError:
                pytest.fail("the source is still locked")
    finally:
        release.set()
        thread.join(timeout=30)
    assert not errors, errors


@pytest.mark.django_db(transaction=True)
def test_a_hard_delete_waits_for_the_dataset_before_it_deletes_the_row():
    """The custodian removes a measurement marked for deletion for good while
    a reorder, which numbers that measurement too, holds its dataset's lock:
    the deletion locks the dataset before it deletes the measurement's row, in
    the order the reorder takes them. Without the tags handler, which updates
    the dataset's search vector before the row is deleted and would lock it
    too."""
    surface = SurfaceFactory()
    Topography1DFactory(surface=surface)
    doomed = Topography1DFactory(surface=surface)
    doomed.lazy_delete()
    from django.db.models.signals import m2m_changed

    from topobank.manager import signals

    m2m_changed.disconnect(
        signals.update_search_vector_on_topography_tags_change,
        sender=Topography.tags.through,
    )

    def delete():
        Topography.all_objects.get(pk=doomed.pk).delete()

    try:
        with transaction.atomic():
            # As `set_measurement_order` holds it
            Surface.all_objects.select_for_update().get(pk=surface.pk)
            thread, errors = _in_thread(delete)
            _wait_for_a_lock_wait(thread, errors)
            try:
                list(
                    Topography.all_objects.select_for_update(nowait=True).filter(
                        pk=doomed.pk
                    )
                )
            except DatabaseError:
                pytest.fail("the deletion holds the measurement's row while it waits")
        thread.join(timeout=30)
    finally:
        m2m_changed.connect(
            signals.update_search_vector_on_topography_tags_change,
            sender=Topography.tags.through,
        )
    assert not errors, errors
    assert not Topography.all_objects.filter(pk=doomed.pk).exists()
