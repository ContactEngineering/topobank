"""
Tests for invalidation and cleanup of surface-set (M2M) analyses (issue #1340).

Surface-set analyses store their subjects via the ``WorkflowResult.surfaces``
M2M and have ``subject_surface`` NULL. They record the data version of each of
their surfaces (``WorkflowResultSurface.data_version``, #1469), and are out of
date once one of the surfaces is of another version: where the data of one of
its measurements changes, and where a measurement is added or removed.
"""

import datetime

import pytest
from django.conf import settings
from django.db.models import F
from django.utils import timezone

from topobank.analysis.custodian import periodic_cleanup
from topobank.analysis.models import WorkflowResult, WorkflowResultSurface
from topobank.manager.models import Surface, Topography
from topobank.testing.factories import SurfaceFactory, Topography2DFactory


def _surface_set_analysis(test_workflow, user, surfaces):
    """Create a surface-set WorkflowResult over the given surfaces."""
    return test_workflow.submit_for_surfaces(user=user, surfaces=list(surfaces))


def _outdated(*analyses):
    return [WorkflowResult.objects.get(pk=a.pk).is_outdated for a in analyses]


@pytest.mark.django_db
def test_the_versions_of_the_surfaces_are_recorded(test_workflow, user_alice):
    s1 = SurfaceFactory(created_by=user_alice)
    s2 = SurfaceFactory(created_by=user_alice)
    Surface.bump_data_version(s2.pk)

    analysis = _surface_set_analysis(test_workflow, user_alice, [s1, s2])

    assert dict(
        WorkflowResultSurface.objects.filter(workflowresult=analysis).values_list(
            "surface_id", "data_version"
        )
    ) == {s1.pk: 1, s2.pk: 2}
    assert _outdated(analysis) == [False]


@pytest.mark.django_db
def test_a_changed_measurement_outdates_surface_set_analysis(test_workflow, user_alice):
    s1 = SurfaceFactory(created_by=user_alice)
    s2 = SurfaceFactory(created_by=user_alice)
    other = SurfaceFactory(created_by=user_alice)
    topo = Topography2DFactory(surface=s1)

    affected = _surface_set_analysis(test_workflow, user_alice, [s1, s2])
    unrelated = _surface_set_analysis(test_workflow, user_alice, [other])
    assert _outdated(affected, unrelated) == [False, False]

    # An edit of what the data is computed from
    edited = Topography.objects.get(pk=topo.pk)
    edited.fill_undefined_data_mode = Topography.FILL_UNDEFINED_DATA_MODE_HARMONIC
    edited.save()

    assert _outdated(affected, unrelated) == [True, False]


@pytest.mark.django_db
def test_new_measurement_outdates_surface_set_analysis(test_workflow, user_alice):
    s1 = SurfaceFactory(created_by=user_alice)
    other = SurfaceFactory(created_by=user_alice)

    affected = _surface_set_analysis(test_workflow, user_alice, [s1])
    unrelated = _surface_set_analysis(test_workflow, user_alice, [other])

    Topography2DFactory(surface=s1)

    assert _outdated(affected, unrelated) == [True, False]


@pytest.mark.django_db
def test_new_measurement_does_not_touch_unrelated_surface_analyses(
    test_workflow, user_alice
):
    """A new measurement must not outdate the analyses of other surfaces."""
    from topobank.testing.factories import SurfaceAnalysisFactory

    s1 = SurfaceFactory(created_by=user_alice)
    other = SurfaceFactory(created_by=user_alice)
    unrelated_surface_analysis = SurfaceAnalysisFactory(subject_surface=other)

    Topography2DFactory(surface=s1)

    assert _outdated(unrelated_surface_analysis) == [False]


@pytest.mark.django_db
@pytest.mark.parametrize("lazy", [False, True])
def test_deleted_topography_outdates_surface_set_analysis(
    test_workflow, user_alice, lazy
):
    s1 = SurfaceFactory(created_by=user_alice)
    other = SurfaceFactory(created_by=user_alice)
    topo = Topography2DFactory(surface=s1)

    affected = _surface_set_analysis(test_workflow, user_alice, [s1])
    unrelated = _surface_set_analysis(test_workflow, user_alice, [other])

    if lazy:
        topo.lazy_delete()
    else:
        topo.delete()

    assert _outdated(affected, unrelated) == [True, False]


@pytest.mark.django_db
def test_submitting_again_records_the_current_versions(test_workflow, user_alice):
    s1 = SurfaceFactory(created_by=user_alice)
    analysis = _surface_set_analysis(test_workflow, user_alice, [s1])
    Surface.bump_data_version(s1.pk)
    assert _outdated(analysis) == [True]

    WorkflowResult.objects.get(pk=analysis.pk).submit_again()

    assert _outdated(analysis) == [False]


def _changed(surface, ago):
    Surface.objects.filter(pk=surface.pk).update(
        data_version=F("data_version") + 1, data_changed_at=timezone.now() - ago
    )


@pytest.mark.django_db
def test_custodian_reaps_outdated_surface_set_analysis(test_workflow, user_alice):
    s1 = SurfaceFactory(created_by=user_alice)
    analysis = _surface_set_analysis(test_workflow, user_alice, [s1])
    assert analysis.subject_surface is None  # only reachable via the M2M

    _changed(s1, settings.TOPOBANK_ANALYSIS_DELETE_DELAY + datetime.timedelta(days=1))

    periodic_cleanup()

    assert not WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_custodian_keeps_recently_outdated_surface_set_analysis(
    test_workflow, user_alice
):
    s1 = SurfaceFactory(created_by=user_alice)
    analysis = _surface_set_analysis(test_workflow, user_alice, [s1])

    _changed(s1, datetime.timedelta(0))

    periodic_cleanup()

    assert WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_custodian_reaps_surface_set_analysis_deprecated_before_versions(
    test_workflow, user_alice
):
    """Results marked deprecated before the data versions were recorded are
    deleted on the schedule of their `deprecation_time`."""
    s1 = SurfaceFactory(created_by=user_alice)
    analysis = _surface_set_analysis(test_workflow, user_alice, [s1])

    WorkflowResult.objects.filter(pk=analysis.pk).update(
        deprecation_time=timezone.now()
        - settings.TOPOBANK_ANALYSIS_DELETE_DELAY
        - datetime.timedelta(days=1)
    )

    periodic_cleanup()

    assert not WorkflowResult.objects.filter(pk=analysis.pk).exists()
