"""
Authorization contract of workflow submission.

`Workflow.submit` and `Workflow.submit_for_surfaces` do not check permissions:
the caller must have authorized the user for the subject (see #1347, #1466).
The REST API does so by leaving out subjects the user may not view; its tests
are in topobank-rest-api.
"""

import pytest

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
