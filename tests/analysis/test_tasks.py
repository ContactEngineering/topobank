"""
Tests for topobank.analysis.tasks — the workflow scheduling/execution engine.

Celery eager mode is enabled in the test settings, so ``perform_analysis``
(which delegates to ``schedule_workflow`` and runs ``execute_workflow``
synchronously) executes the whole pipeline in-process, including dependency
resolution via chords.
"""

import uuid
from contextlib import contextmanager
from datetime import timedelta

import pytest
from django.utils import timezone

# Registers the test workflow implementations ("topobank.testing.test",
# "...test2" with dependencies, etc.).
import topobank.testing.workflows  # noqa: F401
from topobank.analysis.models import Workflow, WorkflowResult
from topobank.analysis.tasks import (
    current_statistics,
    execute_workflow,
    perform_analysis,
    prepare_dependency_tasks,
    schedule_workflow,
)
from topobank.manager.models import Topography
from topobank.supplib.dict import SplitDictionaryHere, store_split_dict
from topobank.testing.factories import TopographyAnalysisFactory


def _pending_analysis(topo, workflow_name, **kwargs):
    wf = Workflow(name=workflow_name)
    return TopographyAnalysisFactory.create(
        subject_topography=topo,
        workflow_name=workflow_name,
        kwargs=wf.get_default_kwargs(),
        result=None,
        task_state=WorkflowResult.PENDING,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# current_statistics
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_current_statistics_empty():
    stats = current_statistics()
    assert stats == {
        "num_surfaces_excluding_publications": 0,
        "num_topographies_excluding_publications": 0,
        "num_analyses_excluding_publications": 0,
    }


@pytest.mark.django_db
def test_current_statistics_counts(two_topos):
    stats = current_statistics()
    assert stats["num_surfaces_excluding_publications"] >= 1
    assert stats["num_topographies_excluding_publications"] >= 2


@pytest.mark.django_db
def test_current_statistics_for_user(two_topos):
    user = Topography.objects.first().created_by
    stats = current_statistics(user=user)
    assert stats["num_surfaces_excluding_publications"] >= 1
    # A user with no data sees zeros.
    from topobank.testing.factories import UserFactory

    assert (
        current_statistics(user=UserFactory())["num_surfaces_excluding_publications"]
        == 0
    )


# ---------------------------------------------------------------------------
# Early-return guards (don't re-run completed analyses)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_schedule_workflow_skips_completed_without_force(two_topos, test_workflow):
    topo = Topography.objects.first()
    analysis = _pending_analysis(topo, "topobank.testing.test")
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        task_state=WorkflowResult.SUCCESS
    )

    schedule_workflow.apply(args=(analysis.id, False))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.SUCCESS  # untouched, not re-run


@pytest.mark.django_db
def test_execute_workflow_skips_failed(two_topos, test_workflow):
    topo = Topography.objects.first()
    analysis = _pending_analysis(topo, "topobank.testing.test")
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        task_state=WorkflowResult.FAILURE
    )

    execute_workflow.apply(args=(analysis.id,))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.FAILURE


# ---------------------------------------------------------------------------
# Dependency resolution
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_prepare_dependency_tasks_schedules_new_dependencies(two_topos, test_workflow):
    topo = Topography.objects.first()
    parent = _pending_analysis(topo, "topobank.testing.test2")

    dependencies = parent.function.get_dependencies(parent)
    finished, scheduled = prepare_dependency_tasks(
        dependencies, force=False, user=parent.created_by, parent=parent
    )

    # test2 declares two dependencies on "topobank.testing.test"; none exist yet.
    assert len(finished) == 0
    assert len(scheduled) == 2
    for dep in scheduled.values():
        assert dep.workflow_name == "topobank.testing.test"
        assert dep.metadata["parent_workflow_result_id"] == parent.id


