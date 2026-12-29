"""
Tests for issue #1265: results computed before a measurement changed must not
be reused.

Changing e.g. the instrument parameters of a measurement increments its data
version and its dataset's, which outdates every related WorkflowResult: they
were computed for another version (#1469). They are not deleted, so that the
custodian can remove them after a delay. Submitting the workflow again and
looking up the latest results must then skip the outdated rows; otherwise users
who had computed a result before the change keep seeing it, while users who
had not get a fresh one.
"""

import pytest
from django.db.models import F
from django.utils import timezone

from topobank.analysis.models import Workflow, WorkflowResult
from topobank.analysis.workflows import SurfaceSet
from topobank.manager.models import Surface, Topography
from topobank.testing.factories import SurfaceFactory, Topography2DFactory


def _measurement_changed(topography):
    """What an edit of the measurement, or a run that finds its data changed,
    does: a new data version of the measurement and of its dataset."""
    Topography.objects.filter(pk=topography.pk).update(
        data_version=F("data_version") + 1, data_changed_at=timezone.now()
    )
    Surface.bump_data_version(topography.surface_id)


def _current(**kwargs):
    return WorkflowResult.objects.filter(WorkflowResult.current_q(), **kwargs)


@pytest.fixture
def topography(user_alice):
    return Topography2DFactory(surface=SurfaceFactory(created_by=user_alice))


@pytest.fixture
def successful_result(test_workflow, user_alice, topography):
    wr = WorkflowResult.objects.create(
        workflow_name=test_workflow.name,
        subject_topography=topography,
        kwargs=test_workflow.clean_kwargs(None),
        created_by=user_alice,
        task_state=WorkflowResult.SUCCESS,
        task_start_time=timezone.now(),
    )
    wr.permissions.grant_for_user(user_alice, "edit")
    return wr


@pytest.mark.django_db
def test_submit_reuses_current_result(
    test_workflow, user_alice, topography, successful_result
):
    # Sanity check for the tests below: without a change, the result is reused
    result = test_workflow.submit(user_alice, topography)
    assert result.pk == successful_result.pk


@pytest.mark.django_db
def test_submit_recomputes_after_measurement_changed(
    test_workflow, user_alice, topography, successful_result
):
    _measurement_changed(topography)
    assert successful_result.is_outdated

    result = test_workflow.submit(user_alice, topography)

    assert result.pk != successful_result.pk
    assert not result.is_outdated
    # The outdated result is left for the custodian to delete later
    assert WorkflowResult.objects.filter(pk=successful_result.pk).exists()

    # ...and the new result is the one reused from now on
    assert test_workflow.submit(user_alice, topography).pk == result.pk


@pytest.mark.django_db
def test_submit_for_surfaces_recomputes_after_measurement_changed(
    test_workflow, user_alice, topography
):
    surface = topography.surface
    surface_set = SurfaceSet(surfaces=[surface.id])
    wr = WorkflowResult.objects.create(
        workflow_name=test_workflow.name,
        subject_hash=surface_set.subject_hash,
        kwargs=test_workflow.clean_kwargs(None),
        owned_by_id=surface.owned_by_id,
        created_by=user_alice,
        task_state=WorkflowResult.SUCCESS,
        task_start_time=timezone.now(),
    )
    wr.surfaces.set([surface])
    assert test_workflow.submit_for_surfaces(user_alice, [surface]).pk == wr.pk

    _measurement_changed(topography)

    result = test_workflow.submit_for_surfaces(user_alice, [surface])
    assert result.pk != wr.pk
    assert WorkflowResult.objects.filter(pk=wr.pk).exists()


#
# Review of #1428
#


@pytest.mark.django_db
def test_deprecated_dependency_is_not_reused(two_topos, test_workflow):
    """A parent submitted after its dependencies were invalidated must not be
    built on their stale results."""
    from topobank.analysis.tasks import prepare_dependency_tasks
    from topobank.testing.factories import TopographyAnalysisFactory

    topography = Topography.objects.first()
    parent = TopographyAnalysisFactory.create(
        subject_topography=topography,
        workflow_name="topobank.testing.test2",
        kwargs=Workflow(name="topobank.testing.test2").get_default_kwargs(),
        result=None,
        task_state=WorkflowResult.PENDING,
    )
    dependencies = parent.function.get_dependencies(parent)

    def prepare():
        return prepare_dependency_tasks(
            dependencies, force=False, user=parent.created_by, parent=parent
        )

    _, scheduled = prepare()
    first = {dep.pk for dep in scheduled.values()}
    WorkflowResult.objects.filter(pk__in=first).update(task_state=WorkflowResult.SUCCESS)

    # Finished dependencies are reused ...
    finished, scheduled = prepare()
    assert {dep.pk for dep in finished.values()} == first and not scheduled

    # ... but not once the measurement changed
    _measurement_changed(topography)
    finished, scheduled = prepare()
    assert not finished
    assert len(scheduled) == 2
    assert not first & {dep.pk for dep in scheduled.values()}
