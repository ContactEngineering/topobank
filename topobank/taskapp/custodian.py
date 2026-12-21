"""
Reaping of tasks whose worker disappeared.

A row can sit in ``STARTED`` forever, and nothing in the normal task machinery
will ever move it:

``task_acks_late`` is off, so the broker acknowledges a message the moment a
worker *receives* it. If that worker then dies — OOM killer, container restart,
node drain, a forced service update, a broker outage that trips
``worker_cancel_long_running_tasks_on_connection_loss`` — the message is already
gone from the broker, and no ``task_failure`` signal is raised either, because
the process that would have raised it died with the task. The self-reported
state is left at ``STARTED`` and the UI shows a task that has been "running" for
days.

Neither of the two obvious detectors works here:

* **The result backend cannot tell us.** Celery reports ``PENDING`` for a task
  id it has never heard of, and ``_CELERY_STATE_MAP`` maps that to our
  ``PENDING``: "vanished" and "not started yet" are indistinguishable through
  ``AsyncResult``.
* **A duration threshold is the wrong question.** Analyses already carry hard
  and soft time limits (see ``analysis.tasks``), so a task that genuinely runs
  too long fails itself. Anything still ``STARTED`` past that limit has no
  process behind it at all — and picking a cutoff would either kill legitimate
  long runs or leave zombies lying around for hours.

So ask the workers instead. ``inspect()`` reports the task ids that are
executing, reserved or scheduled across the whole fleet. A row in ``STARTED``
whose ``task_id`` no worker knows about is dead by construction: ``STARTED``
means some worker had it and began executing it, so if nobody holds it now,
nobody ever will.

Three guardrails keep that inference honest:

1. If *no* worker replies at all, judge no run the workers could still hold. A
   broker outage or a network partition must never be turned into a mass
   failure.
2. A row must look lost on two consecutive passes before it is failed. This
   covers the small windows where a task is momentarily invisible — between
   finishing and saving its state, or re-queued by a retry.
3. Rows younger than ``min_age`` are never considered, so a task that has just
   been picked up is never a candidate.

Only ``STARTED`` is safe to reap this way. A ``PENDING`` row with a task id may
simply be sitting in the queue: ``inspect`` cannot see messages that no worker
has reserved yet, so those would look lost while being perfectly healthy.
``PENDING`` is judged by age instead (`fail_expired_claims`): a claim older
than the task's hard time limit has no message that will ever run it, because
a message delivered that late is refused (``utils.claim_started``). The model
already reports such a row as failed (``TaskStateModel.get_task_state``); the
sweep records it, so that everything that reads the stored state (the API, the
dashboard) sees the failure too, also for measurements, which no other sweep
covers. Workflow results are excluded (``PENDING_CLAIMS_EXPIRE``):
`schedule_workflow` runs a late message, so ``analysis.custodian`` declares a
pending one lost only after a much longer horizon.

A run handed to a task backend (see ``TaskStateModel.task_backend``) is held by
no worker, so the workers cannot vouch for it, and nothing on the row says
which runner has a run. So of a model that hands its runs to a backend no run
is judged before it is older than the task's hard time limit (see
``taskapp.utils.reclaim_after``): past it a worker has killed any Celery run,
and a backend has had as long to end its run, so a run that old is dead
whichever runner had it, with or without an answer from the workers. A model
without a backend is judged by the workers alone, as above.

What a lost run left behind is cleaned up (``TaskStateModel.task_lost``) once
it can no longer record: a run on a backend at once, since its result is
refused once the run has been failed (``TaskStateModel.complete_task``). A
Celery run may still record its result after it has been given up, as the
workers can be wrong about it, so its files go only once it is older than the
hard time limit, past which no worker runs it: at once if it already is, else
on a later pass (``clean_up_lost_runs``), which finds the run in ``LostRun``
even if the row has been dispatched again meanwhile. Without a hard time limit
nothing bounds a Celery run, and its files are kept.
"""

import logging
from datetime import timedelta

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.utils import timezone

from .celeryapp import app
from .models import LostRun, SweepResult, TaskStateModel
from .utils import expired_claim_error, reclaim_after, task_dispatch

_log = logging.getLogger(__name__)

#: A row must have started at least this long ago to be considered.
DEFAULT_MIN_AGE = timedelta(minutes=15)

#: Where the previous pass's candidates are remembered, for guardrail 2. Losing
#: this (cache eviction, Redis restart) costs one extra pass, nothing more.
SUSPECT_CACHE_KEY = "taskapp-custodian-lost-task-candidates"
SUSPECT_CACHE_SECONDS = 3600

#: Seconds to wait for workers to answer the broadcast. Generous on purpose:
#: a false "nobody knows this task" is what we are trying hard to avoid, and
#: this runs on a schedule where a few seconds cost nothing.
INSPECT_TIMEOUT = 10.0

