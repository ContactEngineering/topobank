"""
The custodian records as failed the claims that can no longer run
(``custodian.fail_expired_claims``), and the beat schedule runs the
twice-daily cleanups at fixed times of day.
"""

import io
import uuid
from datetime import timedelta
from unittest import mock

import pytest
from celery.schedules import crontab
from django.core.management import call_command
from django.utils import timezone

import topobank.testing.workflows  # noqa: F401 - registers the test workflows
from topobank.analysis.models import WorkflowResult
from topobank.manager.models import Topography
from topobank.taskapp import custodian
from topobank.taskapp.celeryapp import app
from topobank.taskapp.management.commands import reap_lost_tasks as reap_command
from topobank.taskapp.models import TaskStateModel
from topobank.taskapp.utils import run_task, task_dispatch
from topobank.testing.factories import (
    Topography1DFactory,
    TopographyAnalysisFactory,
)


@pytest.fixture
def broker():
    """Messages sent to Celery are swallowed, as if the broker lost them."""
    with mock.patch.object(task_dispatch, "apply_async"):
        yield


def _claim(model, obj, age_seconds, task_id=True):
    """Put ``obj`` into PENDING, claimed ``age_seconds`` ago."""
    model.all_objects.filter(pk=obj.pk).update(
        task_state=TaskStateModel.PENDING,
        task_id=uuid.uuid4() if task_id else None,
        task_submission_time=timezone.now() - timedelta(seconds=age_seconds),
        task_start_time=None,
        task_end_time=None,
        task_error="",
    )


def _state(model, obj):
    return model.all_objects.get(pk=obj.pk)


@pytest.mark.django_db
def test_a_measurement_claim_past_the_limit_is_failed(settings):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 601)

    assert custodian.fail_expired_claims() == 1

    stored = _state(Topography, topo)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.task_error == (
        "The task waited in the queue for more than 600 seconds and was not run."
    )
    assert stored.task_end_time is not None


@pytest.mark.django_db
def test_an_analysis_claim_past_the_limit_is_left_alone(settings):
    """`schedule_workflow` still runs a message that waited this long, so only
    the analysis custodian's much longer horizon may declare it lost."""
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    analysis = TopographyAnalysisFactory()
    _claim(WorkflowResult, analysis, 601)

    assert custodian.fail_expired_claims() == 0
    assert _state(WorkflowResult, analysis).task_state == TaskStateModel.PENDING


@pytest.mark.django_db
def test_only_models_dispatched_with_run_task_are_swept():
    swept = {
        model.__name__
        for model in custodian.task_state_models()
        if model.PENDING_CLAIMS_EXPIRE
    }
    assert swept == {"Topography", "ZipContainer", "ResultZipContainer"}


@pytest.mark.django_db
def test_a_claim_within_the_limit_is_left_alone(settings):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 500)

    assert custodian.fail_expired_claims() == 0
    assert _state(Topography, topo).task_state == TaskStateModel.PENDING


@pytest.mark.django_db
def test_a_pending_row_without_a_task_id_is_left_alone(settings):
    """Never dispatched: not a claim, so not this sweep's to judge."""
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 10_000, task_id=False)

    custodian.fail_expired_claims()

    assert _state(Topography, topo).task_state == TaskStateModel.PENDING


@pytest.mark.django_db
@pytest.mark.parametrize(
    "state", [TaskStateModel.STARTED, TaskStateModel.SUCCESS, TaskStateModel.FAILURE]
)
def test_rows_in_other_states_are_left_alone(settings, state):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 10_000)
    Topography.all_objects.filter(pk=topo.pk).update(task_state=state)

    custodian.fail_expired_claims()

    assert _state(Topography, topo).task_state == state


@pytest.mark.django_db
def test_without_a_time_limit_nothing_is_failed(settings):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = None
    topo = Topography1DFactory()
    _claim(Topography, topo, 10**7)

    with mock.patch.object(custodian, "reclaim_after", return_value=None):
        assert custodian.fail_expired_claims() == 0
    assert _state(Topography, topo).task_state == TaskStateModel.PENDING


@pytest.mark.django_db
def test_a_soft_deleted_measurement_is_also_failed(settings):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 601)
    Topography.all_objects.filter(pk=topo.pk).update(deleted_at=timezone.now())

    custodian.fail_expired_claims()

    assert _state(Topography, topo).task_state == TaskStateModel.FAILURE


@pytest.mark.django_db(transaction=True)
def test_a_failed_claim_can_be_dispatched_again(broker, settings):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 601)
    custodian.fail_expired_claims()

    assert run_task(_state(Topography, topo))
    assert _state(Topography, topo).task_state == TaskStateModel.PENDING


@pytest.mark.django_db
def test_the_reaper_fails_expired_claims_even_without_workers(settings):
    """No worker can run such a claim, so no answer is needed."""
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 601)

    with mock.patch.object(custodian, "live_task_ids", return_value=None):
        outcome = custodian.reap_lost_tasks()

    assert outcome["expired_claims"] == 1
    assert _state(Topography, topo).task_state == TaskStateModel.FAILURE


@pytest.mark.django_db
def test_a_dry_run_fails_no_expired_claim(settings):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 601)

    with mock.patch.object(custodian, "live_task_ids", return_value=set()):
        custodian.reap_lost_tasks(dry_run=True)

    assert _state(Topography, topo).task_state == TaskStateModel.PENDING


@pytest.mark.parametrize(
    "entry", ["manager-periodic-cleanup", "analysis-periodic-cleanup"]
)
def test_the_daily_cleanups_run_at_fixed_times(entry):
    """An interval would restart with every restart of beat (each deployment),
    and never come due when deployments are more frequent than the interval."""
    schedule = app.conf.beat_schedule[entry]["schedule"]
    assert isinstance(schedule, crontab)
    assert schedule.hour == {3, 15}


@pytest.mark.django_db
def test_the_command_fails_expired_claims(settings):
    """Deployments run the command, not the Celery task."""
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 601)
    out = io.StringIO()

    with mock.patch.object(reap_command, "live_task_ids", return_value=set()):
        call_command("reap_lost_tasks", stdout=out)

    assert _state(Topography, topo).task_state == TaskStateModel.FAILURE
    assert "Failed 1 claim(s)" in out.getvalue()


@pytest.mark.django_db
def test_the_command_fails_expired_claims_without_workers(settings):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 601)

    with mock.patch.object(reap_command, "live_task_ids", return_value=None):
        call_command("reap_lost_tasks", "--allow-no-workers", stdout=io.StringIO())

    assert _state(Topography, topo).task_state == TaskStateModel.FAILURE


@pytest.mark.django_db
def test_the_command_dry_run_lists_expired_claims_and_changes_nothing(settings):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    _claim(Topography, topo, 601)
    out = io.StringIO()

    with mock.patch.object(reap_command, "live_task_ids", return_value=set()):
        call_command("reap_lost_tasks", "--dry-run", stdout=out)

    assert f"would fail expired claim Topography {topo.pk}" in out.getvalue()
    assert _state(Topography, topo).task_state == TaskStateModel.PENDING
