import importlib
import logging
import os
import sys
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Optional
from uuid import UUID

from celery.exceptions import Ignore
from celery.utils import uuid
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import transaction
from django.db.models import ProtectedError, Q, RestrictedError
from django.utils import timezone

from ..exceptions import TaskBackendError
from ..settings import defaults
from .celeryapp import app
from .models import Dependency, TaskStateModel, Version

_log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def in_celery_worker_process() -> bool:
    """
    Detect whether we are running within a Celery worker process.

    Uses SERVICE_NAME environment variable if available (preferred, set by docker-compose),
    otherwise falls back to sys.argv inspection.

    Returns
    -------
    bool
        True if running in a Celery worker process, False otherwise.

    Notes
    -----
    This function is cached after first call since the process type doesn't change
    during runtime. The SERVICE_NAME approach is more reliable than sys.argv inspection
    because:
    - It works regardless of how celery is invoked (direct, via python -m, etc.)
    - It's explicitly set in the deployment configuration
    - It's inherited by child processes correctly
    """
    # Preferred: Check SERVICE_NAME environment variable (set in docker-compose.yml)
    service_name = os.environ.get("SERVICE_NAME", "")
    if service_name:
        # celery-analysis, celery-quick are workers; celery-beat is not
        return service_name.startswith("celery-") and "beat" not in service_name

    # Fallback: sys.argv inspection (less reliable)
    # See: https://stackoverflow.com/questions/39003282/how-can-i-detect-whether-im-running-in-a-celery-worker
    return bool(
        sys.argv and sys.argv[0].endswith("celery") and "worker" in sys.argv
    )


PENDING = "pe"
PENDING_DEPENDENCIES = "pd"
STARTED = "st"
RETRY = "re"
FAILURE = "fa"
SUCCESS = "su"
NOTRUN = "no"

TASK_STATE_CHOICES = (
    (PENDING, "pending"),
    (PENDING_DEPENDENCIES, "pending dependencies"),
    (STARTED, "started"),
    (RETRY, "retry"),
    (FAILURE, "failure"),
    (SUCCESS, "success"),
    (NOTRUN, "not run"),
)


class ConfigurationException(Exception):
    pass


def _get_package_version_tuple(pkg_name, version_expr):
    """

    :param pkg_name: name of the package which is used in import statement
    :param version_expr: expression used to get the version from already imported module
    :return: version tuple
    """
    mod = importlib.import_module(pkg_name)

    version = eval(version_expr, {pkg_name: mod})

    version_tuple = version.split(".")

    try:
        major: int = int(version_tuple[0])
    except:  # noqa: E722
        # If the first part is not an integer, we treat the whole string as "extra"
        # and set major/minor/micro to 0. This is to handle cases like NuMPI's
        # git hashes (e.g. f0feec2+dirty).
        return 0, 0, None, version

    try:
        minor: int = int(version_tuple[1])
    except:  # noqa: E722
        minor = 0
        micro = None
        s = f"{version_tuple[0]}"
        try:
            extra: str = version[len(s):]
        except:  # noqa: E722
            extra = None
        return major, minor, micro, extra

    try:
        # because of version strings like '0.51.0+0.g2c488bd.dirty'
        micro: int = int(version_tuple[2].split("+")[0])
        s = f"{version_tuple[0]}.{version_tuple[1]}.{micro}"
    except:  # noqa: E722
        micro = None
        s = f"{version_tuple[0]}.{version_tuple[1]}"

    try:
        extra: str = version[len(s):]  # the rest of the version string
        # Don't strip leading dot if it's followed by dev or other indicators
        # only if it was part of the s string.
        # Actually, let's look at the failing case:
        # version = '1.66.3.dev96+g53c1c0d2.dirty'
        # s = '1.66.3'
        # extra = '.dev96+g53c1c0d2.dirty'
        # result = '1.66.3.dev96+g53c1c0d2.dirty'
        pass
    except:  # noqa: E722
        extra = None

    if extra == "":
        extra = None

    return major, minor, micro, extra