@pytest.mark.django_db
def test_schedule_workflow_runs_dependencies_end_to_end(two_topos, test_workflow):
    topo = Topography.objects.first()
    analysis = _pending_analysis(topo, "topobank.testing.test2")

    # force=True so dependencies are (re)resolved and run.
    perform_analysis.apply(args=(analysis.id, True))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.SUCCESS

    # The two dependencies were created and ran successfully.
    deps = WorkflowResult.objects.filter(workflow_name="topobank.testing.test")
    assert deps.count() >= 2
    assert all(d.task_state == WorkflowResult.SUCCESS for d in deps)


# ---------------------------------------------------------------------------
# Timing (regression: workflows must not crash on the `timer` kwarg, and
# must produce timing information)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_workflow_produces_timing_information(two_topos, test_workflow):
    """Running a workflow records hierarchical timing into ``task_timer``.

    The task runner passes a ``muTimer.Timer`` into the workflow; the base
    ``eval`` wraps the implementation call so every workflow gets a top-level
    timing node named after itself, and implementations that opt in (accept a
    ``timer`` argument) nest their own sub-steps underneath.
    """
    topo = Topography.objects.first()
    analysis = _pending_analysis(topo, "topobank.testing.test")

    perform_analysis.apply(args=(analysis.id, True))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.SUCCESS

    # muTimer.to_dict() -> {"timers": [ {name, ..., children: [...]}, ... ]}
    assert analysis.task_timer is not None
    timers = analysis.task_timer["timers"]
    workflow_node = next(t for t in timers if t["name"] == "topobank.testing.test")
    assert workflow_node["total_seconds"] >= 0
    # The test implementation times two sub-steps, which nest under the workflow.
    child_names = {c["name"] for c in workflow_node.get("children", [])}
    assert {"save_file1", "save_file2"} <= child_names


@pytest.mark.django_db
def test_failed_workflow_persists_timing_information(two_topos, test_workflow):
    """Timings recorded before a failure must survive it.

    A timed-out or crashed run previously lost its timer (only ``save_result``
    persisted it, and that never runs on failure), so a SoftTimeLimitExceeded
    gave no way to tell "one stage stalled for an hour" from "many stages,
    each fast, exceeded the budget together". The runner wraps every
    implementation in a workflow-named timing node (recorded in a ``finally``),
    so even a workflow failing mid-flight leaves its partial duration behind —
    and the failure path must persist it.
    """
    topo = Topography.objects.first()
    analysis = _pending_analysis(topo, "topobank.testing.test_error")

    perform_analysis.apply(args=(analysis.id, True))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.FAILURE
    assert analysis.task_timer is not None
    names = {t["name"] for t in analysis.task_timer["timers"]}
    assert "topobank.testing.test_error" in names


# ---------------------------------------------------------------------------
# Dependency FAILURE propagation (regression: parent must not hang)
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_dependency_failure_marks_parent_failed(two_topos, test_workflow):
    """A failed dependency must fail its *parent*, not leave it stuck.

    A parent workflow waits for its dependencies via a Celery chord whose
    callback is the parent's own ``execute_workflow``. When a dependency (a chord
    *header*) fails, Celery never fires that callback, so without explicit
    propagation the parent stays in PENDING_DEPENDENCIES until it is declared
    lost (28800 s) — the UI shows an indefinite "Queued".

    This drives the exact task the chord header runs: the dependency's
    ``schedule_workflow`` with ``is_dependency=True`` and the parent's id. Its
    workflow (``topobank.testing.test_error``) raises, and the failure must land
    on the parent's persisted state (what the UI polls). Exercised directly
    rather than through ``chord`` so it does not depend on Celery's eager-chord
    execution.
    """
    topo = Topography.objects.first()

    # Parent: waiting on its dependency, exactly as schedule_workflow leaves it.
    parent = _pending_analysis(topo, "topobank.testing.test_error_in_dependency")
    WorkflowResult.objects.filter(pk=parent.pk).update(
        task_state=WorkflowResult.PENDING_DEPENDENCIES
    )

    # Dependency: the failing workflow, run as a dependency of `parent`. Whether
    # the dependency's exception propagates out of schedule_workflow.apply()
    # depends on Celery's task_eager_propagates setting (it does in some
    # environments, not others); that is exactly what breaks the chord header in
    # production. Either way the failure must land on the persisted state, which
    # is what we assert.
    dep = _pending_analysis(topo, "topobank.testing.test_error")
    try:
        schedule_workflow.apply(
            args=(dep.id, False),
            kwargs={"is_dependency": True, "parent_id": parent.id},
        )
    except RuntimeError:
        pass

    dep.refresh_from_db()
    parent.refresh_from_db()

    assert dep.task_state == WorkflowResult.FAILURE
    assert parent.task_state == WorkflowResult.FAILURE, (
        f"parent left in '{parent.task_state}' after its dependency failed "
        "(expected FAILURE; PENDING_DEPENDENCIES means it would hang until the "
        "lost-task timeout)"
    )
    assert parent.task_error, "parent FAILURE should carry an error message"