LOST_TASK_ERROR = (
    "The worker running this task disappeared before it finished (a restarted "
    "container, a lost node, or the task was killed, for instance because it ran "
    "out of memory). No result was produced. Please run it again."
)


def task_state_models():
    """Every concrete model that carries task state."""
    return [
        model
        for model in apps.get_models()
        if issubclass(model, TaskStateModel) and not model._meta.abstract
    ]


def _task_ids_in(reply):
    """Collect task ids from one ``inspect`` reply."""
    ids = set()
    for entries in (reply or {}).values():
        for entry in entries or []:
            if not isinstance(entry, dict):
                continue
            # `active`/`reserved` report the task directly, `scheduled` wraps it
            # in an eta entry with the task under "request".
            task_id = entry.get("id") or (entry.get("request") or {}).get("id")
            if task_id:
                ids.add(str(task_id))
    return ids


def live_task_ids(timeout=INSPECT_TIMEOUT):
    """
    Task ids the worker fleet currently knows about.

    Returns ``None`` if no worker answered, which callers must treat as "no
    information" rather than "nothing is running".
    """
    inspect = app.control.inspect(timeout=timeout)
    live = set()
    answered = False
    for name in ("active", "reserved", "scheduled"):
        try:
            reply = getattr(inspect, name)()
        except Exception as exc:
            # Deliberately broad: a broker problem surfaces as any of a dozen
            # kombu/redis/socket errors, and every one of them means the same
            # thing here - we did not learn anything and must not act.
            _log.warning("Custodian: could not inspect %s tasks: %s", name, exc)
            return None
        if reply:
            answered = True
            live |= _task_ids_in(reply)
    if not answered:
        return None
    return live


def _propagate_to_parent(obj, error):
    """Fail the parent of a reaped dependency, so it stops waiting for a chord."""
    metadata = getattr(obj, "metadata", None) or {}
    parent_id = metadata.get("parent_workflow_result_id")
    if not parent_id:
        return
    from topobank.analysis.tasks import _fail_parent_on_dependency_failure

    # The helper copies error and traceback off the dependency, so reflect the
    # values we just wrote to the database onto the in-memory instance.
    obj.task_error = error
    obj.task_traceback = None
    _fail_parent_on_dependency_failure(parent_id, obj, "custodian")


def lost_after(min_age=DEFAULT_MIN_AGE):
    """How old a run of a model with a task backend must be to count as lost:
    the hard time limit of `task_dispatch`, the task `run_task` would have sent
    it as (see `reclaim_after`), past which no worker holds it, and at least
    `min_age`. None without a hard time limit: then only the workers can tell
    (see module docstring)."""
    limit = reclaim_after(task_dispatch)
    if limit is None:
        return None
    return max(min_age, timedelta(seconds=limit))


def _has_backend(model):
    """Whether `model` hands its runs to a task backend; False also if the
    backend cannot be loaded (its runs are then judged as Celery runs)."""
    try:
        return model().task_backend() is not None
    except Exception:
        _log.exception(
            "Custodian: cannot load the task backend of %s.", model.__name__
        )
        return False


def find_lost(live, min_age=DEFAULT_MIN_AGE):
    """Rows in ``STARTED`` whose run nobody holds any more.

    ``live`` holds the task ids the workers know, or is None if no worker
    answered. A run is lost once it is older than ``min_age`` and no worker
    reports it, which needs an answer from the workers. Of a model that hands
    its runs to a task backend (whose runs no worker reports), a run is lost
    once it is older than `lost_after` and no worker reports it, with or
    without an answer; without a hard time limit such a model is judged by
    the workers like any other.
    """
    now = timezone.now()
    backend_age = lost_after(min_age)
    lost = []
    for model in task_state_models():
        if backend_age is not None and _has_backend(model):
            age = backend_age
        elif live is None:
            continue
        else:
            age = min_age
        # Deliberately not deferring columns: `mark_lost` reads `metadata` to
        # find a waiting parent, and a deferred load would turn that into a
        # query per row. In a healthy system this queryset is empty anyway.
        # All rows, also those a default manager hides (deleted, say)
        queryset = model.all_objects.filter(
            task_state=model.STARTED, task_start_time__lt=now - age
        ).exclude(task_id=None)
        for obj in queryset.iterator():
            if live is not None and str(obj.task_id) in live:
                continue
            lost.append(obj)
    return lost


