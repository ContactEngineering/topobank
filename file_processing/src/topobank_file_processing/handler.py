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
    the same; the files the run wrote up to then are deleted.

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
        request = ProcessingRequest.from_dict(request)
    writer = FolderWriter(storage, request.target)
    report = RunReport(
        target=request.target, task_id=request.task_id, measurement=request.measurement
    )
    result = report.result
    with tempfile.TemporaryDirectory() as tmpdir:
        try:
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
            if result.derived:
                index = DerivedIndex.of(result)
                result.run_files.append(
                    _save_json(writer, INDEX_FILENAME, index.to_dict(), tmpdir)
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
            _save_json(writer, RESULT_FILENAME, report.to_dict(), tmpdir)
        except Exception as exc:
            if report.error is None:
                _fail(report, writer, exc)
            else:
                # The error that failed the run is the one to report
                _log.exception("Could not store the report of the failed run")
                try:
                    writer.delete()
                except Exception:
                    pass
                result.run_files = []
    return report