# ---------------------------------------------------------------------------
# Parent attribution: the dispatching parent travels with the Celery task
# ---------------------------------------------------------------------------


@contextmanager
def _capture_execute_workflow_dispatches():
    """Record (args, kwargs) of every execute_workflow run via task_prerun —
    the same signal downstream SSE bridges read attribution from."""
    from celery.signals import task_prerun

    captured = []

    def _capture(sender=None, args=None, kwargs=None, **extra):
        if getattr(sender, "name", None) == execute_workflow.name:
            captured.append((tuple(args or ()), dict(kwargs or {})))

    task_prerun.connect(_capture, weak=False)
    try:
        yield captured
    finally:
        task_prerun.disconnect(_capture)


@pytest.mark.django_db
def test_dependency_dispatch_carries_parent_id(two_topos, test_workflow):
    topo = Topography.objects.first()
    analysis = _pending_analysis(topo, "topobank.testing.test2")

    with _capture_execute_workflow_dispatches() as captured:
        perform_analysis.apply(args=(analysis.id, True))

    dep_ids = set(
        WorkflowResult.objects.filter(
            workflow_name="topobank.testing.test"
        ).values_list("id", flat=True)
    )
    dep_runs = [(a, kw) for a, kw in captured if a[0] in dep_ids]
    parent_runs = [(a, kw) for a, kw in captured if a[0] == analysis.id]

    assert len(dep_runs) == 2
    for args_, kwargs_ in dep_runs:
        assert args_[1] is True  # executed as a dependency
        assert kwargs_["parent_id"] == analysis.id

    # The top-level run itself carries no parent, so it can never be
    # misclassified as someone's dependency.
    assert len(parent_runs) == 1
    assert parent_runs[0][1].get("parent_id") is None


@pytest.mark.django_db
def test_rerun_by_second_parent_attributes_to_that_parent(two_topos, test_workflow):
    """A second parent force-re-running shared dependency rows carries its own
    id in the task kwargs, while the rows keep the creation-time stamp of the
    parent that created them — per-execution attribution does not depend on
    (or mutate) the shared row."""
    topo = Topography.objects.first()
    parent_a = _pending_analysis(topo, "topobank.testing.test2")
    perform_analysis.apply(args=(parent_a.id, True))

    parent_b = _pending_analysis(topo, "topobank.testing.test2")
    with _capture_execute_workflow_dispatches() as captured:
        perform_analysis.apply(args=(parent_b.id, True))

    dep_rows = WorkflowResult.objects.filter(workflow_name="topobank.testing.test")
    dep_ids = set(dep_rows.values_list("id", flat=True))
    dep_runs = [(a, kw) for a, kw in captured if a[0] in dep_ids]

    assert len(dep_runs) == 2
    assert all(kw["parent_id"] == parent_b.id for _, kw in dep_runs)
    for dep in dep_rows:
        assert dep.metadata["parent_workflow_result_id"] == parent_a.id


