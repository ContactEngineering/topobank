"""
Unit tests for TaskStateModel.set_pending_state in taskapp/models.py

Re-pending a task (e.g. when a dependency is recomputed) must reset the row so
it looks freshly created. In particular the timestamps from any prior run have
to be cleared, otherwise task_duration reports garbage and a stale
task_start_time could be mistaken for an in-flight run.
"""
import datetime
import uuid

import pytest

# Registers the test workflow implementations
import topobank.testing.workflows  # noqa: F401
from topobank.analysis.models import WorkflowResult
from topobank.testing.factories import TopographyAnalysisFactory

START_TIME = datetime.datetime(2018, 1, 1, 12, tzinfo=datetime.timezone.utc)
END_TIME = datetime.datetime(2018, 1, 1, 13, tzinfo=datetime.timezone.utc)


@pytest.mark.django_db
class TestSetPendingState:
    """Tests for TaskStateModel.set_pending_state"""

    def test_clears_timestamps(self, test_workflow):
        """Both run timestamps are reset so the re-pended row looks fresh."""
        analysis = TopographyAnalysisFactory(
            task_state=WorkflowResult.SUCCESS,
            task_start_time=START_TIME,
            task_end_time=END_TIME,
            workflow_name=test_workflow.name,
        )

        analysis.set_pending_state()

        assert analysis.task_start_time is None
        assert analysis.task_end_time is None

        # ...and the reset is persisted, not just held in memory.
        analysis.refresh_from_db()
        assert analysis.task_start_time is None
        assert analysis.task_end_time is None

    def test_task_duration_is_none_after_repend(self, test_workflow):
        """duration() must not report a stale value from the previous run."""
        analysis = TopographyAnalysisFactory(
            task_state=WorkflowResult.SUCCESS,
            task_start_time=START_TIME,
            task_end_time=END_TIME,
            workflow_name=test_workflow.name,
        )
        # Sanity check: the analysis has a duration before re-pending.
        assert analysis.task_duration == datetime.timedelta(hours=1)

        analysis.set_pending_state()

        assert analysis.task_duration is None

    def test_resets_state_and_clears_error_fields(self, test_workflow):
        """The remaining bookkeeping fields are reset alongside the timestamps."""
        analysis = TopographyAnalysisFactory(
            task_state=WorkflowResult.FAILURE,
            task_id=str(uuid.uuid4()),
            task_error="boom",
            task_traceback="Traceback (most recent call last): ...",
            workflow_name=test_workflow.name,
        )

        analysis.set_pending_state()
        analysis.refresh_from_db()

        assert analysis.task_state == WorkflowResult.PENDING
        assert analysis.task_id is None
        assert analysis.task_error == ""
        assert analysis.task_traceback is None
        assert analysis.task_submission_time is not None

    def test_autosave_false_does_not_persist(self, test_workflow):
        """With autosave=False the in-memory row is reset but the DB is untouched."""
        analysis = TopographyAnalysisFactory(
            task_state=WorkflowResult.SUCCESS,
            task_start_time=START_TIME,
            task_end_time=END_TIME,
            workflow_name=test_workflow.name,
        )

        analysis.set_pending_state(autosave=False)

        # In-memory instance reflects the reset...
        assert analysis.task_start_time is None
        assert analysis.task_end_time is None
        assert analysis.task_state == WorkflowResult.PENDING

        # ...but nothing was written, so the database still has the old values.
        analysis.refresh_from_db()
        assert analysis.task_start_time is not None
        assert analysis.task_end_time is not None
        assert analysis.task_state == WorkflowResult.SUCCESS


