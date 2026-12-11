"""
Restoring soft-deleted datasets and measurements (the recycle bin, #1024).

`restore` undoes `lazy_delete`: it clears exactly what the deletion stamped,
matched by the time of deletion, so that items deleted earlier on their own stay
deleted.
"""

import datetime

import pytest
from django.utils import timezone

import topobank.testing.workflows  # noqa: F401 - registers the test workflow
from topobank.analysis.models import WorkflowResult
from topobank.manager.models import RestoreError, Surface, Topography
from topobank.testing.factories import (
    SurfaceAnalysisFactory,
    SurfaceFactory,
    Topography1DFactory,
    TopographyAnalysisFactory,
    UserFactory,
)


def _reload(obj):
    return type(obj).all_objects.get(pk=obj.pk)


@pytest.mark.django_db
def test_restore_dataset_restores_its_measurements(settings):
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    surface.lazy_delete(deleted_by=user)

    surface = _reload(surface)
    assert surface.permanently_deleted_at == (
        surface.deleted_at + settings.TOPOBANK_DELETE_DELAY
    )

    surface.restore()

    surface = _reload(surface)
    topo = _reload(topo)
    assert surface.deleted_at is None and surface.deleted_by is None
    assert surface.permanently_deleted_at is None
    assert topo.deleted_at is None and topo.deleted_by is None
    assert Surface.objects.filter(pk=surface.pk).exists()
    assert Topography.objects.filter(pk=topo.pk).exists()


@pytest.mark.django_db
def test_restore_dataset_keeps_measurements_deleted_before_it():
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    early = Topography1DFactory(surface=surface, name="early")
    late = Topography1DFactory(surface=surface, name="late")
    early.lazy_delete(deleted_by=user)
    surface = _reload(surface)
    surface.lazy_delete(deleted_by=user)

    _reload(surface).restore()

    assert _reload(early).deleted_at is not None
    assert _reload(late).deleted_at is None


@pytest.mark.django_db
def test_restore_dataset_restores_results_deleted_with_it(test_workflow):
    """Results are stamped with the time of their container's deletion (by
    packages that cascade to them); only those are restored."""
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    surface_result = SurfaceAnalysisFactory(subject_surface=surface)
    topo_result = TopographyAnalysisFactory(subject_topography=topo)
    older_result = TopographyAnalysisFactory(subject_topography=topo)
    surface.lazy_delete(deleted_by=user)
    surface = _reload(surface)
    WorkflowResult.objects.filter(pk__in=[surface_result.pk, topo_result.pk]).update(
        deleted_at=surface.deleted_at, deleted_by=user
    )
    earlier = surface.deleted_at - datetime.timedelta(hours=1)
    WorkflowResult.objects.filter(pk=older_result.pk).update(deleted_at=earlier)

    surface.restore()

    assert WorkflowResult.objects.get(pk=surface_result.pk).deleted_at is None
    assert WorkflowResult.objects.get(pk=topo_result.pk).deleted_at is None
    assert WorkflowResult.objects.get(pk=older_result.pk).deleted_at == earlier


@pytest.mark.django_db
def test_restore_measurement():
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    topo.lazy_delete(deleted_by=user)
    assert not Topography.objects.filter(pk=topo.pk).exists()

    _reload(topo).restore()

    topo = _reload(topo)
    assert topo.deleted_at is None and topo.deleted_by is None
    assert Topography.objects.filter(pk=topo.pk).exists()


@pytest.mark.django_db
def test_restore_measurement_of_deleted_dataset_fails():
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    surface.lazy_delete(deleted_by=user)

    with pytest.raises(RestoreError, match="Restore the digital surface twin"):
        _reload(topo).restore()

    assert _reload(topo).deleted_at is not None


@pytest.mark.django_db
def test_restore_item_that_is_not_deleted_fails():
    surface = SurfaceFactory(created_by=UserFactory())
    topo = Topography1DFactory(surface=surface)

    with pytest.raises(RestoreError):
        surface.restore()
    with pytest.raises(RestoreError):
        topo.restore()


@pytest.mark.django_db
def test_deleting_or_restoring_a_measurement_outdates_dataset_analyses(test_workflow):
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    Topography1DFactory(surface=surface)
    average = SurfaceAnalysisFactory(subject_surface=surface)
    assert not WorkflowResult.objects.get(pk=average.pk).is_outdated

    topo.lazy_delete(deleted_by=user)
    assert WorkflowResult.objects.get(pk=average.pk).is_outdated

    # Computed again, without the measurement
    average = WorkflowResult.objects.get(pk=average.pk)
    average.record_data_versions()
    average.save(update_fields=["subject_data_version"])
    assert not WorkflowResult.objects.get(pk=average.pk).is_outdated

    _reload(topo).restore()
    assert WorkflowResult.objects.get(pk=average.pk).is_outdated


@pytest.mark.django_db
def test_restoring_a_dataset_leaves_the_analyses_restored_with_it_current(
    test_workflow,
):
    """Its data cannot have changed while it was deleted."""
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    average = SurfaceAnalysisFactory(subject_surface=surface)
    analysis = TopographyAnalysisFactory(subject_topography=topo)

    surface.lazy_delete(deleted_by=user)
    _reload(surface).restore()

    for result in (average, analysis):
        result = WorkflowResult.objects.get(pk=result.pk)
        assert result.deleted_at is None
        assert not result.is_outdated


