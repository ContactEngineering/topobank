"""Processing a measurement elsewhere than in the Celery worker.

topobank claims a measurement's run, builds the request (`build_request`) and
hands it to the backend that ``TOPOBANK_PROCESSING_BACKEND`` names: a function
``submit(request)`` that receives the request as a JSON-safe dict, hands it to
its runtime (an asynchronous invocation, say) and returns; raising fails the
run. The runtime calls `topobank_file_processing.handler.run` with the request,
in a folder of its own for each attempt within the run's folder (see
`attempt_target`), and its report comes back to `record_report`, the same
recording path a run in the Celery worker takes.

A runtime that reports by storing the run's ``result.json`` (all of them do)
can leave the recording to a storage notification: `parse_result_key` tells
the key of a report, and `record_result_file` records it. A report whose
notification is lost is recorded by the custodian
(`sweep_unrecorded_results`) where ``TOPOBANK_PROCESSING_REPORTS_IN_STORAGE``
is set.
"""

import inspect
import json
import logging
import math
import posixpath
import re
import warnings
from datetime import timedelta

from django.conf import settings
from django.core.files.storage import default_storage
from django.db import DataError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.module_loading import import_string
from topobank_file_processing.files import RESULT_FILENAME
from topobank_file_processing.schemas import RunReport

from ..settings import defaults

_log = logging.getLogger(__name__)

#: How long a run's report may wait for its storage notification before the
#: custodian records it itself (`sweep_unrecorded_results`), by default
DEFAULT_RESULT_SWEEP_GRACE = timedelta(minutes=5)

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


#
# Handing a run over
#


def build_request(topography, task_id):
    """The request to process the run `task_id` of `topography`: its data file,
    its parameters (with the deployment's steps) and the run's folder
    (`Topography.processing_folder`), within which each attempt writes into a
    folder of its own (`attempt_target`)."""
    return topography.processing_request(
        topography.processing_folder(task_id), task_id=task_id
    )


def attempt_target(request, attempt):
    """`request` (a `ProcessingRequest` or its dict) for the attempt `attempt`
    of its run: the same, writing into the folder `attempt` within the run's.

    A retried attempt cannot then touch the files of one that was recorded."""
    from topobank_file_processing.schemas import ProcessingRequest

    if not isinstance(request, dict):
        request = request.model_dump()
    return ProcessingRequest.model_validate(
        {**request, "target": f"{request['target']}/{attempt}"}
    )


def _takes_request(function):
    """Whether `function` is a backend ``submit(request)``, rather than one of the
    first kind, ``backend(topography, task_id)``."""
    try:
        parameters = inspect.signature(function).parameters.values()
    except (TypeError, ValueError):
        return False
    positional = [
        p
        for p in parameters
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        and p.default is p.empty
    ]
    return len(positional) == 1


def configured_backend():
    """The callable ``backend(topography, task_id)`` that hands a claimed run to
    ``TOPOBANK_PROCESSING_BACKEND`` (see `TaskStateModel.task_backend`), or None
    for the Celery worker.

    A backend ``submit(request)`` is handed the request `build_request` builds,
    as a dict. A backend of the first kind, ``backend(topography, task_id)``,
    is still accepted, with a DeprecationWarning.
    """
    path = getattr(
        settings, "TOPOBANK_PROCESSING_BACKEND", defaults.TOPOBANK_PROCESSING_BACKEND
    )
    if path is None:
        return None
    function = import_string(path)
    if not _takes_request(function):
        warnings.warn(
            f"The processing backend {path} takes the measurement and the task "
            f"id; a backend now takes the request, submit(request: dict).",
            DeprecationWarning,
            stacklevel=2,
        )
        return function

    def backend(topography, task_id):
        function(build_request(topography, task_id).model_dump(mode="json"))

    backend.submit = function
    return backend


#
# Recording a report
#


def _queue_clean_up(work_left):
    from .models import _queue_clean_up_run

    _queue_clean_up_run(work_left)


def _clean_up_after_gone(topography_id, task_id, clean_up=None):
    """Delete what the run `task_id` of a measurement that is gone stored."""
    _log.info(
        "Processing: topography %s is gone; cleaning up after its run %s.",
        topography_id,
        task_id,
    )
    work_left = {
        "topography": topography_id,
        "task_id": task_id,
        "manifests": [],
        "folders": [],
    }
    # Once the caller's transaction commits: one rolled back may bring the
    # measurement back, and its files with it
    transaction.on_commit(lambda: (clean_up or _queue_clean_up)(work_left))