@transaction.atomic(durable=True)
def get_package_version(pkg_name, version_expr):
    """
    Return version instance for currently installed version of a package.
    The function creates the entry in the dependency and version tables if
    they are missing. This serves to track versions of packages that are used
    for generating analysis results.

    Parameters
    ----------
    pkg_name : str
        name of the package which is used in import statement
    version_expr : str
        expression (Python code) used to get the version from already
        imported module

    Returns
    -------
    version : Version
        Instance of the Version class
    """
    major, minor, micro, extra = _get_package_version_tuple(pkg_name, version_expr)

    # create dependency object if it does not yet exist
    dep, created = Dependency.objects.get_or_create(import_name=pkg_name)

    # make sure the current version of the dependency is available in database
    try:
        version, created = Version.objects.get_or_create(
            dependency=dep, major=major, minor=minor, micro=micro, extra=extra
        )
    except Version.MultipleObjectsReturned:
        # Databases written before the unique constraint was fixed can contain
        # duplicate rows for the same version, because PostgreSQL treated the
        # NULL `micro`/`extra` of the old `unique_together` as distinct. The
        # `get()` inside `get_or_create()` then fails and takes every analysis
        # down with it. Settle on the oldest row so that analyses keep running;
        # taskapp migration 0003 merges the duplicates away for good.
        version = (
            Version.objects.filter(
                dependency=dep, major=major, minor=minor, micro=micro, extra=extra
            )
            .order_by("id")
            .first()
        )
        _log.warning(
            "Found duplicate Version rows for %s %s.%s (micro=%s, extra=%s); "
            "using the oldest (id=%s). Run the taskapp migrations to remove the "
            "duplicates.",
            pkg_name,
            major,
            minor,
            micro,
            extra,
            version.id,
        )

    return version


def hard_time_limit(celery_task) -> Optional[float]:
    """Seconds after which the worker kills a run of ``celery_task``, or None
    if nothing does. Unlike `reclaim_after` this is a limit the worker
    enforces, so it is the one to use before destroying what a run works on.
    """
    # Resolved as the worker does: per message, then per task, then globally
    limits = getattr(celery_task.request, "timelimit", None) or (None, None)
    return limits[0] or celery_task.time_limit or celery_task.app.conf.task_time_limit


def hard_deadline(celery_task, enclosing=None) -> Optional[datetime]:
    """When the worker has killed the run of ``celery_task`` in progress at the
    latest, or None if that is not known.

    A run that the task of another one executes in its own process (``.apply()``,
    or a plain call) has no limits of its own, whatever its task declares: it
    ends with the enclosing run. Its deadline is ``enclosing``, which the caller
    passes on.
    """
    request = celery_task.request
    if request.is_eager or request.called_directly:
        return enclosing
    limit = hard_time_limit(celery_task)
    return None if limit is None else timezone.now() + timedelta(seconds=limit)


def reclaim_after(celery_task) -> Optional[float]:
    """Seconds after which a run under ``celery_task``'s id may be taken over.

    ``TOPOBANK_TASK_RECLAIM_AFTER`` when set; otherwise the task's hard time
    limit, past which the worker has killed the run, so that a redelivery of its
    message is the only way the task still gets done. None means never.

    The setting does not stop a run: one that is taken over may still be
    computing (see `hard_time_limit`).
    """
    configured = getattr(
        settings,
        "TOPOBANK_TASK_RECLAIM_AFTER",
        defaults.TOPOBANK_TASK_RECLAIM_AFTER,
    )
    if configured is not None:
        return configured
    return hard_time_limit(celery_task)