@pytest.mark.django_db
def test_autosave_false_leaves_the_versions_of_a_surface_set_alone(test_workflow):
    """The versions of a surface set are written by the save that persists the
    pending state, not by `set_pending_state(autosave=False)` itself."""
    from topobank.analysis.models import WorkflowResultSurface
    from topobank.manager.models import Surface
    from topobank.testing.factories import SurfaceFactory, UserFactory

    user = UserFactory()
    a = SurfaceFactory(created_by=user)
    result = WorkflowResult.objects.create(
        workflow_name=test_workflow.name,
        kwargs=test_workflow.clean_kwargs(None),
        created_by=user,
        task_state=WorkflowResult.SUCCESS,
    )
    result.surfaces.set([a])
    Surface.bump_data_version(a.pk)
    assert WorkflowResult.objects.filter(
        WorkflowResult.outdated_q(), pk=result.pk
    ).exists()

    def recorded():
        return WorkflowResultSurface.objects.get(
            workflowresult=result, surface=a
        ).data_version

    before = recorded()
    result.set_pending_state(autosave=False)
    # Still out of date: nothing was written
    assert recorded() == before
    assert WorkflowResult.objects.filter(
        WorkflowResult.outdated_q(), pk=result.pk
    ).exists()

    result.save()
    assert recorded() == Surface.all_objects.get(pk=a.pk).data_version


@pytest.mark.django_db
@pytest.mark.parametrize("update_fields", [[], ["kwargs"]])
def test_a_save_that_leaves_the_pending_state_unsaved_leaves_the_versions(
    test_workflow, update_fields
):
    """Only the save that persists the pending state writes the versions of a
    surface set: another partial save keeps the stored result as it was."""
    from topobank.analysis.models import WorkflowResultSurface
    from topobank.manager.models import Surface
    from topobank.testing.factories import SurfaceFactory, UserFactory

    user = UserFactory()
    a = SurfaceFactory(created_by=user)
    result = WorkflowResult.objects.create(
        workflow_name=test_workflow.name,
        kwargs=test_workflow.clean_kwargs(None),
        created_by=user,
        task_state=WorkflowResult.SUCCESS,
    )
    result.surfaces.set([a])
    Surface.bump_data_version(a.pk)
    before = WorkflowResultSurface.objects.get(workflowresult=result).data_version

    result.set_pending_state(autosave=False)
    result.save(update_fields=update_fields)

    assert (
        WorkflowResultSurface.objects.get(workflowresult=result).data_version
        == before
    )
    assert WorkflowResult.objects.filter(
        WorkflowResult.outdated_q(), pk=result.pk
    ).exists()
    # The save that persists the pending state still writes them
    result.save(update_fields=["task_state"])
    assert (
        WorkflowResultSurface.objects.get(workflowresult=result).data_version
        == Surface.all_objects.get(pk=a.pk).data_version
    )


@pytest.mark.django_db
@pytest.mark.parametrize("fields", [None, ["task_state"]])
def test_reloading_the_task_state_discards_the_unsaved_versions(
    test_workflow, fields
):
    """Reloading the task state after `set_pending_state(autosave=False)` gives
    up the pending state: a later save keeps the result out of date."""
    from topobank.analysis.models import WorkflowResultSurface
    from topobank.manager.models import Surface
    from topobank.testing.factories import SurfaceFactory, UserFactory

    user = UserFactory()
    a = SurfaceFactory(created_by=user)
    result = WorkflowResult.objects.create(
        workflow_name=test_workflow.name,
        kwargs=test_workflow.clean_kwargs(None),
        created_by=user,
        task_state=WorkflowResult.SUCCESS,
    )
    result.surfaces.set([a])
    Surface.bump_data_version(a.pk)
    before = WorkflowResultSurface.objects.get(workflowresult=result).data_version

    result.set_pending_state(autosave=False)
    result.refresh_from_db(fields=fields)
    assert result.task_state == WorkflowResult.SUCCESS
    result.save()

    assert (
        WorkflowResultSurface.objects.get(workflowresult=result).data_version
        == before
    )
    assert WorkflowResult.objects.filter(
        WorkflowResult.outdated_q(), pk=result.pk
    ).exists()