def record_report(report, clean_up=None):
    """Record the run `report` (a `RunReport`, or its dict) describes, on the
    measurement it names (`Topography.record_report`).

    Returns whether the end of the run was recorded here; False also for a
    measurement that is gone, after whose run `clean_up` cleans up (by default
    a Celery task). A report that names no run raises a ValueError.
    """
    from .models import Topography, _decode_report, _run_id

    # Only the run it names: a report that cannot be decoded fails that run
    # (`Topography.record_report`)
    named, _ = _decode_report(report)
    task_id = _run_id(named.task_id)
    if isinstance(named.measurement, bool) or not isinstance(named.measurement, int):
        raise ValueError(f"{named.measurement!r} is no measurement.")
    topography = Topography.all_objects.filter(pk=named.measurement).first()
    if topography is None:
        _clean_up_after_gone(named.measurement, task_id, clean_up)
        return False
    return topography.record_report(report, clean_up=clean_up)


def fail_run(topography, task_id, message, traceback="", clean_up=None):
    """Fail the run `task_id` of `topography`, which ended without a report
    (it timed out, ran out of memory, never started), with the error `message`
    and its `traceback`; what the run stored is cleaned up (`clean_up`).

    Nothing is recorded for a run that is no longer in progress. Returns
    whether the end of the run was recorded here.
    """
    from .models import _run_id

    task_id = _run_id(task_id)
    report = RunReport(
        target=topography.processing_folder(task_id),
        result=None,
        error={
            "exception_class_path": "",
            "message": _text(message) or "",
            "traceback": _text(traceback) or "",
        },
        task_id=task_id,
        measurement=topography.pk,
    )
    return topography._end_backend_run(task_id, report, clean_up)


#
# Reports in storage
#


def result_file_key(topography, task_id, attempt):
    """The storage name of the report of attempt `attempt` of the run
    `task_id` of `topography`."""
    return f"{topography.processing_folder(task_id)}/{attempt}/{RESULT_FILENAME}"


def _result_pattern():
    from .models import processing_storage_prefix

    prefix = re.escape(processing_storage_prefix())
    return re.compile(
        rf"(?:^|/)({prefix}/(\d+)/({_UUID})/[^/]+/{re.escape(RESULT_FILENAME)})$"
    )


def parse_result_key(key):
    """``(name, topography id, task id)`` of the report stored at `key`, or None
    if `key` is no report of a run.

    `key` may be an object key with the storage's location in front of the
    storage name; `name` is the storage name.
    """
    match = _result_pattern().search(key)
    if match is None:
        return None
    name, topography_id, task_id = match.groups()
    return name, int(topography_id), task_id


def _refuse_unstorable(value, *, finite=False):
    """Refuse what the database cannot store: a NUL character or a lone
    surrogate anywhere in `value`, and, where `finite` (in a JSON field), NaN
    and infinities."""
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("it holds a NUL character, which no field can store")
        # A lone surrogate, which has no UTF-8 encoding
        value.encode("utf-8")
    elif isinstance(value, float):
        if finite and not math.isfinite(value):
            raise ValueError(f"it holds {value} in a JSON field, which cannot store it")
    elif isinstance(value, dict):
        for item in value.items():
            _refuse_unstorable(item, finite=finite)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _refuse_unstorable(item, finite=finite)


def _text(value):
    """`value` as text the database can store (a NUL character and a lone
    surrogate escaped), or None."""
    if value is None:
        return None
    text = str(value).replace("\x00", "\\x00")
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _json_field(name):
    from django.core.exceptions import FieldDoesNotExist
    from django.db import models

    from .models import Topography

    try:
        return isinstance(Topography._meta.get_field(name), models.JSONField)
    except FieldDoesNotExist:  # refused when the result is recorded
        return False


def read_result_file(name, topography_id, task_id):
    """The report stored at storage name `name` for the run `task_id` of
    `topography_id`.

    A report that cannot be read, that answers another run than the one its
    name says, or that holds values the database would refuse raises a
    ValueError: recording it would fail the same way on every delivery.
    Messages are escaped for the database.
    """
    try:
        with default_storage.open(name, "rb") as fobj:
            data = json.load(fobj)
        if not isinstance(data, dict):
            raise ValueError("it is no JSON object")
        report = RunReport.model_validate(data)
        if (
            report.task_id != task_id
            or report.measurement != topography_id
            or report.target != posixpath.dirname(name)
        ):
            raise ValueError("it does not answer the run it was stored for")
        try:
            _refuse_unstorable(data.get("result"))
            for field, value in report.result.fields.items():
                _refuse_unstorable(value, finite=_json_field(field))
        except ValueError:
            if report.error is None:
                raise
            # A failed run's error is what matters, not what it found
            report.result.fields = {}
        if isinstance(report.error, dict):
            report.error = {
                **report.error,
                "message": _text(report.error.get("message")),
                "traceback": _text(report.error.get("traceback")),
            }
        return report
    except (ValueError, TypeError, AttributeError, KeyError) as exc:
        from .models import error_reason

        raise ValueError(error_reason(exc)) from exc