def claim_started(model, obj_id, task_id, reclaim_after=None):
    """Claim the row behind a delivered message for this worker.

    Moves the row to ``STARTED`` only if it still belongs to ``task_id`` and is
    waiting for a worker: ``PENDING``, or ``NOTRUN`` for a message queued by a
    caller that never persisted the pending state. A row recorded as ``STARTED``
    under the same id is taken over only once its start is older than
    ``reclaim_after`` seconds (never, if None): that is the redelivery of a run
    the worker could not finish, whereas a younger run is alive and the message
    is a duplicate.

    A claim still ``PENDING`` more than ``reclaim_after`` seconds after its
    dispatch is not claimed: it reads as failed by then and may already have
    been claimed again (see `claim_pending`), so its message must not run.
    `task_dispatch` fails such a row (`fail_expired_claim`).

    The update is a single conditional statement, so of several deliveries of the
    same message exactly one claims the row. Returns the start time recorded for
    the run if this call claimed it, else None.
    """
    now = timezone.now()
    claimable = Q(task_state__in=(TaskStateModel.PENDING, TaskStateModel.NOTRUN))
    if reclaim_after is not None:
        cutoff = now - timedelta(seconds=reclaim_after)
        claimable &= ~Q(
            task_state=TaskStateModel.PENDING, task_submission_time__lt=cutoff
        )
        claimable |= Q(task_state=TaskStateModel.STARTED) & (
            Q(task_start_time__isnull=True)
            | Q(task_start_time__lt=cutoff)
        )
    claimed = model.all_objects.filter(
        claimable, pk=obj_id, task_id=task_id
    ).update(task_state=TaskStateModel.STARTED, task_start_time=now)
    return now if claimed == 1 else None


# How often, and how long apart, a delivery retries its claim while the row has
# no task id yet. A dispatcher from before claims were introduced sends the
# message first and writes the task id afterwards, so during a rolling upgrade a
# worker can receive a message before the row names it.
# TODO(SD-1154): remove once no pre-claim dispatcher is deployed
CLAIM_RETRIES = 5
CLAIM_RETRY_DELAY = 1.0


def expired_claim_error(reclaim_after):
    """The error recorded for a claim whose message no longer runs."""
    return (
        f"The task waited in the queue for more than {reclaim_after:g} "
        "seconds and was not run."
    )


def fail_expired_claim(model, obj_id, task_id, reclaim_after):
    """Fail the row if it is still ``PENDING`` under ``task_id`` more than
    ``reclaim_after`` seconds after its dispatch.

    That is a message that waited in the queue past the time its claim may be
    taken over. The row already reads as failed (see
    `TaskStateModel.get_task_state`); this records it, unless a newer dispatch
    has claimed the row meanwhile. Returns whether the row was failed.
    """
    if reclaim_after is None:
        return False
    now = timezone.now()
    return (
        model.all_objects.filter(
            pk=obj_id,
            task_id=task_id,
            task_state=TaskStateModel.PENDING,
            task_submission_time__lt=now - timedelta(seconds=reclaim_after),
        ).update(
            task_state=TaskStateModel.FAILURE,
            task_end_time=now,
            task_error=expired_claim_error(reclaim_after),
        )
        == 1
    )


def _claim_delivery(model, obj_id, task_id, reclaim_after):
    """`claim_started`, retried while the row still has no task id at all."""
    for attempt in range(CLAIM_RETRIES + 1):
        started_at = claim_started(model, obj_id, task_id, reclaim_after)
        if started_at is not None:
            return started_at
        row = list(
            model.all_objects.filter(pk=obj_id).values_list("task_id", flat=True)
        )
        # Gone, or named after another task: no wait makes this one's claim
        if not row or row[0] is not None or attempt == CLAIM_RETRIES:
            return None
        _log.info(
            "task_dispatch: %s id=%s does not name task %s yet; retrying the "
            "claim in %.1f s.",
            model.__name__,
            obj_id,
            task_id,
            CLAIM_RETRY_DELAY,
        )
        time.sleep(CLAIM_RETRY_DELAY)
    return None  # pragma: no cover - the loop returns


