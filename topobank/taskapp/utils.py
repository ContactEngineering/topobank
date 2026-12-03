import importlib
import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from typing import Optional

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import transaction
from django.db.models import ProtectedError, RestrictedError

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


@app.task(bind=True)
def task_dispatch(celery_task, cls_id, obj_id, *args, **kwargs):
    ct = ContentType.objects.get_for_id(cls_id)
    try:
        obj = ct.get_object_for_this_type(id=obj_id)
        obj.run_task(celery_task, *args, **kwargs)
        # Return True so Celery knows the task completed successfully
        # This is important for tasks that do not return anything
        return True
    except ct.model_class().DoesNotExist:
        # Ignore the task if the instance no longer exists
        return None


def run_task(
    model_instance: TaskStateModel,
    celery_queue: Optional[str] = None,
    *args,
    force: bool = False,
    **kwargs,
):
    # Guard against re-dispatching a task that is already in flight. This
    # prevents the re-entrant dispatch that happens when `refresh_cache` mutates
    # significant fields and its terminal `save()` re-enters `run_task` (the
    # outer task has already set state to STARTED at that point), as well as
    # duplicate dispatches from repeated webhook deliveries. Pass `force=True`
    # to deliberately re-run an in-flight task (e.g. an operator recompute).
    if not force and model_instance.task_state in TaskStateModel.IN_FLIGHT_STATES:
        _log.debug(
            "run_task: skipping dispatch for %s id=%s; task already in-flight "
            "(state=%s). Pass force=True to override.",
            type(model_instance).__name__,
            model_instance.id,
            model_instance.task_state,
        )
        return
    model_instance.set_pending_state(autosave=False)
    # Only submit this on_commit, once save() has finalized and everything
    # has been flushed to the database (including a possible 'pe'nding state)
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

    def submit_task_to_celery():
        model_instance.task_id = task_dispatch.apply_async(
            args=[
                ContentType.objects.get_for_model(model_instance).id,
                model_instance.id,
            ]
            + list(args),
            kwargs=kwargs,
            **celery_kwargs,
        ).id
        model_instance.save(update_fields=["task_id"])

    transaction.on_commit(submit_task_to_celery)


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