@pytest.mark.django_db
def test_reloading_the_task_state_restores_the_version_of_the_subject(
    test_workflow,
):
    """For a measurement's result too: the data version and deprecation that
    `set_pending_state(autosave=False)` reset in memory are reloaded with the
    task state, so a later full save keeps the old result out of date."""
    from django.db.models import F
    from django.utils import timezone

    from topobank.manager.models import Topography

    analysis = TopographyAnalysisFactory(task_state=WorkflowResult.SUCCESS)
    deprecated = timezone.now()
    WorkflowResult.objects.filter(pk=analysis.pk).update(deprecation_time=deprecated)
    analysis.refresh_from_db()
    version = analysis.subject_data_version
    Topography.objects.filter(pk=analysis.subject_topography_id).update(
        data_version=F("data_version") + 1
    )

    analysis.set_pending_state(autosave=False)
    assert analysis.subject_data_version == version + 1
    analysis.refresh_from_db(fields=["task_state"])
    assert analysis.subject_data_version == version
    assert analysis.deprecation_time == deprecated
    analysis.save()

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.SUCCESS
    assert analysis.subject_data_version == version
    assert analysis.deprecation_time == deprecated
    assert WorkflowResult.objects.filter(
        WorkflowResult.outdated_q(), pk=analysis.pk
    ).exists()


@pytest.mark.django_db
def test_reloading_the_task_state_leaves_the_row_to_the_run_in_progress(
    test_workflow,
):
    """The task id and times that `set_pending_state(autosave=False)` cleared in
    memory are reloaded with the task state: a later full save would otherwise
    clear them on the row, and the run in progress would discard its result."""
    from django.db import transaction
    from django.utils import timezone

    from topobank.taskapp.models import TaskRun

    task_id, started = uuid.uuid4(), timezone.now()
    analysis = TopographyAnalysisFactory(task_state=WorkflowResult.SUCCESS)
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        task_state=WorkflowResult.STARTED, task_id=task_id, task_start_time=started
    )
    running = WorkflowResult.objects.get(pk=analysis.pk)
    running._task_run = TaskRun(str(task_id), started)
    analysis.refresh_from_db()

    analysis.set_pending_state(autosave=False)
    analysis.refresh_from_db(fields=["task_state"])
    analysis.save()

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.STARTED
    assert analysis.task_id == task_id
    assert analysis.task_start_time == started
    with transaction.atomic():
        assert running.is_current_task_run(running._lock_row())


@pytest.mark.django_db
def test_saving_the_pending_state_alone_saves_the_versions_with_it(test_workflow):
    """Saving only `PENDING_STATE_FIELDS` after `set_pending_state(autosave=False)`
    also writes the subject's version and clears `deprecation_time`, so the
    result is current along with the versions of its surfaces."""
    from django.utils import timezone

    from topobank.manager.models import Topography

    analysis = TopographyAnalysisFactory(
        task_state=WorkflowResult.SUCCESS,
        workflow_name=test_workflow.name,
    )
    Topography.objects.filter(pk=analysis.subject_topography_id).update(
        data_version=analysis.subject_data_version + 1
    )
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        deprecation_time=timezone.now()
    )
    analysis.refresh_from_db()
    assert WorkflowResult.objects.filter(
        WorkflowResult.outdated_q(), pk=analysis.pk
    ).exists()

    analysis.set_pending_state(autosave=False)
    analysis.save(update_fields=list(WorkflowResult.PENDING_STATE_FIELDS))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.PENDING
    assert analysis.deprecation_time is None
    assert analysis.subject_data_version == (
        Topography.objects.get(pk=analysis.subject_topography_id).data_version
    )
    assert not WorkflowResult.objects.filter(
        WorkflowResult.outdated_q(), pk=analysis.pk
    ).exists()


@pytest.mark.django_db
def test_saving_the_state_alone_takes_the_row_from_the_run_in_progress(test_workflow):
    """Saving only `task_state` after `set_pending_state(autosave=False)` writes
    the versions the next run computes for, so it must also write the rest of
    the pending state: with its task id left on the row, the run in progress
    would still own it and record old output under the new versions."""
    from django.utils import timezone

    from topobank.taskapp.models import TaskRun

    analysis = TopographyAnalysisFactory(
        task_state=WorkflowResult.STARTED,
        task_id=uuid.uuid4(),
        task_start_time=timezone.now(),
        workflow_name=test_workflow.name,
    )
    analysis.refresh_from_db()
    running = WorkflowResult.objects.get(pk=analysis.pk)
    running._task_run = TaskRun(str(running.task_id), running.task_start_time)
    assert running.is_current_task_run()

    analysis.set_pending_state(autosave=False)
    analysis.save(update_fields=["task_state"])

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.PENDING
    assert analysis.task_id is None
    assert analysis.task_start_time is None
    assert not running.is_current_task_run()