@app.task(bind=True)
def task_dispatch(celery_task, cls_id, obj_id, *args, **kwargs):
    ct = ContentType.objects.get_for_id(cls_id)
    model = ct.model_class()
    task_id = celery_task.request.id
    limit = reclaim_after(celery_task)
    started_at = _claim_delivery(model, obj_id, task_id, limit)
    if started_at is None:
        if fail_expired_claim(model, obj_id, task_id, limit):
            _log.warning(
                "task_dispatch: task %s for %s id=%s waited in the queue past "
                "the time its claim may be taken over; failed it.",
                task_id,
                model.__name__,
                obj_id,
            )
            raise Ignore()
        # Duplicate delivery of a run that is already under way or finished, or a
        # message superseded by a newer dispatch of the same object, or the object
        # is gone. Either way another delivery owns the work. Ignored rather than
        # returned: a return would record a success for this task id, which the
        # live run still carries.
        _log.info(
            "task_dispatch: not running task %s for %s id=%s; the row is not "
            "waiting for this task (duplicate, superseded or deleted).",
            task_id,
            model.__name__,
            obj_id,
        )
        raise Ignore()
    try:
        obj = ct.get_object_for_this_type(id=obj_id)
    except model.DoesNotExist:
        # Ignore the task if the instance no longer exists
        raise Ignore()
    # `run_task` compares the run this delivery claimed with the row it loaded,
    # which a newer dispatch may have claimed in the meantime.
    claimed_run = (str(task_id), started_at)
    if obj.run_task(celery_task, *args, claimed_run=claimed_run, **kwargs) is False:
        raise Ignore()
    # Return True so Celery knows the task completed successfully
    # This is important for tasks that do not return anything
    return True


def claim_pending(
    model_instance: TaskStateModel, *, force: bool = False, from_states=None
) -> Optional[str]:
    """Claim ``model_instance`` for a new dispatch and persist the pending state.

    A single conditional update moves the row to ``PENDING`` under a freshly
    generated task id, unless a task is already in flight (``force=True`` claims
    regardless) or, with ``from_states``, unless the row is in one of those
    states. Of concurrent callers exactly one claims the row; the update runs in
    the caller's transaction, so a rollback releases the claim.

    A claim still ``PENDING`` past the task's hard time limit is not in flight:
    its message was never sent (see ``TaskStateModel.get_task_state``), or no
    longer runs when it is delivered (see `claim_started`), so the row may be
    claimed again.

    On success the instance carries the persisted pending state and the new task
    id is returned. Otherwise the instance's task state is reloaded from the
    database, so that a later save of the instance cannot write back a stale
    state, and None is returned.
    """
    if model_instance.pk is None:
        raise ValueError(
            f"Cannot dispatch a task for an unsaved {type(model_instance).__name__}."
        )
    task_id = UUID(uuid())
    values = TaskStateModel.pending_state_values(task_id)
    queryset = type(model_instance).all_objects.filter(pk=model_instance.pk)
    if from_states is not None:
        queryset = queryset.filter(task_state__in=from_states)
    if not force:
        in_flight = Q(task_state__in=TaskStateModel.IN_FLIGHT_STATES)
        limit = reclaim_after(task_dispatch)
        if limit is not None:
            in_flight &= ~Q(
                task_state=TaskStateModel.PENDING,
                task_submission_time__lt=timezone.now() - timedelta(seconds=limit),
            )
        queryset = queryset.exclude(in_flight)
    if queryset.update(**values) != 1:
        try:
            model_instance.refresh_from_db(
                fields=list(TaskStateModel.PENDING_STATE_FIELDS)
            )
        except type(model_instance).DoesNotExist:
            pass
        return None
    for name, value in values.items():
        setattr(model_instance, name, value)
    return str(task_id)


