"""The user-defined order of the measurements of a dataset (`position`)."""

import datetime
import importlib

import pytest
from django.apps import apps

from topobank.manager.models import Topography
from topobank.testing.factories import SurfaceFactory, Topography1DFactory

migration = importlib.import_module("topobank.manager.migrations.0099_topography_position")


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
    [["surface"], ["surface_id"], ("surface",), {"surface"}],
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
