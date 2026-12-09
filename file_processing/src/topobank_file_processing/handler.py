"""Processing a measurement: `run`, the one entry point of every runtime.

A Celery worker, a Lambda function or a script calls `run(request, storage)`
with the request topobank built and the storage of its environment, and gets
back the report topobank records. Nothing else of a run touches the storage.
"""

import json
import logging
import os
import posixpath
import tempfile
import traceback

from .files import INDEX_FILENAME, RESULT_FILENAME
from .inspection import inspect_datafile
from .schemas import DerivedIndex, ProcessingRequest, RunReport
from .steps import resolve_steps
from .storage import FolderWriter, clean_filename

_log = logging.getLogger(__name__)


def _class_path(exc):
    cls = type(exc)
    return f"{cls.__module__}.{cls.__qualname__}"


def _save_json(writer, name, data, directory):
    path = os.path.join(directory, name)
    with open(path, "w") as fobj:
        json.dump(data, fobj)
    return {"filename": name, **writer.save(name, path)}


def _fail(report, writer, exc):
    """Turn `report` into that of a run `exc` failed: without its files, which
    are deleted, keeping the fields found."""
    try:
        writer.delete()
    except Exception:
        _log.exception("Could not delete the files of the failed run %s", writer.folder)
    report.result.derived = {}
    report.result.complete = False
    report.result.run_files = []
    report.error = {
        "exception_class_path": _class_path(exc),
        "message": str(exc) or type(exc).__name__,
        "traceback": "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__)
        ),
    }
    report.exception = exc


def run(request, storage, timer=None, reraise=()):
    """
    Process the measurement `request` describes, reading and writing through
    `storage`.

    Downloads the data file to a temporary directory (the readers need a local
    file they can seek in), inspects it (`inspection.inspect_datafile`), which
    runs the processing steps, and uploads into the request's folder each
    derived file, then the folder's index (`INDEX_FILENAME`, if a step ran),
    and last the report (`RESULT_FILENAME`). A folder that holds a report is
    complete.

    An error is not raised but handed back in the report, which is stored all
    the same; the files the run wrote up to then are deleted. Only a report
    that cannot be stored is raised (after deleting the run's files): a runtime
    that records runs by their stored reports must see the run fail.

    Parameters
    ----------
    request : ProcessingRequest or dict
        The run to carry out.
    storage : Storage
        Where the data file is and the derived files go.
    timer : callable, optional
        Context manager factory timing the named parts.
    reraise : tuple of exception classes, optional
        Errors of a processing step that fail the run rather than the step
        (see `inspect_datafile`).

    Returns
    -------
    report : RunReport
        What was found and written. A caller in the same process finds the
        error that failed the run in its `exception`.
    """
    if isinstance(request, dict):
        request = ProcessingRequest.model_validate(request)
    writer = FolderWriter(storage, request.target)
    report = RunReport(
        target=request.target, task_id=request.task_id, measurement=request.measurement
    )
    result = report.result
    # Handed back with the files, which are of this version of the data
    result.data_version = request.data_version
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
            # A step that cannot be loaded, or lacks what it needs, fails the
            # run before any of its work is done
            resolve_steps(request.parameters.steps)
            # Under its own name, by which a reader may tell the format
            path = os.path.join(
                tmpdir, "source", clean_filename(posixpath.basename(request.source))
            )
            os.makedirs(os.path.dirname(path))
            storage.download(request.source, path)
            with open(path, "rb") as source:
                inspect_datafile(
                    source,
                    request.parameters,
                    writer,
                    timer=timer,
                    label=request.measurement,
                    result=result,
                    reraise=reraise,
                )
            # What a failed step could not delete of its own (part of a file
            # whose upload failed, say) is no file of the run
            written = set(result.written_keys())
            leftover = [key for key in writer.keys if key not in written]
            if leftover:
                try:
                    writer.delete(leftover)
                except Exception:
                    # Not worth failing the run for
                    _log.exception("Could not delete %s", ", ".join(leftover))
            if result.derived:
                index = DerivedIndex.of(result)
                result.run_files.append(
                    _save_json(writer, INDEX_FILENAME, index.model_dump(mode="json"), tmpdir)
                )
        except Exception as exc:
            _fail(report, writer, exc)
        except BaseException:
            writer.delete()
            raise

        # The report last, naming itself (without its size)
        entry = {"filename": RESULT_FILENAME, "key": writer.key(RESULT_FILENAME)}
        result.run_files.append(entry)
        try:
            _save_json(writer, RESULT_FILENAME, report.model_dump(mode="json"), tmpdir)
        except BaseException as exc:
            # No report, no run: whoever waits for the report would find a
            # folder that looks like a run still under way
            try:
                writer.delete()
            except Exception:
                _log.exception(
                    "Could not delete the files of the run %s, whose report "
                    "could not be stored",
                    writer.folder,
                )
            if report.exception is not None and isinstance(exc, Exception):
                # The error that failed the run is what led here
                raise exc from report.exception
            raise
    return report