@pytest.mark.django_db
def test_the_run_in_progress_keeps_a_deprecation_marked_while_it_ran():
    """A dataset deleted for good while a result over it computes marks the
    result deprecated (`pre_delete_surface`); the full save that records the
    run's result must not write back the mark the worker loaded before."""
    from django.db import transaction

    from topobank.analysis.tasks import _is_current_run
    from topobank.taskapp.models import TaskRun

    analysis = TopographyAnalysisFactory(
        task_state=WorkflowResult.STARTED, task_start_time=timezone.now()
    )
    analysis.refresh_from_db()
    analysis._task_run = TaskRun(str(analysis.task_id), analysis.task_start_time)
    assert analysis.deprecation_time is None

    deprecated = timezone.now()
    WorkflowResult.objects.filter(pk=analysis.pk).update(deprecation_time=deprecated)

    with transaction.atomic():
        assert _is_current_run(analysis)
        analysis.task_state = WorkflowResult.SUCCESS
        analysis.save()

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.SUCCESS
    assert analysis.deprecation_time == deprecated


@pytest.mark.django_db
def test_the_files_an_implementation_writes_are_published_with_the_result(
    two_topos, test_workflow
):
    from topobank.files.models import ManifestSet

    topo = Topography.objects.first()
    analysis = _pending_analysis(topo, "topobank.testing.test")
    nb_folders = ManifestSet.objects.count()

    execute_workflow.apply(args=(analysis.id,))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.SUCCESS
    names = set(analysis.folder.files.values_list("filename", flat=True))
    assert {"test.txt", "series-0.json", "series-1.json"} <= names
    # The run's staging folder is gone
    assert ManifestSet.objects.count() == nb_folders


@pytest.mark.django_db
def test_a_superseded_run_publishes_none_of_the_files_it_wrote(
    two_topos, test_workflow, mocker
):
    """A run that no longer owns the row (submitted again meanwhile) must not
    put the files its implementation wrote, for older data, in the folder."""
    from django.core.files.base import ContentFile

    from topobank.analysis import tasks
    from topobank.files.models import Manifest, ManifestSet

    topo = Topography.objects.first()
    analysis = _pending_analysis(topo, "topobank.testing.test")
    analysis.folder.save_file("series-0.json", "der", ContentFile(b'{"new": 1}'))
    nb_folders = ManifestSet.objects.count()
    nb_manifests = Manifest.objects.count()
    mocker.patch.object(tasks, "_is_current_run", return_value=False)

    execute_workflow.apply(args=(analysis.id,))

    analysis.refresh_from_db()
    assert set(analysis.folder.files.values_list("filename", flat=True)) == {
        "series-0.json"
    }
    assert analysis.folder.read_json("series-0.json") == {"new": 1}
    assert ManifestSet.objects.count() == nb_folders
    assert Manifest.objects.count() == nb_manifests


@pytest.mark.django_db
def test_publishing_replaces_the_files_of_the_run_before(
    two_topos, test_workflow, django_capture_on_commit_callbacks
):
    """The files a run writes, the result file among them, replace those of
    the same names; the replaced ones are deleted, in storage too."""
    from django.core.files.base import ContentFile

    from topobank.analysis.models import RESULT_FILE_BASENAME
    from topobank.files.models import Manifest

    topo = Topography.objects.first()
    analysis = _pending_analysis(topo, "topobank.testing.test")
    result_name = f"{RESULT_FILE_BASENAME}.json"
    for name in ("series-0.json", result_name):
        analysis.folder.save_file(name, "der", ContentFile(b'{"old": 1}'))
    old = {m.pk: m.file for m in analysis.folder.files.all()}

    # The files are deleted once the deletion of their manifests is committed
    with django_capture_on_commit_callbacks(execute=True):
        execute_workflow.apply(args=(analysis.id,))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.SUCCESS
    assert analysis.folder.read_json("series-0.json") != {"old": 1}
    assert analysis.folder.read_json(result_name) != {"old": 1}
    assert not Manifest.objects.filter(pk__in=old).exists()
    for file in old.values():
        assert not file.storage.exists(file.name)