def record_result_file(name, topography_id=None, task_id=None, clean_up=None):
    """Record the report stored at storage name `name` (see `parse_result_key`).

    Called for every notification of a report; a repeated one finds the run
    ended and records nothing. A report that cannot be read fails its run (see
    `read_result_file`). Errors of storage or of the database are raised, for
    the notification to be delivered again. Returns whether the end of the run
    was recorded here.
    """
    from .models import Topography

    if topography_id is None or task_id is None:
        parsed = parse_result_key(name)
        if parsed is None:
            raise ValueError(f"'{name}' is not the report of a processing run.")
        name, topography_id, task_id = parsed
    topography = Topography.all_objects.filter(pk=topography_id).first()
    if topography is None:
        _clean_up_after_gone(topography_id, task_id, clean_up)
        return False
    if not default_storage.exists(name):
        # Cleaned up already, after an earlier notification of it
        _log.debug("Processing: report %s is gone; nothing to record.", name)
        return False
    try:
        report = read_result_file(name, topography_id, task_id)
    except ValueError as exc:
        # Fails the run: no use delivering it again
        return fail_run(
            topography,
            task_id,
            f"The result of the processing could not be read: {exc}",
            clean_up=clean_up,
        )
    # A report that is no valid one (a ValueError), or one the database
    # refuses, fails the run. Any other error (storage or the database failing,
    # the analyses not invalidated), or one that did not fail the run, is not
    # the run's: the transaction is rolled back, so the run stays started, and
    # the error is raised for the notification to be delivered again.
    with transaction.atomic():
        try:
            ended = topography.record_report(report, clean_up=clean_up)
        except (ValueError, DataError) as exc:
            if not type(topography).all_objects.filter(
                pk=topography.pk, task_id=task_id, task_state=topography.FAILURE
            ).exists():
                raise
            invalid = exc
        else:
            invalid = None
    if invalid is not None:
        _log.warning(
            "Processing: could not record run %s of topography %s: %s",
            task_id,
            topography_id,
            invalid,
        )
        # Ended here, as failed
        return True
    return ended


def reports_in_storage():
    """Whether runs are recorded from the reports they store
    (``TOPOBANK_PROCESSING_REPORTS_IN_STORAGE``)."""
    return getattr(
        settings,
        "TOPOBANK_PROCESSING_REPORTS_IN_STORAGE",
        defaults.TOPOBANK_PROCESSING_REPORTS_IN_STORAGE,
    )


def record_stored_report(topography, task_id, clean_up=None):
    """Record the report the run `task_id` of `topography` stored, if any.

    Returns None if there is none, else whether the end of the run was recorded
    here.
    """
    folder = topography.processing_folder(task_id)
    try:
        attempts, _ = default_storage.listdir(folder)
    except FileNotFoundError:  # a local folder that was never written to
        return None
    for attempt in sorted(attempts):
        name = f"{folder}/{attempt}/{RESULT_FILENAME}"
        if default_storage.exists(name):
            return record_result_file(
                name, topography.pk, str(task_id), clean_up=clean_up
            )
    return None


def sweep_unrecorded_results(grace=None, clean_up=None):
    """Record the reports whose storage notification never arrived.

    A notification may be given up after a few failed deliveries (the API
    unreachable for minutes, say). The report is still in storage, and without
    this the custodian would fail its run as lost and delete it. Looks at the
    runs started at least `grace` ago (``TOPOBANK_RESULT_SWEEP_GRACE``) that
    are still started; does nothing unless
    ``TOPOBANK_PROCESSING_REPORTS_IN_STORAGE`` is set. Returns a
    `SweepResult`: the number of runs ended here, and the ids of the runs
    whose report could not be looked for or recorded. Only a run whose report
    is known to be missing may be failed as lost, so the custodian spares
    those this pass.
    """
    from topobank.taskapp.models import SweepResult

    from .models import Topography

    if not reports_in_storage():
        return SweepResult()
    if grace is None:
        grace = getattr(settings, "TOPOBANK_RESULT_SWEEP_GRACE", None)
        grace = DEFAULT_RESULT_SWEEP_GRACE if grace is None else grace
    if not isinstance(grace, timedelta):
        grace = timedelta(seconds=grace)
    started = Topography.all_objects.filter(
        task_state=Topography.STARTED, task_id__isnull=False
    )
    old_enough = Q(task_start_time__lt=timezone.now() - grace)
    # The runs within their grace are not looked at: their reports may be
    # about to be notified. Nor are they to be failed as lost, whatever the
    # custodian's own threshold.
    unchecked = {
        str(task_id)
        for task_id in started.exclude(old_enough).values_list("task_id", flat=True)
    }
    ended = 0
    for topography in started.filter(old_enough).only("pk", "task_id").iterator():
        try:
            ended += bool(
                record_stored_report(topography, topography.task_id, clean_up)
            )
        except Exception:
            # One run's trouble must not keep the others from being recorded.
            # Its report may well be there, so it is not lost.
            unchecked.add(str(topography.task_id))
            _log.exception(
                "Processing: could not look for the report of run %s of "
                "topography %s.",
                topography.task_id,
                topography.pk,
            )
    return SweepResult(ended, frozenset(unchecked))
