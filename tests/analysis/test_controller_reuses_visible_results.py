"""
A result that reaches the user other than through a permission of its own
(through the anonymous user, say, as for a published dataset) is what
`Workflow.submit` hands back instead of starting an analysis. The controller
shows it, does not count it against its cap on starts, and so still gets to
the subjects after it.
"""

import pytest

from topobank.analysis.controller import AnalysisController
from topobank.analysis.models import WorkflowResult
from topobank.authorization import get_anonymous_user
from topobank.testing.factories import (
    SurfaceFactory,
    Topography1DFactory,
    UserFactory,
)


@pytest.fixture
def owner_and_viewer():
    return UserFactory(), UserFactory()


def _topography(owner, viewer):
    surface = SurfaceFactory(created_by=owner)
    surface.grant_permission(viewer)
    return Topography1DFactory(surface=surface)


def _public_result(owner, topography, workflow, kwargs=None):
    """A result of ``owner`` that everyone may view."""
    result = workflow.submit(owner, topography, kwargs=kwargs)
    result.permissions.grant_for_user(get_anonymous_user(), "view")
    return result


@pytest.mark.django_db
def test_a_visible_result_is_shown_and_not_submitted(owner_and_viewer, test_workflow):
    owner, viewer = owner_and_viewer
    topography = _topography(owner, viewer)
    public = _public_result(owner, topography, test_workflow)
    nb_results = WorkflowResult.objects.count()

    controller = AnalysisController(
        viewer, subjects=[topography], workflow=test_workflow
    )
    assert len(controller) == 0  # not a result the viewer holds a permission on
    controller.trigger_missing_analyses()

    assert [result.id for result in controller.get()] == [public.id]
    assert controller.subjects_without_analysis_results == []
    assert WorkflowResult.objects.count() == nb_results


@pytest.mark.django_db
def test_repeated_calls_reach_the_subjects_after_visible_results(
    owner_and_viewer, test_workflow, monkeypatch
):
    """Visible results used to count as starts: with as many of them as the
    cap allows, no call ever got to the subjects after them."""
    monkeypatch.setattr(AnalysisController, "max_nb_triggered", 1)
    owner, viewer = owner_and_viewer
    with_public = [_topography(owner, viewer) for _ in range(2)]
    for topography in with_public:
        _public_result(owner, topography, test_workflow)
    without = [_topography(owner, viewer) for _ in range(2)]
    subjects = with_public + without

    for _ in range(2):
        controller = AnalysisController(
            viewer, subjects=subjects, workflow=test_workflow
        )
        controller.trigger_missing_analyses()

    started = WorkflowResult.objects.filter(
        created_by=viewer, subject_topography__in=without
    )
    assert started.count() == 2
    assert len(controller) == 4
    assert controller.subjects_without_analysis_results == []


@pytest.mark.django_db
def test_a_visible_result_with_other_parameters_is_not_reused(
    owner_and_viewer, test_workflow
):
    owner, viewer = owner_and_viewer
    topography = _topography(owner, viewer)
    public = _public_result(owner, topography, test_workflow, kwargs=dict(a=2))

    controller = AnalysisController(
        viewer, subjects=[topography], workflow=test_workflow
    )
    controller.trigger_missing_analyses()

    (result,) = controller.get()
    assert result.id != public.id
    assert result.created_by == viewer
    assert result.kwargs == dict(a=1, b="foo")


@pytest.mark.django_db
def test_a_failed_visible_result_is_not_reused(owner_and_viewer, test_workflow):
    owner, viewer = owner_and_viewer
    topography = _topography(owner, viewer)
    public = _public_result(owner, topography, test_workflow)
    WorkflowResult.objects.filter(pk=public.pk).update(
        task_state=WorkflowResult.FAILURE
    )

    controller = AnalysisController(
        viewer, subjects=[topography], workflow=test_workflow
    )
    controller.trigger_missing_analyses()

    (result,) = controller.get()
    assert result.created_by == viewer
    assert result.task_state == WorkflowResult.PENDING


@pytest.mark.django_db
def test_an_invisible_result_is_not_reused(owner_and_viewer, test_workflow):
    """The owner's own result, not shared: the viewer gets one of its own."""
    owner, viewer = owner_and_viewer
    topography = _topography(owner, viewer)
    own = test_workflow.submit(owner, topography)

    controller = AnalysisController(
        viewer, subjects=[topography], workflow=test_workflow
    )
    controller.trigger_missing_analyses()

    (result,) = controller.get()
    assert result.id != own.id
    assert result.created_by == viewer