@pytest.mark.django_db
def test_a_run_that_fails_to_record_its_result_keeps_the_files_before(
    two_topos, test_workflow, mocker
):
    """Publishing deletes nothing before the result is recorded: if recording
    it fails, the folder keeps the files it had, in storage too."""
    from django.core.files.base import ContentFile

    from topobank.analysis.models import RESULT_FILE_BASENAME
    from topobank.files.models import Manifest, ManifestSet

    topo = Topography.objects.first()
    analysis = _pending_analysis(topo, "topobank.testing.test")
    result_name = f"{RESULT_FILE_BASENAME}.json"
    for name in ("series-0.json", result_name):
        analysis.folder.save_file(name, "der", ContentFile(b'{"old": 1}'))
    nb_folders = ManifestSet.objects.count()
    nb_manifests = Manifest.objects.count()
    mocker.patch.object(
        WorkflowResult, "store_result_data", side_effect=RuntimeError("no")
    )

    execute_workflow.apply(args=(analysis.id,))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.FAILURE
    assert set(analysis.folder.files.values_list("filename", flat=True)) == {
        "series-0.json",
        result_name,
    }
    assert analysis.folder.read_json("series-0.json") == {"old": 1}
    assert analysis.folder.read_json(result_name) == {"old": 1}
    # Nothing of the failed run is left
    assert ManifestSet.objects.count() == nb_folders
    assert Manifest.objects.count() == nb_manifests


@pytest.mark.django_db
def test_a_returned_result_that_is_not_recorded_leaves_no_files(
    two_topos, test_workflow, mocker, django_capture_on_commit_callbacks
):
    """The files of a dictionary that a workflow returns are deleted, in
    storage too, if recording the result fails."""
    from topobank.analysis import tasks
    from topobank.files.models import Manifest, ManifestSet

    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")
    nb_folders = ManifestSet.objects.count()
    nb_manifests = Manifest.objects.count()
    returned = {
        "name": "Returned",
        "series": [SplitDictionaryHere("series-0", {"x": [1, 2]})],
    }
    mocker.patch.object(
        test_workflow.implementation,
        "topography_implementation",
        lambda self, analysis: returned,
    )
    written = []

    def store(folder, name, src_dict):
        content = store_split_dict(folder, name, src_dict)
        written.extend(manifest.file for manifest in folder.files.all())
        return content

    mocker.patch.object(tasks, "store_split_dict", store)
    mocker.patch.object(
        WorkflowResult, "store_result_data", side_effect=RuntimeError("no")
    )

    # The files are deleted once the deletion of their manifests is committed
    with django_capture_on_commit_callbacks(execute=True):
        execute_workflow.apply(args=(analysis.id,))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.FAILURE
    assert analysis.task_error == "no"
    assert len(written) == 2
    for file in written:
        assert not file.storage.exists(file.name)
    assert ManifestSet.objects.count() == nb_folders
    assert Manifest.objects.count() == nb_manifests


@pytest.mark.django_db
def test_a_failure_to_save_a_result_does_not_record_the_result(
    two_topos, test_workflow, mocker
):
    """If saving a successful run fails, the failure is recorded without the
    returned result, whose files are deleted."""
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")
    before = {"name": "Before"}
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        result_data=before, result_size=18
    )
    mocker.patch.object(
        test_workflow.implementation,
        "topography_implementation",
        lambda self, analysis: {"name": "Returned", "series": []},
    )
    save = WorkflowResult.save

    def failing_save(self, *args, **kwargs):
        if self.task_state == WorkflowResult.SUCCESS:
            raise RuntimeError("no")
        return save(self, *args, **kwargs)

    mocker.patch.object(WorkflowResult, "save", failing_save)

    execute_workflow.apply(args=(analysis.id,))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.FAILURE
    assert analysis.task_error == "no"
    assert analysis.result_data == before
    assert analysis.result_size == 18


@pytest.mark.django_db
def test_a_run_superseded_as_it_ends_does_not_end_the_new_run(
    two_topos, test_workflow, mocker
):
    """A resubmission can take the row over right before the end time is
    written: the row of the new run must not get it."""
    from topobank.analysis import tasks

    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")
    new_task_id = uuid.uuid4()
    discard = tasks._discard
    clock = mocker.patch.object(tasks, "timezone", wraps=timezone)

    def resubmitted():
        WorkflowResult.objects.filter(pk=analysis.pk).update(
            task_state=WorkflowResult.PENDING, task_id=new_task_id, task_end_time=None
        )
        return timezone.now()

    def ending(staging):
        discard(staging)
        clock.now.side_effect = resubmitted

    mocker.patch.object(tasks, "_discard", ending)

    execute_workflow.apply(args=(analysis.id,))

    analysis.refresh_from_db()
    assert analysis.task_id == new_task_id
    assert analysis.task_state == WorkflowResult.PENDING
    assert analysis.task_end_time is None


