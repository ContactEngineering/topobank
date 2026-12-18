"""
Functional tests for the analysis custodian (``topobank.analysis.custodian``).

The ``periodic_cleanup`` task does three things:

1. Hard-deletes unnamed workflow results that have a subject and are out of
   date, or whose ``deprecation_time`` is older than
   ``TOPOBANK_ANALYSIS_DELETE_DELAY`` (with or without a subject left).
2. Hard-deletes soft-deleted workflow results whose ``deleted_at`` is older
   than ``TOPOBANK_DELETE_DELAY`` — regardless of ``name`` or subject links.
3. Marks workflow results that are stuck in the ``PENDING`` state (no Celery
   task id) for more than a day as ``FAILURE``.
4. Marks workflow results whose task *was* dispatched (``task_id`` set) but
   that are still ``PENDING`` past ``TOPOBANK_ANALYSIS_PENDING_HORIZON`` as
   ``FAILURE`` - their message is gone and no worker will ever pick it up.

These tests assert the actual state transitions / deletions, including the
boundary cases that must be left untouched.
"""

import datetime
import uuid

import pytest
from django.conf import settings
from django.utils import timezone

from topobank.analysis import custodian
from topobank.analysis.custodian import periodic_cleanup
from topobank.analysis.models import WorkflowResult
from topobank.testing.factories import TopographyAnalysisFactory


def _set_unmanaged_fields(analysis, **fields):
    """Write fields that the ORM manages automatically (e.g. ``created_at``).

    ``queryset.update`` bypasses ``auto_now_add`` so we can backdate timestamps.
    """
    WorkflowResult.objects.filter(pk=analysis.pk).update(**fields)
    analysis.refresh_from_db()


# ---------------------------------------------------------------------------
# Cleanup of deprecated, unnamed results
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_deletes_long_deprecated_unnamed_result_with_subject():
    analysis = TopographyAnalysisFactory()
    assert analysis.name is None
    assert analysis.subject_topography is not None

    _set_unmanaged_fields(
        analysis,
        deprecation_time=timezone.now()
        - settings.TOPOBANK_ANALYSIS_DELETE_DELAY
        - datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert not WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_deletes_long_deprecated_results_one_of_which_has_no_permission_set():
    """A result without a permission set does not abort the batch (#1478)."""
    without = TopographyAnalysisFactory()
    other = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=without.pk).update(permissions=None)
    for analysis in (without, other):
        _set_unmanaged_fields(
            analysis,
            deprecation_time=timezone.now()
            - settings.TOPOBANK_ANALYSIS_DELETE_DELAY
            - datetime.timedelta(days=1),
        )
    assert without.permissions_id is None

    periodic_cleanup()

    assert not WorkflowResult.objects.filter(pk__in=[without.pk, other.pk]).exists()


