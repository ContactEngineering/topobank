import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from ..files.models import lock_archives
from ..taskapp.celeryapp import app
from ..taskapp.utils import custodian_deadline, delete_tolerating_restrict
from .models import WorkflowResult, WorkflowResultStaging
from .zip_model import ResultZipContainer

_log = logging.getLogger(__name__)

#: How long a dispatched task may sit in ``PENDING`` before it is presumed
#: lost. Generous on purpose: a message can legitimately wait in a backlogged
#: queue for hours, and failing a row whose message is still alive would race
#: the worker that eventually executes it. Nothing waits for a week.
#: Override with ``settings.TOPOBANK_ANALYSIS_PENDING_HORIZON``.
DEFAULT_PENDING_HORIZON = timedelta(days=7)

LOST_MESSAGE_ERROR = (
    "This task was submitted but never picked up by a worker; its message was "
    "most likely lost in a restart of the broker or the workers. No result was "
    "produced. Please run it again."
)


# Kept under its former name for downstream code that imports it from here.
_delete_tolerating_restrict = delete_tolerating_restrict


@app.task
def periodic_cleanup():
    # Delete all workflow results that are out of date, since their subject's
    # data changed longer than the delay ago, and that are not saved
    analysis_delay = getattr(
        settings, "TOPOBANK_ANALYSIS_DELETE_DELAY", settings.TOPOBANK_DELETE_DELAY
    )
    # Shared by the two purges below; the bookkeeping steps after them always run.
    deadline = custodian_deadline()
    # The surfaces M2M goes through an EXISTS subquery rather than a join, so
    # the queryset holds each row once and can be handed to the purge as it
    # is (a snapshot of its pks would be repeated in every batch query).
    linked_to_surface = Exists(
        WorkflowResult.surfaces.through.objects.filter(workflowresult=OuterRef("pk"))
    )
    has_subject = (
        Q(subject_topography__isnull=False)
        | Q(subject_surface__isnull=False)
        | Q(subject_tag__isnull=False)
        | linked_to_surface
    )
    deprecated = WorkflowResult.objects.filter(
        # Out of date (see `WorkflowResult.outdated_q`) since the delay; or
        # marked deprecated (before the data versions were recorded, or when
        # a dataset of its set was deleted for good). A marked result needs no
        # surviving subject: deleting the last dataset of a set removes its
        # last link.
        (
            has_subject
            & WorkflowResult.outdated_q(
                changed_before=timezone.now() - analysis_delay
            )
        )
        | Q(deprecation_time__lt=timezone.now() - analysis_delay),
        name__isnull=True,
        # Soft-deleted rows belong to the retention clause below; they stay
        # restorable until their window closes.
        deleted_at__isnull=True,
    )
    count = deprecated.count()
    if count:
        _log.info(
            f"Custodian: Deleting {count} workflow results because "
            "they are out of date."
        )
        delete_tolerating_restrict(
            deprecated, "deprecated workflow results", deadline=deadline
        )

    # Delete all workflow results that were soft-deleted longer than the retention
    # window ago. Independent of the deprecation clause above: stamped rows
    # are purged regardless of ``name`` and regardless of whether a subject
    # link survives — a soft-deleted result belongs to a deleted container,
    # and its subject links may already be gone.
    soft_deleted = WorkflowResult.objects.filter(
        deleted_at__lt=timezone.now() - settings.TOPOBANK_DELETE_DELAY
    )
    count = soft_deleted.count()
    if count:
        _log.info(
            "Custodian: Deleting %d workflow results because they were "
            "soft-deleted more than %s ago.",
            count,
            settings.TOPOBANK_DELETE_DELAY,
        )
        delete_tolerating_restrict(
            soft_deleted, "soft-deleted workflow results", deadline=deadline
        )

    # Delete all ZIP containers of workflow results (they are just temporary
    # download bundles and can be rebuilt at any time)
    temporary_delay = getattr(
        settings, "TOPOBANK_TEMPORARY_DELAY", settings.TOPOBANK_DELETE_DELAY
    )
    q = ResultZipContainer.objects.filter(
        updated_at__lt=timezone.now() - temporary_delay
    )
    count = q.count()
    if count:
        _log.info(
            f"Custodian: Deleting {count} temporary ZIP containers of workflow results."
        )
        with transaction.atomic():
            # The archives of all of them first, in one order
            lock_archives(q)
            q.delete()

    # Update WorkflowResults stuck in pending state with no Celery task assigned
    q = WorkflowResult.objects.filter(
        task_state=WorkflowResult.PENDING,
        task_id__isnull=True,
        created_at__lt=timezone.now() - timedelta(days=1),
    )
    if q.count() > 0:
        _log.info(
            f"Custodian: Updating {q.count()} workflow results because they are stuck in pending state"
            " with no task assigned."
        )
        q.update(
            task_state=WorkflowResult.FAILURE, task_error="Workflow failed to launch."
        )

    # Fail WorkflowResults whose task was dispatched but never picked up.
    # ``task_id`` set with the row still PENDING means the message was
    # published. The lost-task reaper (``taskapp.custodian``) deliberately
    # ignores these, because a queued-but-unreserved message is invisible to
    # ``inspect`` and would look lost while being perfectly healthy. That
    # ambiguity fades with time: no message legitimately waits in a queue for
    # this long, so anything still PENDING past the horizon has no message
    # behind it any more - acknowledged by a worker that died with it, dropped
    # in a broker restart, or revoked - and nothing else will ever move the
    # row.
    horizon = getattr(
        settings, "TOPOBANK_ANALYSIS_PENDING_HORIZON", DEFAULT_PENDING_HORIZON
    )
    # Rows from before the submission time was recorded have none; a
    # comparison with NULL matches nothing, so those were never failed. They
    # are judged by when the row was created.
    cutoff = timezone.now() - horizon
    q = WorkflowResult.objects.filter(
        Q(task_submission_time__lt=cutoff)
        | Q(task_submission_time__isnull=True, created_at__lt=cutoff),
        task_state=WorkflowResult.PENDING,
        task_id__isnull=False,
    )
    count = q.count()
    if count:
        _log.info(
            "Custodian: Failing %d workflow results whose task was submitted "
            "more than %s ago but never picked up by a worker.",
            count,
            horizon,
        )
        q.update(task_state=WorkflowResult.FAILURE, task_error=LOST_MESSAGE_ERROR)

    discard_abandoned_staging()