def submit_on_commit(
    model_instance: TaskStateModel,
    task_id: str,
    celery_queue: Optional[str] = None,
    args=(),
    kwargs=None,
):
    """Send the claimed task ``task_id`` to Celery once the transaction commits.

    The id is passed to the broker, so the worker finds the row it was claimed
    for, and a rollback of the claim cancels the dispatch. A model whose
    ``task_backend()`` names another way to run its task is handed to that
    instead (see `start_on_backend`).
    """
    celery_kwargs = {}
    if celery_queue is not None:
        # Explicit celery queue given
        celery_kwargs["queue"] = celery_queue
    elif hasattr(model_instance, "celery_queue"):
        # Static celery queue
        celery_kwargs["queue"] = model_instance.celery_queue
    elif hasattr(model_instance, "get_celery_queue"):
        # Dynamic celery queue
        celery_kwargs["queue"] = model_instance.get_celery_queue()

    content_type_id = ContentType.objects.get_for_model(model_instance).id
    obj_id = model_instance.pk
    model = type(model_instance)

    def submit_task_to_celery():
        try:
            # Resolved here, so that a backend that cannot be loaded fails the
            # row like one that fails to start
            backend = model_instance.task_backend()
            if backend is not None:
                if args or kwargs:
                    raise TypeError("A task backend takes no task arguments.")
                start_on_backend(backend, model, obj_id, str(task_id))
            else:
                task_dispatch.apply_async(
                    args=[content_type_id, obj_id] + list(args),
                    kwargs=kwargs or {},
                    task_id=str(task_id),
                    **celery_kwargs,
                )
        except Exception as exc:
            # The claim is committed but no message exists for it, and nothing
            # would ever tell: the broker reports an unknown task id as pending.
            # Fail the row, unless a newer dispatch has claimed it meanwhile.
            _log.exception(
                "Could not submit task %s for %s id=%s to the broker.",
                task_id,
                model.__name__,
                obj_id,
            )
            values = {
                "task_state": TaskStateModel.FAILURE,
                "task_end_time": timezone.now(),
                "task_error": f"The task could not be submitted to the broker: {exc}",
            }
            failed = model.all_objects.filter(
                pk=obj_id, task_id=task_id, task_state=TaskStateModel.PENDING
            ).update(**values)
            if failed and str(model_instance.task_id) == str(task_id):
                for name, value in values.items():
                    setattr(model_instance, name, value)

    # Robust: a submission that fails (or fails to record its failure) must not
    # keep the transaction's other hooks, such as the submissions of other rows
    # claimed alongside, from running
    transaction.on_commit(submit_task_to_celery, robust=True)


def start_on_backend(backend, model, obj_id, task_id):
    """Start the claimed run ``task_id`` and hand it to ``backend``.

    The run is started here, as a worker starts a delivered message (see
    `task_dispatch`), because the backend takes the instance as it is now: an
    edit after this point supersedes the run with a new dispatch, while an edit
    before it is part of what the backend gets. The backend ends the run with
    ``TaskStateModel.complete_task``.

    This runs once the dispatching transaction commits, often in a web request,
    so the backend only hands the run off (an asynchronous invocation, say) and
    returns. A backend that refuses the run (throttled, say) fails it; the
    request that dispatched it carries on.
    """
    started_at = claim_started(model, obj_id, task_id)
    if started_at is None:
        # Superseded by a newer dispatch, or gone, before it could start
        _log.info(
            "Not starting task %s for %s id=%s on its backend; the row is not "
            "waiting for it.",
            task_id,
            model.__name__,
            obj_id,
        )
        return
    # Loaded only while still in the run this call started: a forced dispatch
    # may have claimed the row for a newer run in between, whose instance must
    # not go to the backend under this run's id (as `task_dispatch` checks)
    instance = model.all_objects.filter(
        pk=obj_id,
        task_id=task_id,
        task_state=TaskStateModel.STARTED,
        task_start_time=started_at,
    ).first()
    if instance is None:
        _log.info(
            "Not handing task %s for %s id=%s to its backend; a newer dispatch "
            "superseded it after it started, or the row is gone.",
            task_id,
            model.__name__,
            obj_id,
        )
        return
    try:
        backend(instance, task_id)
    except Exception as exc:
        _log.exception(
            "The backend refused task %s for %s id=%s.", task_id, model.__name__, obj_id
        )
        error = TaskBackendError(
            f"The task could not be handed to its backend: {exc}",
            traceback.format_exc(),
        )

        def refused():
            raise error

        instance.complete_task(task_id, refused)