def expired_claims(now=None):
    """The claims `fail_expired_claims` would fail, as ``(model, queryset)``.

    Only models whose claims expire (``PENDING_CLAIMS_EXPIRE``); empty without
    a hard time limit.
    """
    limit = reclaim_after(task_dispatch)
    if limit is None:
        return []
    cutoff = (now or timezone.now()) - timedelta(seconds=limit)
    return [
        (
            model,
            # All rows, also those a default manager hides (deleted, say)
            model.all_objects.filter(
                task_state=model.PENDING, task_submission_time__lt=cutoff
            ).exclude(task_id=None),
        )
        for model in task_state_models()
        if model.PENDING_CLAIMS_EXPIRE
    ]


def fail_expired_claims(now=None):
    """Record as failed the claims that can no longer run.

    A row dispatched with `run_task` that is still ``PENDING`` under a task id
    more than the task's hard time limit after its dispatch has no message left
    that will run it: the message was never sent, was lost with the broker or a
    worker, or would be refused on delivery (``utils.claim_started``). The row
    already reads as failed (``TaskStateModel.get_task_state``) and may be
    dispatched again (``utils.claim_pending``); this writes the failure, with
    the error ``utils.fail_expired_claim`` records when such a message is
    delivered. A newer dispatch resets the submission time, so it is never
    caught. Safe without an answer from the workers: no worker can still run
    such a claim.

    Models dispatched otherwise (``PENDING_CLAIMS_EXPIRE = False``: workflow
    results, whose late messages still run) are left alone. Returns how many
    rows were failed; without a hard time limit, none.
    """
    limit = reclaim_after(task_dispatch)
    now = now or timezone.now()
    failed = 0
    for model, queryset in expired_claims(now):
        count = queryset.update(
            task_state=model.FAILURE,
            task_end_time=now,
            task_error=expired_claim_error(limit),
        )
        if count:
            _log.warning(
                "Custodian: failed %d %s claim(s) that waited in the queue for "
                "more than %g seconds.",
                count,
                model.__name__,
                limit,
            )
        failed += count
    return failed


def _may_still_record(obj, now):
    """Whether the run of `obj`, failed as lost, may still record its result:
    a Celery run (one of a model without a task backend) younger than the hard
    time limit, or any Celery run without such a limit (see module docstring)."""
    if _has_backend(type(obj)):
        return False
    limit = reclaim_after(task_dispatch)
    if limit is None or obj.task_start_time is None:
        return True
    return obj.task_start_time >= now - timedelta(seconds=limit)


def _clean_up(obj, task_id=None):
    """Clean up after the lost run `task_id` of `obj`. Returns whether that
    went through."""
    try:
        obj.task_lost(task_id=task_id)
    except Exception:  # cleanup; the run is failed either way
        _log.exception(
            "Custodian: cleaning up after lost %s %s failed.", type(obj).__name__, obj.pk
        )
        return False
    return True


def mark_lost(obj, error=LOST_TASK_ERROR):
    """
    Transition one row to FAILURE. Returns whether it was still lost.

    The filtered ``update()`` makes this a no-op unless the row is still in the
    run that was judged lost: in ``STARTED`` under the same task id and start
    time. A task that finished between the sweep's two passes, a forced
    dispatch that started a new run, or a redelivery that took the run over
    with a new start time is never failed.

    What the run left behind is cleaned up at once if the run can no longer
    record, else by a later `clean_up_lost_runs` (see module docstring).
    """
    now = timezone.now()
    updated = type(obj).all_objects.filter(
        pk=obj.pk,
        task_state=obj.STARTED,
        task_id=obj.task_id,
        task_start_time=obj.task_start_time,
    ).update(
        task_state=obj.FAILURE,
        task_error=error,
        task_end_time=now,
    )
    if not updated:
        return False
    _propagate_to_parent(obj, error)
    if _may_still_record(obj, now):
        _log.info(
            "Custodian: keeping the files of lost %s %s (task %s) until its run "
            "is past the hard time limit.",
            type(obj).__name__,
            obj.pk,
            obj.task_id,
        )
        if obj.task_start_time is not None:
            LostRun.objects.get_or_create(
                content_type=ContentType.objects.get_for_model(type(obj)),
                object_id=obj.pk,
                task_id=obj.task_id,
                defaults={"started_at": obj.task_start_time},
            )
    else:
        _clean_up(obj)
    return True


def clean_up_lost_runs(now=None):
    """Clean up after the Celery runs failed as lost before the hard time
    limit, now that they are past it and can no longer record (see module
    docstring). The runs are remembered in `LostRun`, so a row dispatched again
    in the meantime does not hide its lost run. A run that recorded its result
    after all keeps what it recorded (`task_lost` deletes only files nothing
    references). Returns how many runs were cleaned up."""
    limit = reclaim_after(task_dispatch)
    if limit is None:
        return 0
    now = now or timezone.now()
    cleaned = 0
    due = LostRun.objects.filter(
        started_at__lt=now - timedelta(seconds=limit)
    ).select_related("content_type")
    for record in due.iterator():
        model = record.content_type.model_class()
        obj = (
            None
            if model is None
            else model.all_objects.filter(pk=record.object_id).first()
        )
        # A deleted row took its files along
        if obj is None or _clean_up(obj, task_id=record.task_id):
            record.delete()
            cleaned += obj is not None
    return cleaned