# ---------------------------------------------------------------------------
# The deadline of a run (when its worker has killed it at the latest)
# ---------------------------------------------------------------------------


def _staging_expiry(monkeypatch, test_workflow, run):
    """When the staging folder expires that the workflow started by `run`
    writes to."""
    from topobank.analysis.models import WorkflowResultStaging

    seen = []

    def computing(self, analysis, progress_recorder=None, timer=None):
        seen.append(WorkflowResultStaging.objects.get().expires_at)
        return {"name": "Recorded", "xunit": "m", "series": []}

    monkeypatch.setattr(
        test_workflow.implementation, "topography_implementation", computing
    )
    run()
    [expires_at] = seen
    return expires_at


@contextmanager
def _worker_request(task, timelimit):
    """The request of `task` as in a worker, for a message with `timelimit`
    (hard, soft)."""
    task.push_request(
        id=str(uuid.uuid4()),
        called_directly=False,
        is_eager=False,
        timelimit=timelimit,
        delivery_info={"routing_key": "analysis"},
    )
    try:
        yield
    finally:
        task.pop_request()


@pytest.mark.django_db
@pytest.mark.parametrize("task", [schedule_workflow, perform_analysis])
def test_a_run_expires_with_the_limit_of_the_message_that_started_it(
    task, two_topos, test_workflow, monkeypatch
):
    """`execute_workflow` runs inside the task the worker received: the limits
    of that message end it, not those `execute_workflow` declares."""
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")
    eight_hours = 8 * 3600
    assert execute_workflow.time_limit < eight_hours

    before = timezone.now()
    with _worker_request(task, (eight_hours, eight_hours)):
        expires_at = _staging_expiry(
            monkeypatch, test_workflow, lambda: task.run(analysis.id, False)
        )

    limit = timedelta(seconds=eight_hours)
    assert before + limit <= expires_at <= timezone.now() + limit


@pytest.mark.django_db
def test_a_run_without_an_enforced_limit_does_not_expire(
    two_topos, test_workflow, monkeypatch
):
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")

    expires_at = _staging_expiry(
        monkeypatch,
        test_workflow,
        lambda: schedule_workflow.apply(args=(analysis.id, False)),
    )

    assert expires_at is None


# ---------------------------------------------------------------------------
# Measurements whose file was never read
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_a_measurement_whose_file_was_never_read_is_not_analysed(
    two_topos, test_workflow, mocker
):
    """Processing the file failed before anything was known about it: the
    analysis says so instead of failing with the errors of all file readers."""
    topo = Topography.objects.first()
    Topography.objects.filter(pk=topo.pk).update(
        task_state=Topography.FAILURE,
        task_error="tried XYZReader: Could not parse file as XYZ.",
        resolution_x=None,
        resolution_y=None,
    )
    read = mocker.patch.object(Topography, "read")
    analysis = _pending_analysis(topo, "topobank.testing.test")

    perform_analysis.apply(args=(analysis.id, True))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.FAILURE
    assert "could not be read" in analysis.task_error
    assert topo.name in analysis.task_error
    assert "XYZReader" not in analysis.task_error
    read.assert_not_called()


@pytest.mark.django_db
def test_a_measurement_that_was_read_once_is_analysed_although_it_failed_later(
    two_topos, test_workflow
):
    """Its derived data is still there (the raw file got lost, say)"""
    topo = Topography.objects.first()
    assert topo.resolution_x is not None
    Topography.objects.filter(pk=topo.pk).update(task_state=Topography.FAILURE)
    analysis = _pending_analysis(topo, "topobank.testing.test")

    perform_analysis.apply(args=(analysis.id, True))

    analysis.refresh_from_db()
    assert analysis.task_state == WorkflowResult.SUCCESS