def run_task(
    model_instance: TaskStateModel,
    celery_queue: Optional[str] = None,
    *args,
    force: bool = False,
    from_states=None,
    **kwargs,
) -> bool:
    """Dispatch the task of ``model_instance`` unless one is already in flight.

    Claims the row (see :func:`claim_pending`), which persists the pending state,
    and submits the task once the surrounding transaction commits. Callers do not
    need to save the instance afterwards. The in-flight guard keys off the
    database, not the instance, so it also holds for stale instances and for
    concurrent callers. Pass `force=True` to deliberately re-run an in-flight
    task (e.g. an operator recompute); the run it replaces then discards its
    results. Pass `from_states` to dispatch only while the row is in one of
    those states, e.g. to process a measurement that was never processed without
    reprocessing one that was.

    Returns whether a task was dispatched.
    """
    task_id = claim_pending(model_instance, force=force, from_states=from_states)
    if task_id is None:
        _log.debug(
            "run_task: skipping dispatch for %s id=%s; task already in-flight "
            "(state=%s). Pass force=True to override.",
            type(model_instance).__name__,
            model_instance.pk,
            model_instance.task_state,
        )
        return False
    submit_on_commit(model_instance, task_id, celery_queue, args, kwargs)
    return True


#: Rows per bulk delete. Bounds the collector's memory and the size of one
#: transaction, and how many rows a single protected row sends down the
#: (slow) per-row path.
CUSTODIAN_DELETE_BATCH_SIZE = 100

#: Seconds a row found protected by a RESTRICT or PROTECT reference is left alone before
#: the custodian tries it again. Probing a protected row costs a full collector
#: walk of everything that would cascade from it; repeating that for every
#: protected row on every run is what kept the dataset purge busy for hours.
#: Override with ``settings.TOPOBANK_CUSTODIAN_PROTECTED_TTL``.
DEFAULT_CUSTODIAN_PROTECTED_TTL = 24 * 3600

#: Wall-clock budget for one custodian run, shared by all its delete steps.
#: Checked between batches, so a run can overshoot by one batch; keep it well
#: below the manager queue's stalled-queue alarm (30 min).
#: Override with ``settings.TOPOBANK_CUSTODIAN_TIME_BUDGET``.
DEFAULT_CUSTODIAN_TIME_BUDGET = timedelta(minutes=15)


def custodian_deadline():
    """Monotonic deadline for a custodian run that starts now."""
    budget = getattr(
        settings, "TOPOBANK_CUSTODIAN_TIME_BUDGET", DEFAULT_CUSTODIAN_TIME_BUDGET
    )
    return time.monotonic() + budget.total_seconds()


@dataclass
class DeleteOutcome:
    """What :func:`delete_tolerating_restrict` did with its rows."""

    #: Rows deleted (not counting rows that went with them by CASCADE).
    deleted: int = 0
    #: Rows found protected by a RESTRICT or PROTECT reference in this call.
    protected: int = 0
    #: Rows left alone because an earlier call found them protected.
    known_protected: int = 0
    #: Rows not reached because the deadline passed.
    deferred: int = 0


#: Raised by the collector when a RESTRICT or PROTECT foreign key forbids
#: deleting a row. Both abort the delete before anything is changed.
_PROTECTION_ERRORS = (RestrictedError, ProtectedError)


def _protected_cache_key(model):
    return f"custodian-restrict-protected:{model._meta.label_lower}"


def _load_protected(model, ttl):
    """Map pk -> time it was found protected, for entries younger than *ttl*.

    The cache is an optimisation only: losing it (eviction, Redis restart,
    an outage) costs one run that probes every protected row again.
    """
    try:
        entries = cache.get(_protected_cache_key(model)) or {}
    except Exception:  # noqa: BLE001 - a cache outage must not stop the purge
        _log.warning("Custodian: could not read the protected-row cache.", exc_info=True)
        return {}
    cutoff = time.time() - ttl
    return {pk: seen for pk, seen in entries.items() if seen >= cutoff}


def _store_protected(model, entries, ttl):
    try:
        if entries:
            cache.set(_protected_cache_key(model), entries, ttl)
        else:
            cache.delete(_protected_cache_key(model))
    except Exception:  # noqa: BLE001
        _log.warning("Custodian: could not write the protected-row cache.", exc_info=True)