@app.task
def reap_lost_tasks(
    min_age_minutes=None, require_confirmation=True, dry_run=False
):
    """
    Fail rows whose worker died. Scheduled by Celery beat; see module docstring.

    ``require_confirmation`` implements the two-pass rule and should only be
    turned off for a one-off cleanup of a backlog that is known to be dead.
    """
    min_age = (
        DEFAULT_MIN_AGE
        if min_age_minutes is None
        else timedelta(minutes=int(min_age_minutes))
    )

    # Runs whose result is in storage, but was never recorded (its
    # notification lost), are recorded rather than failed as lost
    # Only a run whose result is known to be missing is failed as lost: those
    # of a run, or a model, whose results could not be looked for are spared
    # this pass
    recorded = 0
    unchecked = set()
    unswept = []
    if not dry_run:
        for model in task_state_models():
            try:
                swept = model.sweep_unrecorded_results() or SweepResult()
            except Exception:
                unswept.append(model)
                _log.exception(
                    "Custodian: could not record the stored results of %s.",
                    model.__name__,
                )
                continue
            recorded += swept.recorded
            unchecked |= set(swept.unchecked)
        if recorded:
            _log.info("Custodian: recorded %d stored result(s).", recorded)

    live = live_task_ids()
    if live is None:
        _log.warning(
            "Custodian: no Celery worker answered; only runs of a model with a "
            "task backend that are older than the hard time limit are swept."
        )

    candidates = find_lost(live, min_age=min_age)
    candidate_ids = {str(obj.task_id) for obj in candidates}

    if require_confirmation:
        previous = set(cache.get(SUSPECT_CACHE_KEY) or ())
        # Without an answer from the workers, the suspects the workers judge
        # were not judged this pass: keep them for the next
        if live is None:
            if candidate_ids:
                cache.set(
                    SUSPECT_CACHE_KEY, candidate_ids | previous, SUSPECT_CACHE_SECONDS
                )
        else:
            cache.set(SUSPECT_CACHE_KEY, candidate_ids, SUSPECT_CACHE_SECONDS)
        confirmed = [obj for obj in candidates if str(obj.task_id) in previous]
        if len(confirmed) < len(candidates):
            _log.info(
                "Custodian: %d task(s) look lost for the first time; they will be "
                "failed on the next pass if they still look lost.",
                len(candidates) - len(confirmed),
            )
    else:
        confirmed = candidates

    # Still suspects, but not failed before their results could be looked for
    spared = [
        obj
        for obj in confirmed
        if str(obj.task_id) in unchecked or isinstance(obj, tuple(unswept))
    ]
    if spared:
        _log.warning(
            "Custodian: %d task(s) look lost, but their stored results could not "
            "be looked for; they are not failed this pass.",
            len(spared),
        )
        confirmed = [obj for obj in confirmed if obj not in spared]

    if dry_run:
        for obj in confirmed:
            _log.info(
                "Custodian: would fail %s %s (task %s)",
                type(obj).__name__,
                obj.pk,
                obj.task_id,
            )
        return {
            "skipped": live is None and not candidates,
            "candidates": len(candidates),
            "failed": 0,
            "would_fail": len(confirmed),
        }

    expired = fail_expired_claims()

    failed = 0
    for obj in confirmed:
        if mark_lost(obj):
            failed += 1
            _log.warning(
                "Custodian: failed %s %s as lost (task %s).",
                type(obj).__name__,
                obj.pk,
                obj.task_id,
            )
    if failed:
        _log.warning("Custodian: failed %d task(s) as lost.", failed)
    cleaned = clean_up_lost_runs()
    if cleaned:
        _log.info(
            "Custodian: cleaned up after %d run(s) failed as lost earlier.", cleaned
        )
    # Workflows waiting for a dependency are not in STARTED; one whose poll was
    # lost is told by its deadline. Only judged while workers answer
    # (guardrail 1): with none up, no poll runs and every deadline passes.
    abandoned = 0
    if live is not None:
        from topobank.analysis.custodian import fail_abandoned_waiters

        abandoned = fail_abandoned_waiters()
    # Without an answer from the workers only the runs of models with a task
    # backend were judged; the pass was skipped only if there were none of
    # those either
    return {
        "skipped": live is None and not candidates,
        "candidates": len(candidates),
        "failed": failed,
        "abandoned_waiters": abandoned,
        "expired_claims": expired,
        "recorded": recorded,
        "spared": len(spared),
    }