@pytest.mark.django_db
def test_deleted_measurement_is_not_found_by_search():
    user = UserFactory()
    surface = SurfaceFactory(created_by=user, name="Plain")
    topo = Topography1DFactory(surface=surface, name="zirconia-sample")

    def found():
        return Surface.objects.filter(
            pk=surface.pk, search_vector="zirconia"
        ).exists()

    assert found()
    topo.lazy_delete(deleted_by=user)
    assert not found()
    _reload(topo).restore()
    assert found()


@pytest.mark.django_db
def test_permanently_deleted_at_of_measurement(settings):
    topo = Topography1DFactory(surface=SurfaceFactory(created_by=UserFactory()))
    assert topo.permanently_deleted_at is None
    topo.lazy_delete()
    topo = _reload(topo)
    assert topo.permanently_deleted_at == (
        topo.deleted_at + settings.TOPOBANK_DELETE_DELAY
    )
    assert topo.permanently_deleted_at > timezone.now()


@pytest.mark.django_db
def test_deleting_a_deleted_dataset_keeps_its_time_of_deletion():
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    surface.lazy_delete(deleted_by=user)
    first = _reload(surface).deleted_at

    # A second request, e.g. a repeated or concurrent DELETE, on a fresh copy
    _reload(surface).lazy_delete(deleted_by=UserFactory())

    surface = _reload(surface)
    assert surface.deleted_at == first
    assert surface.deleted_by == user
    surface.restore()
    assert _reload(topo).deleted_at is None
    assert Topography.objects.filter(pk=topo.pk).exists()


@pytest.mark.django_db
def test_restore_measurement_rereads_the_dataset_state():
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    topo.lazy_delete(deleted_by=user)
    # An instance loaded before the dataset was deleted
    stale = _reload(topo)
    _reload(surface).lazy_delete(deleted_by=user)

    with pytest.raises(RestoreError):
        stale.restore()
    assert _reload(topo).deleted_at is not None


@pytest.mark.django_db
def test_restore_dataset_rereads_its_state():
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    surface.lazy_delete(deleted_by=user)
    # Loaded while the dataset is deleted, before another copy restores it
    stale = _reload(surface)
    assert stale.deleted_at is not None
    _reload(surface).restore()

    # The stale copy still thinks the dataset is deleted
    with pytest.raises(RestoreError):
        stale.restore()


@pytest.mark.django_db
def test_deleting_a_deleted_measurement_keeps_its_time_of_deletion(test_workflow):
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    result = TopographyAnalysisFactory(subject_topography=topo)
    topo.lazy_delete(deleted_by=user)
    first = _reload(topo).deleted_at
    # Results deleted with the measurement carry its time of deletion
    WorkflowResult.objects.filter(pk=result.pk).update(deleted_at=first)

    _reload(topo).lazy_delete(deleted_by=UserFactory())

    topo = _reload(topo)
    assert topo.deleted_at == first
    assert topo.deleted_by == user
    topo.restore()
    assert Topography.objects.filter(pk=topo.pk).exists()
    assert WorkflowResult.objects.get(pk=result.pk).deleted_at is None


@pytest.mark.django_db
def test_restore_dataset_indexes_its_current_name():
    user = UserFactory()
    surface = SurfaceFactory(created_by=user, name="Old name")
    surface.lazy_delete(deleted_by=user)
    stale = _reload(surface)
    Surface.all_objects.filter(pk=surface.pk).update(name="Zirconia")

    stale.restore()

    assert Surface.objects.filter(
        pk=surface.pk, search_vector="zirconia"
    ).exists()


def _moved(topo):
    """Moves `topo` to a new dataset through another instance; returns it."""
    new_surface = SurfaceFactory(created_by=topo.surface.created_by)
    moved = _reload(topo)
    moved.surface = new_surface
    moved.save()
    return new_surface


@pytest.mark.django_db
def test_deleting_a_stale_instance_after_a_move_uses_the_current_dataset():
    from topobank.manager.models import measurements_changed

    topo = Topography1DFactory()
    stale = _reload(topo)
    stale.surface  # cached
    new_surface = _moved(topo)
    seen = []

    def receiver(sender, surface, **kwargs):
        seen.append(surface.pk)

    measurements_changed.connect(receiver, sender=Topography)
    try:
        stale.lazy_delete()
    finally:
        measurements_changed.disconnect(receiver, sender=Topography)

    assert seen == [new_surface.pk]
    assert _reload(topo).surface_id == new_surface.pk


@pytest.mark.django_db
def test_restoring_a_stale_instance_after_a_move_checks_the_current_dataset():
    topo = Topography1DFactory()
    old_surface = topo.surface
    stale = _reload(topo)
    stale.surface  # cached
    new_surface = _moved(topo)
    _reload(topo).lazy_delete()
    # The dataset the stale instance points at is deleted, the current one not
    _reload(old_surface).lazy_delete()

    stale.restore()

    assert Topography.objects.filter(pk=topo.pk, surface=new_surface).exists()