@pytest.mark.django_db
def test_deletes_deprecated_result_linked_only_through_surfaces():
    # A result linked to several surfaces (and to no subject) used to show
    # up once per surface in the purge's join; it must be deleted once.
    analysis = TopographyAnalysisFactory()
    other = TopographyAnalysisFactory()
    analysis.surfaces.set(
        [analysis.subject_topography.surface, other.subject_topography.surface]
    )
    _set_unmanaged_fields(
        analysis,
        subject_topography=None,
        deprecation_time=timezone.now()
        - settings.TOPOBANK_ANALYSIS_DELETE_DELAY
        - datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert not WorkflowResult.objects.filter(pk=analysis.pk).exists()
    assert WorkflowResult.objects.filter(pk=other.pk).exists()


@pytest.mark.django_db
def test_deletes_set_result_whose_last_dataset_was_deleted_for_good():
    # Deleting the last dataset of a surface-set result marks it deprecated
    # and removes its last link; it has no subject left, and is still reaped
    analysis = TopographyAnalysisFactory()
    surface = analysis.subject_topography.surface
    analysis.surfaces.set([surface])
    _set_unmanaged_fields(analysis, subject_topography=None)

    surface.delete()
    analysis.refresh_from_db()
    assert analysis.deprecation_time is not None
    assert not analysis.surfaces.exists()
    _set_unmanaged_fields(
        analysis,
        deprecation_time=timezone.now()
        - settings.TOPOBANK_ANALYSIS_DELETE_DELAY
        - datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert not WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_keeps_named_set_result_whose_last_dataset_was_deleted_for_good():
    analysis = TopographyAnalysisFactory()
    surface = analysis.subject_topography.surface
    analysis.surfaces.set([surface])
    _set_unmanaged_fields(
        analysis, subject_topography=None, name="my-saved-analysis"
    )

    surface.delete()
    _set_unmanaged_fields(
        analysis,
        deprecation_time=timezone.now()
        - settings.TOPOBANK_ANALYSIS_DELETE_DELAY
        - datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_keeps_recently_deprecated_result():
    # Deprecated, but still inside the grace period -> must survive.
    analysis = TopographyAnalysisFactory()
    _set_unmanaged_fields(
        analysis,
        deprecation_time=timezone.now()
        - settings.TOPOBANK_ANALYSIS_DELETE_DELAY
        + datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_keeps_named_result_even_if_long_deprecated():
    # A named result is a saved/user-facing result and must never be auto-deleted.
    analysis = TopographyAnalysisFactory(name="my-saved-analysis")
    _set_unmanaged_fields(
        analysis,
        deprecation_time=timezone.now()
        - settings.TOPOBANK_ANALYSIS_DELETE_DELAY
        - datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_keeps_active_non_deprecated_result():
    # deprecation_time is NULL -> active result, never eligible for cleanup.
    analysis = TopographyAnalysisFactory()
    assert analysis.deprecation_time is None

    periodic_cleanup()

    assert WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_keeps_long_deprecated_result_that_was_recently_soft_deleted():
    # The retention window owns stamped rows: a deprecated result whose
    # container was just deleted must stay restorable until the window closes.
    analysis = TopographyAnalysisFactory()
    _set_unmanaged_fields(
        analysis,
        deprecation_time=timezone.now()
        - settings.TOPOBANK_ANALYSIS_DELETE_DELAY
        - datetime.timedelta(days=1),
        deleted_at=timezone.now()
        - settings.TOPOBANK_DELETE_DELAY
        + datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert WorkflowResult.objects.filter(pk=analysis.pk).exists()


# ---------------------------------------------------------------------------
# Cleanup of soft-deleted results
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_deletes_long_soft_deleted_result():
    analysis = TopographyAnalysisFactory()
    _set_unmanaged_fields(
        analysis,
        deleted_at=timezone.now()
        - settings.TOPOBANK_DELETE_DELAY
        - datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert not WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_keeps_recently_soft_deleted_result():
    # Soft-deleted, but still inside the retention window -> restorable.
    analysis = TopographyAnalysisFactory()
    _set_unmanaged_fields(
        analysis,
        deleted_at=timezone.now()
        - settings.TOPOBANK_DELETE_DELAY
        + datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_deletes_long_soft_deleted_named_result():
    # Unlike the deprecation clause, a name does not protect a soft-deleted
    # result: it was stamped because its container was deleted, and it goes
    # when the container's retention window closes.
    analysis = TopographyAnalysisFactory(name="my-saved-analysis")
    _set_unmanaged_fields(
        analysis,
        deleted_at=timezone.now()
        - settings.TOPOBANK_DELETE_DELAY
        - datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert not WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_deletes_long_soft_deleted_result_without_subject():
    # The deprecation clause requires a surviving subject link; the
    # soft-delete clause must not, or purged containers would strand their
    # results forever.
    analysis = TopographyAnalysisFactory()
    _set_unmanaged_fields(
        analysis,
        subject_topography=None,
        deleted_at=timezone.now()
        - settings.TOPOBANK_DELETE_DELAY
        - datetime.timedelta(days=1),
    )

    periodic_cleanup()

    assert not WorkflowResult.objects.filter(pk=analysis.pk).exists()


# ---------------------------------------------------------------------------
# Failing results stuck in the PENDING state
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_marks_stuck_pending_result_as_failure():
    analysis = TopographyAnalysisFactory(
        task_state=WorkflowResult.PENDING, task_id=None
    )
    _set_unmanaged_fields(
        analysis, created_at=timezone.now() - datetime.timedelta(days=2)
    )

    periodic_cleanup()

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.FAILURE
    assert analysis.task_error == "Workflow failed to launch."
    # It must not be deleted, only updated.
    assert WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_keeps_recent_pending_result():
    # Pending for less than a day -> give it more time, leave untouched.
    analysis = TopographyAnalysisFactory(
        task_state=WorkflowResult.PENDING, task_id=None
    )

    periodic_cleanup()

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.PENDING


@pytest.mark.django_db
def test_keeps_pending_result_that_has_a_task_id():
    # A task id means the task was actually dispatched: within the horizon its
    # message may simply be waiting in a backlogged queue -> leave untouched.
    analysis = TopographyAnalysisFactory(
        task_state=WorkflowResult.PENDING, task_id=uuid.uuid4()
    )
    _set_unmanaged_fields(
        analysis, created_at=timezone.now() - datetime.timedelta(days=2)
    )

    periodic_cleanup()

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.PENDING


# ---------------------------------------------------------------------------
# Failing dispatched results whose message was lost
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_fails_dispatched_result_still_pending_past_horizon():
    analysis = TopographyAnalysisFactory(
        task_state=WorkflowResult.PENDING, task_id=uuid.uuid4()
    )
    _set_unmanaged_fields(
        analysis,
        task_submission_time=timezone.now()
        - custodian.DEFAULT_PENDING_HORIZON
        - datetime.timedelta(hours=1),
    )

    periodic_cleanup()

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.FAILURE
    assert analysis.task_error == custodian.LOST_MESSAGE_ERROR
    # It must not be deleted, only updated.
    assert WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_keeps_dispatched_result_within_horizon():
    analysis = TopographyAnalysisFactory(
        task_state=WorkflowResult.PENDING, task_id=uuid.uuid4()
    )
    _set_unmanaged_fields(
        analysis,
        task_submission_time=timezone.now()
        - custodian.DEFAULT_PENDING_HORIZON
        + datetime.timedelta(hours=1),
    )

    periodic_cleanup()

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.PENDING


@pytest.mark.django_db
def test_pending_horizon_is_configurable(settings):
    settings.TOPOBANK_ANALYSIS_PENDING_HORIZON = datetime.timedelta(hours=1)
    analysis = TopographyAnalysisFactory(
        task_state=WorkflowResult.PENDING, task_id=uuid.uuid4()
    )
    _set_unmanaged_fields(
        analysis, task_submission_time=timezone.now() - datetime.timedelta(hours=2)
    )

    periodic_cleanup()

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.FAILURE


@pytest.mark.django_db
def test_horizon_does_not_touch_started_or_undispatched_rows():
    # STARTED belongs to the lost-task reaper, which can ask the workers;
    # PENDING without a task id belongs to the launch-failure clause above.
    started = TopographyAnalysisFactory(
        task_state=WorkflowResult.STARTED, task_id=uuid.uuid4()
    )
    _set_unmanaged_fields(
        started,
        task_submission_time=timezone.now() - datetime.timedelta(days=30),
    )

    periodic_cleanup()

    started.refresh_from_db()
    assert started.task_state == WorkflowResult.STARTED


@pytest.mark.django_db
def test_cleanup_on_empty_database_is_noop():
    periodic_cleanup()
    assert WorkflowResult.objects.count() == 0


# ---------------------------------------------------------------------------
# Cleanup of outdated results, by their data versions (#1469)
# ---------------------------------------------------------------------------


def _data_changed(topography, ago):
    """A new version of the measurement's data, made `ago` ago."""
    from django.db.models import F

    from topobank.manager.models import Topography

    Topography.objects.filter(pk=topography.pk).update(
        data_version=F("data_version") + 1, data_changed_at=timezone.now() - ago
    )


@pytest.mark.django_db
def test_deletes_result_outdated_long_ago():
    analysis = TopographyAnalysisFactory()
    _data_changed(
        analysis.subject_topography,
        settings.TOPOBANK_ANALYSIS_DELETE_DELAY + datetime.timedelta(days=1),
    )
    assert WorkflowResult.objects.get(pk=analysis.pk).is_outdated

    periodic_cleanup()

    assert not WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_keeps_recently_outdated_result():
    analysis = TopographyAnalysisFactory()
    _data_changed(analysis.subject_topography, datetime.timedelta(days=1))

    periodic_cleanup()

    assert WorkflowResult.objects.filter(pk=analysis.pk).exists()


@pytest.mark.django_db
def test_keeps_result_computed_after_the_data_changed_long_ago():
    """A long-ago change outdates only what was computed before it."""
    topography = TopographyAnalysisFactory().subject_topography
    _data_changed(
        topography, settings.TOPOBANK_ANALYSIS_DELETE_DELAY + datetime.timedelta(days=1)
    )
    current = TopographyAnalysisFactory(subject_topography=topography)
    assert not current.is_outdated

    periodic_cleanup()

    assert WorkflowResult.objects.filter(pk=current.pk).exists()
