"""
Authorization contract of workflow submission.

`Workflow.submit` and `Workflow.submit_for_surfaces` do not check permissions:
the caller must have authorized the user for the subject (see #1347, #1466).
`AnalysisController`, the caller in topobank, does so by leaving out subjects
the user may not view.
"""

import pytest

from topobank.analysis.controller import AnalysisController
from topobank.analysis.models import WorkflowResult
from topobank.testing.factories import SurfaceFactory, Topography1DFactory


@pytest.fixture
def alices_topography(user_alice):
    return Topography1DFactory(surface=SurfaceFactory(created_by=user_alice))


@pytest.mark.django_db
def test_submit_does_not_authorize(user_bob, alices_topography, test_workflow):
    # The caller decides whether bob may submit for this subject; `submit`
    # records the submission without checking
    result = test_workflow.submit(user_bob, alices_topography)
    assert result.subject == alices_topography
    assert result.created_by == user_bob
    assert result.has_permission(user_bob, "edit")
    assert not alices_topography.has_permission(user_bob, "view")


@pytest.mark.django_db
@pytest.mark.parametrize("subject", ["topography", "surface"])
def test_controller_does_not_submit_for_subject_the_user_may_not_view(
    user_bob, alices_topography, test_workflow, subject
):
    subjects = (
        [alices_topography]
        if subject == "topography"
        else [alices_topography.surface]
    )
    controller = AnalysisController(user_bob, subjects=subjects, workflow=test_workflow)
    controller.trigger_missing_analyses()
    assert len(controller) == 0
    assert not WorkflowResult.objects.exists()


@pytest.mark.django_db
def test_controller_submits_for_subject_shared_for_viewing(
    user_bob, alices_topography, test_workflow
):
    alices_topography.surface.grant_permission(user_bob, "view")
    controller = AnalysisController(
        user_bob, subjects=[alices_topography], workflow=test_workflow
    )
    controller.trigger_missing_analyses()
    assert len(controller) == 1
    assert WorkflowResult.objects.get().created_by == user_bob