def discard_abandoned_staging(now=None):
    """Delete the staging folders of runs that can no longer publish them.

    A run writes its files to a staging folder and deletes it when it ends
    (`tasks.execute_workflow`). A worker that is killed leaves the folder
    behind, whatever becomes of the result afterwards: failed as lost,
    submitted again or deleted. Each folder records when the worker has killed
    its run at the latest (`WorkflowResultStaging.expires_at`, from the hard
    time limit the worker enforces), so an expired folder belongs to no run. That is
    not `reclaim_after`, which `TOPOBANK_TASK_RECLAIM_AFTER` may set below
    the time a run is allowed: a run taken over may still be writing. A run
    without a known limit is not bounded, and its folder is kept. Returns
    how many folders were deleted."""
    now = now or timezone.now()
    abandoned = WorkflowResultStaging.objects.filter(
        expires_at__lt=now
    ).select_related("folder")
    discarded = 0
    for record in abandoned.iterator():
        try:
            WorkflowResultStaging.discard(record.folder)
        except Exception:  # the next pass tries again
            _log.exception(
                "Custodian: could not discard staging folder %s of workflow "
                "result %s (task %s).",
                record.folder_id,
                record.result_id,
                record.task_id,
            )
        else:
            discarded += 1
    if discarded:
        _log.info(
            "Custodian: Deleted %d staging folders of workflow runs that "
            "ended without cleaning up.",
            discarded,
        )
    return discarded


ABANDONED_WAIT_ERROR = (
    "This workflow stopped waiting for one of its dependencies: the worker "
    "that was checking on the dependency disappeared. Submit this workflow "
    "again."
)


def fail_abandoned_waiters(now=None):
    """Fail the workflows that wait for a dependency with nobody polling it.

    A run that finds a dependency unfinished re-queues itself, and each poll
    pushes `WorkflowResult.task_wait_deadline` on. A row still waiting past
    it has no poll left: the process died between claiming the row and
    publishing the poll, or the poll was lost with its worker. The lost-task
    reaper cannot tell (it only judges rows in ``STARTED``), and nothing else
    would ever move the row. A row waiting for its chord has no deadline and
    is left alone. Returns how many rows were failed.
    """
    now = now or timezone.now()
    failed = WorkflowResult.objects.filter(
        task_state=WorkflowResult.PENDING_DEPENDENCIES,
        task_wait_deadline__lt=now,
    ).update(
        task_state=WorkflowResult.FAILURE,
        task_error=ABANDONED_WAIT_ERROR,
        task_end_time=now,
        task_wait_deadline=None,
    )
    if failed:
        _log.warning(
            "Custodian: failed %d workflow(s) whose poll for a dependency was "
            "lost.",
            failed,
        )
    return failed