def _lock_for_deletion(model, queryset):
    """Take the locks a model asks for before rows of it are deleted together
    (`lock_for_deletion`, e.g. the datasets of measurements, in a fixed
    order), in the surrounding transaction."""
    lock = getattr(model, "lock_for_deletion", None)
    if lock is not None:
        lock(queryset)


def delete_tolerating_restrict(
    queryset, description, *, deadline=None, batch_size=CUSTODIAN_DELETE_BATCH_SIZE
):
    """Delete the queryset's rows, skipping those protected by a RESTRICT or
    PROTECT reference.

    Downstream plugins may guard rows with RESTRICT foreign keys (e.g. sds-api:
    a result a trained model was built from) or PROTECT foreign keys (e.g.
    topobank-publication: the dataset a publication points to). A bulk delete
    aborts wholesale on the first protected row, so this

    - deletes in batches of *batch_size* rows (in pk order), so one protected
      row only sends its own batch down the per-row path;
    - remembers rows found protected (in the Django cache, for
      ``TOPOBANK_CUSTODIAN_PROTECTED_TTL`` seconds) and leaves them out of
      later calls until that expires, so protected rows are probed about once
      a day instead of on every run;
    - stops when *deadline* (a :func:`time.monotonic` value) has passed and
      reports the rest as deferred, so later steps of a custodian still run.
      The next run picks the deferred rows up again. After a failed bulk
      attempt one row is always probed, so every run makes progress.

    Returns a :class:`DeleteOutcome`.
    """
    model = queryset.model
    ttl = getattr(
        settings, "TOPOBANK_CUSTODIAN_PROTECTED_TTL", DEFAULT_CUSTODIAN_PROTECTED_TTL
    )
    known = _load_protected(model, ttl)

    pks = list(queryset.order_by("pk").values_list("pk", flat=True).distinct())
    # The cache is per model and shared by all querysets on it (e.g. the
    # deprecated and the soft-deleted analyses), so entries outside this
    # queryset are kept; `_load_protected` drops them once they expire.
    candidates = [pk for pk in pks if pk not in known]

    outcome = DeleteOutcome(known_protected=len(pks) - len(candidates))

    def out_of_time():
        return deadline is not None and time.monotonic() >= deadline

    for start in range(0, len(candidates), batch_size):
        if out_of_time():
            outcome.deferred = len(candidates) - start
            break
        batch = candidates[start : start + batch_size]
        # Each attempt in its own savepoint: a guard raising once Django's
        # delete has begun writing (e.g. from a signal) must roll back only
        # that attempt, also when the caller holds a transaction.
        try:
            with transaction.atomic():
                _lock_for_deletion(model, queryset.filter(pk__in=batch))
                _, per_model = queryset.filter(pk__in=batch).delete()
            outcome.deleted += per_model.get(model._meta.label, 0)
            continue
        except _PROTECTION_ERRORS:
            pass
        # Something in this batch is protected: find it row by row. The first
        # row is probed even past the deadline: otherwise a bulk attempt that
        # uses up the budget would leave this batch unchanged on every run,
        # and nothing after it would ever be reached.
        rows = list(queryset.filter(pk__in=batch).order_by("pk"))
        for i, obj in enumerate(rows):
            if i > 0 and out_of_time():
                outcome.deferred = len(rows) - i + len(candidates) - start - len(batch)
                break
            try:
                with transaction.atomic():
                    obj.delete()
                outcome.deleted += 1
            except _PROTECTION_ERRORS:
                known[obj.pk] = time.time()
                outcome.protected += 1
        if outcome.deferred:
            break

    _store_protected(model, known, ttl)

    if outcome.deleted:
        _log.info("Custodian: deleted %d %s.", outcome.deleted, description)
    if outcome.protected or outcome.known_protected:
        _log.info(
            "Custodian: skipped %d %s protected by RESTRICT or PROTECT references "
            "(%d newly found, %d known from earlier runs).",
            outcome.protected + outcome.known_protected,
            description,
            outcome.protected,
            outcome.known_protected,
        )
    if outcome.deferred:
        _log.warning(
            "Custodian: time budget used up; deferred %d %s to the next run.",
            outcome.deferred,
            description,
        )
    return outcome
