"""Tests for the two halves of processing a measurement.

`inspect_datafile` reads a data file and writes the derived files
without touching the database; `Topography.apply_inspection` records its result.
The result is a contract between the two, which may run in different processes,
so it survives JSON and is checked before anything of it is written.
"""

import datetime
import json
import os
import subprocess
import sys
import threading
import uuid
from unittest import mock

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import DatabaseError, IntegrityError, connection, transaction
from topobank_file_processing.files import (
    DEEPZOOM_FILENAME,
    RUN_FILENAMES,
    SQUEEZED_FILENAME,
)
from topobank_file_processing.inspection import inspect_datafile
from topobank_file_processing.schemas import (
    INSPECTED_FIELDS,
    InspectionParameters,
    InspectionResult,
    RunReport,
)
from topobank_file_processing.steps import SqueezedStep
from topobank_file_processing.storage import FolderWriter

from topobank.files.models import Manifest
from topobank.manager.models import (
    Topography,
    _run_id,
    post_refresh_cache,
    processing_storage_prefix,
)
from topobank.manager.storage import DjangoStorage, delete_keys, list_keys
from topobank.taskapp import custodian, utils
from topobank.taskapp.custodian import find_lost
from topobank.taskapp.models import TaskRun, TaskStateModel
from topobank.taskapp.utils import claim_started, run_task, task_dispatch
from topobank.testing.data import FIXTURE_DATA_DIR
from topobank.testing.factories import Topography1DFactory, Topography2DFactory
from topobank.testing.utils import deepzoom_id, squeezed_id, thumbnail_id


class LocalWriter:
    """A writer that needs nothing but a directory."""

    def __init__(self, root):
        self.root = root
        self.keys = []

    def save(self, name, path):
        target = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(path, "rb") as src, open(target, "wb") as dst:
            dst.write(src.read())
        self.keys.append(name)
        return {"key": name, "size": os.path.getsize(target)}

    def delete(self, keys=None):
        for key in list(self.keys if keys is None else keys):
            os.remove(os.path.join(self.root, key))
            self.keys.remove(key)


def _parameters(**values):
    defaults = dict(
        name="measurement",
        filename="10x10.txt",
        data_source=None,
        size_x=1.0,
        size_y=1.0,
        unit="nm",
        height_scale=1.0,
        is_periodic=None,
        fill_undefined_data_mode="do-not-fill",
        detrend_mode="center",
        instrument_name="",
        instrument_parameters={},
    )
    defaults.update(values)
    return InspectionParameters(**defaults)


@pytest.fixture
def broker():
    messages = []
    lock = threading.Lock()

    def apply_async(args=None, kwargs=None, task_id=None, **options):
        with lock:
            messages.append((list(args), task_id))

    with mock.patch.object(task_dispatch, "apply_async", side_effect=apply_async):
        yield messages


def _inspect(topo, run=None):
    """Run the compute half on `topo`'s file, as another process would.

    The files go to the folder of `run`, as a backend writes them, or to a fresh
    one.
    """
    writer = FolderWriter(DjangoStorage(
        default_storage), topo.processing_folder(run or uuid.uuid4().hex)
    )
    with topo.datafile.open("rb") as source:
        result = inspect_datafile(
            source, topo.inspection_parameters(filename=topo.datafile.filename), writer
        )
    return result, writer


def _files(result, step):
    """The names of the files `step` wrote, as an inspection `result` holds them."""
    return [item["filename"] for item in result.derived[step]["files"]]


def _thumbnail(result):
    (item,) = result.derived["thumbnail"]["files"]
    return item


#
# The compute half: see `file_processing/tests`. What needs Django's storage
# is tested here.
#


def test_processing_imports_without_django():
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, topobank_file_processing.handler; "
            "print(sorted(m for m in ('celery', 'django') if m in sys.modules))",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert loaded.stdout.strip() == "[]"


def test_the_written_names_are_cleaned_like_uploads(tmp_path):
    writer = FolderWriter(DjangoStorage(
        default_storage), f"{processing_storage_prefix()}/{uuid.uuid4().hex}"
    )
    path = tmp_path / "squeezed.nc"
    path.write_bytes(b"netcdf")

    written = writer.save("squeezed/scan #3 (Ø)-squeezed.nc", str(path))

    assert written["key"].endswith("/squeezed/scan_3_Ø-squeezed.nc")
    writer.delete()


#
# The apply half
#


@pytest.mark.django_db(transaction=True)
def test_the_derived_files_are_referenced_where_they_were_written(broker, written):
    topo = Topography2DFactory(size_x=1, size_y=1)
    written.clear()

    topo.refresh_cache()

    stored = Topography.objects.get(pk=topo.pk)
    prefix = processing_storage_prefix()
    names = [m.file.name for m in stored.derived.files.all()]
    assert sorted(names) == sorted(written)
    # The deprecated fields point into the derived folder
    assert stored.thumbnail_file().folder == stored.derived
    assert stored.derived_file(SQUEEZED_FILENAME).folder == stored.derived
    assert stored.derived_file(DEEPZOOM_FILENAME) is not None
    assert stored.thumbnail_file().filename == "thumbnail.jpeg"
    assert stored.derived_file(SQUEEZED_FILENAME).filename == "squeezed.nc"
    assert stored.kind == "topography-map"
    assert sorted(stored.processing_steps.values_list("name", "version")) == [
        ("deepzoom", "2"),
        ("pyramid", "1"),
        ("squeezed", SqueezedStep.version),
        ("thumbnail", "1"),
    ]
    assert all(name.startswith(f"{prefix}/") for name in names)
    assert stored.derived_file(SQUEEZED_FILENAME).size_bytes == stored.derived_file(SQUEEZED_FILENAME).file.size
    assert stored.thumbnail_file().confirmed_at is not None


@pytest.fixture
def written():
    keys = []
    real_save = FolderWriter.save

    def save(self, name, path):
        info = real_save(self, name, path)
        keys.append(info["key"])
        return info

    with mock.patch.object(FolderWriter, "save", save):
        yield keys


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda r: setattr(r, "version", 1), id="version"),
        pytest.param(lambda r: r.fields.update(task_state="su"), id="task field"),
        pytest.param(lambda r: r.fields.update(name="renamed"), id="user field"),
        pytest.param(
            lambda r: r.derived.update(attachments=None), id="unknown derived file"
        ),
        pytest.param(
            lambda r: _thumbnail(r).update(key="uploads/1/raw.txt"),
            id="key outside the prefix",
        ),
        pytest.param(
            lambda r: _thumbnail(r).update(
                key=_thumbnail(r)["key"].rsplit("/", 1)[0] + "/../../uploads/1/raw.txt"
            ),
            id="key escaping the prefix",
        ),
        pytest.param(
            lambda r: _thumbnail(r).update(
                key=_thumbnail(r)["key"].rsplit("/", 1)[0]
                + "/..\\..\\..\\uploads/1/raw.txt"
            ),
            id="key escaping the prefix with backslashes",
        ),
        pytest.param(
            lambda r: _thumbnail(r).update(
                key=_thumbnail(r)["key"].replace("/thumbnail.", "//thumbnail.")
            ),
            id="key that storage would normalize",
        ),
        pytest.param(
            lambda r: r.derived["squeezed"]["files"][0].update(
                key=_thumbnail(r)["key"]
            ),
            id="one key for two files",
        ),
        pytest.param(
            lambda r: r.derived.update(
                thumbnail={"version": "1", "files": [{"filename": "thumbnail.jpeg"}]}
            ),
            id="file without a key",
        ),
        pytest.param(
            lambda r: _thumbnail(r).update(filename="t" * 256),
            id="file name too long",
        ),
        pytest.param(lambda r: _thumbnail(r).update(size=-1), id="negative size"),
        pytest.param(
            lambda r: _thumbnail(r).update(filename="squeezed.nc"),
            id="one name for two files",
        ),
        pytest.param(
            lambda r: _thumbnail(r).update(filename="/thumbnail.jpeg"),
            id="absolute file name",
        ),
        pytest.param(
            lambda r: _thumbnail(r).update(filename="./thumbnail.jpeg"),
            id="file name with a . segment",
        ),
        pytest.param(
            lambda r: _thumbnail(r).update(filename="."),
            id="file name .",
        ),
        pytest.param(
            lambda r: _thumbnail(r).update(filename="dzi_files\\0\\0_0.jpg"),
            id="file name with backslashes",
        ),
        pytest.param(
            lambda r: _thumbnail(r).update(filename="dzi_files//0_0.jpg"),
            id="file name with an empty segment",
        ),
        pytest.param(
            lambda r: r.derived["thumbnail"].update(error="both"),
            id="files and an error",
        ),
        pytest.param(
            lambda r: r.derived.update({"Not A Step": r.derived.pop("thumbnail")}),
            id="malformed step name",
        ),

    ],
)
def test_a_result_is_checked_before_anything_is_written(broker, tamper):
    topo = Topography1DFactory()
    before = Topography.objects.filter(pk=topo.pk).values().get()
    result, writer = _inspect(Topography.objects.get(pk=topo.pk))
    tamper(result)

    with pytest.raises(ValueError):
        Topography.objects.get(pk=topo.pk).apply_inspection(
            result, prefix=writer.prefix
        )

    assert Topography.objects.filter(pk=topo.pk).values().get() == before
    writer.delete()


#
# Runs on a processing backend
#


backend_calls = []


def recording_backend(request):
    topography = Topography.objects.get(pk=request["measurement"])
    backend_calls.append(
        (
            topography.pk,
            request["task_id"],
            topography.task_state,
            connection.in_atomic_block,
        )
    )


def refusing_backend(request):
    raise OSError("function not found")


def _record(topo, task_id, result=None, error=None, traceback=None, clean_up=None):
    """End the run `task_id` of `topo` with the `result` the backend found, or
    the `error` (and `traceback`) that failed it, as `Topography.record_report`
    does, but from no report of a run: the result is checked as it is recorded,
    and the report is built unchecked, so that what is refused is the result."""
    task_id = _run_id(task_id)
    report = RunReport.model_construct(
        target=topo.processing_folder(task_id),
        result=result,
        error=None
        if error is None
        else {
            "exception_class_path": "",
            "message": str(error),
            "traceback": traceback or "",
        },
        task_id=task_id,
        measurement=topo.pk,
    )
    return topo._end_backend_run(task_id, report, clean_up)


@pytest.fixture
def backend(settings):
    settings.TOPOBANK_PROCESSING_BACKEND = (
        "tests.manager.test_processing.recording_backend"
    )
    # Past the hard time limit at once: the custodian then judges a run without
    # an answer from the workers (there is no time limit in the test settings)
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 0
    backend_calls.clear()
    yield backend_calls


def _start(topo, **kwargs):
    """Dispatch the processing of `topo` to the backend; returns the run's id."""
    assert run_task(Topography.objects.get(pk=topo.pk), **kwargs)
    return backend_calls[-1][1]


@pytest.mark.django_db(transaction=True)
def test_a_backend_gets_the_started_run(broker, backend):
    topo = Topography1DFactory()
    broker.clear()

    task_id = _start(topo)

    stored = Topography.objects.get(pk=topo.pk)
    assert backend == [(topo.pk, str(stored.task_id), TaskStateModel.STARTED, False)]
    assert task_id == str(stored.task_id)
    assert stored.task_state == TaskStateModel.STARTED
    assert stored.task_start_time is not None
    # ...and the Celery task was not sent
    assert broker == []


@pytest.mark.django_db(transaction=True)
def test_a_result_that_went_through_json_applies_like_one_that_did_not(
    broker, backend
):
    """A first inspection, which takes the date and instrument from the file."""
    inline = Topography2DFactory(filename="example3.di")
    remote = Topography2DFactory(filename="example3.di")
    Topography.objects.filter(pk__in=[inline.pk, remote.pk]).update(
        data_source=None, resolution_x=None, bandwidth_lower=None,
        measurement_date=None, instrument_name="",
    )
    inline.refresh_from_db()
    inline.refresh_cache()
    task_id = _start(remote)
    result, _ = _inspect(Topography.objects.get(pk=remote.pk), run=task_id)
    restored = InspectionResult.model_validate(
        json.loads(json.dumps(result.model_dump(mode="json")))
    )

    assert _record(Topography.objects.get(pk=remote.pk), task_id, restored)

    a = Topography.objects.get(pk=inline.pk)
    b = Topography.objects.get(pk=remote.pk)
    assert a.measurement_date == datetime.date(2014, 12, 15)
    assert a.instrument_name == "Dimension Icon"
    for name in INSPECTED_FIELDS:
        assert getattr(a, name) == getattr(b, name), name
    # The same files, but for the index and the report of the run, which an
    # inspection outside of `run` does not write

    def names(topo):
        return set(
            topo.derived.files.exclude(
                filename__in=RUN_FILENAMES
            ).values_list("filename", flat=True)
        )

    assert names(b) == names(a) != set()
    assert b.thumbnail_file().file.read() == a.thumbnail_file().file.read()


@pytest.mark.django_db(transaction=True)
def test_a_backend_result_ends_the_run(broker, backend):
    topo = Topography1DFactory()
    # A first inspection, which sets significant fields (`data_source`); a
    # measurement that was never inspected is one whose data is yet to be
    # announced
    Topography.objects.filter(pk=topo.pk).update(
        data_source=None, resolution_x=None, data_changed=True
    )
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    refreshed = []

    def receiver(sender, instance, **kwargs):
        refreshed.append(instance.pk)

    post_refresh_cache.connect(receiver, sender=Topography)
    try:
        assert _record(Topography.objects.get(pk=topo.pk), task_id, result)
    finally:
        post_refresh_cache.disconnect(receiver, sender=Topography)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.resolution_x is not None
    assert stored.data_source == 0
    assert stored.task_state == TaskStateModel.SUCCESS
    assert str(stored.task_id) == task_id
    assert stored.task_end_time > stored.task_start_time
    assert stored.task_error == ""
    assert refreshed == [topo.pk]
    # Recording what the run found is not an edit that dispatches it again
    assert len(backend) == 1
    assert broker == []


@pytest.mark.django_db(transaction=True)
def test_a_backend_result_for_unchanged_data_announces_no_change(broker, backend):
    """Processed again, e.g. for the files of a new step: the analyses stay."""
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    refreshed = []

    def receiver(sender, instance, **kwargs):
        refreshed.append(instance.pk)

    post_refresh_cache.connect(receiver, sender=Topography)
    try:
        assert _record(Topography.objects.get(pk=topo.pk), task_id, result)
    finally:
        post_refresh_cache.disconnect(receiver, sender=Topography)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.SUCCESS
    assert stored.thumbnail_file().file.name in result.written_keys()
    assert refreshed == []


@pytest.mark.django_db(transaction=True)
def test_what_a_failed_run_found_is_announced_by_the_next_that_succeeds(
    broker, backend
):
    topo = Topography1DFactory()
    # The file is read differently than when it was inspected before
    Topography.objects.filter(pk=topo.pk).update(resolution_x=topo.resolution_x + 1)
    refreshed = []

    def receiver(sender, instance, **kwargs):
        refreshed.append(instance.pk)

    post_refresh_cache.connect(receiver, sender=Topography)
    try:
        task_id = _start(topo)
        result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
        assert _record(
            Topography.objects.get(pk=topo.pk), task_id, result, error="out of memory"
        )
        stored = Topography.objects.get(pk=topo.pk)
        assert stored.resolution_x == topo.resolution_x
        assert refreshed == []
        assert stored.data_changed

        # The next run finds what the row holds by now
        task_id = _start(topo)
        result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
        assert _record(Topography.objects.get(pk=topo.pk), task_id, result)
    finally:
        post_refresh_cache.disconnect(receiver, sender=Topography)

    assert refreshed == [topo.pk]
    assert not Topography.objects.get(pk=topo.pk).data_changed


def _edited(topo):
    """As after a user changed what the data of `topo` is computed from: the
    next recorded inspection announces the change (`post_refresh_cache`)."""
    Topography.objects.filter(pk=topo.pk).update(data_changed=True)


def _refuse_in_the_database(sender, instance, **kwargs):
    """A `post_refresh_cache` receiver whose statement the database refuses."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1/0")


@pytest.mark.django_db(transaction=True)
def test_a_run_whose_analyses_cannot_be_invalidated_is_not_recorded(broker, backend):
    topo = Topography1DFactory()
    _edited(topo)
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    cleaned_up = []

    post_refresh_cache.connect(_refuse_in_the_database, sender=Topography)
    try:
        # Recorded in a transaction of the caller's, as from a request, which
        # the failure rolls back for the result to be recorded again
        with pytest.raises(DatabaseError), transaction.atomic():
            _record(
                Topography.objects.get(pk=topo.pk), task_id, result, clean_up=cleaned_up.append
            )
    finally:
        post_refresh_cache.disconnect(_refuse_in_the_database, sender=Topography)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.STARTED
    assert (thumbnail_id(stored), squeezed_id(stored)) == (
        thumbnail_id(topo),
        squeezed_id(topo),
    )
    assert cleaned_up == []

    # Once the analyses can be invalidated
    assert _record(Topography.objects.get(pk=topo.pk), task_id, result)
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.SUCCESS


@pytest.mark.django_db(transaction=True)
def test_a_run_recorded_outside_a_transaction_is_not_recorded_either_if_the_receivers_fail(
    broker, backend
):
    """The end of the run and the signal are one transaction, also for a caller
    in autocommit mode: a receiver that fails leaves the run in progress, so
    that the result can be delivered again, rather than recorded without its
    analyses ever being invalidated."""
    topo = Topography1DFactory()
    _edited(topo)
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    cleaned_up = []

    post_refresh_cache.connect(_refuse_in_the_database, sender=Topography)
    try:
        with pytest.raises(DatabaseError):
            _record(
                Topography.objects.get(pk=topo.pk), task_id, result, clean_up=cleaned_up.append
            )
    finally:
        post_refresh_cache.disconnect(_refuse_in_the_database, sender=Topography)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.STARTED
    assert thumbnail_id(stored) == thumbnail_id(topo)
    assert cleaned_up == []
    assert all(default_storage.exists(key) for key in result.written_keys())

    # Delivered again once the analyses can be invalidated
    assert _record(
        Topography.objects.get(pk=topo.pk), task_id, result, clean_up=cleaned_up.append
    )
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.SUCCESS
    (work_left,) = cleaned_up
    assert topo.derived_id in work_left["folders"]


@pytest.mark.django_db(transaction=True)
def test_a_statement_the_database_refuses_while_recording_fails_the_run(
    broker, backend
):
    """Recorded in autocommit mode: the refused statement must not break the
    transaction that records the failure."""
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)

    with mock.patch.object(
        Manifest.objects, "bulk_create", side_effect=IntegrityError("duplicate key")
    ):
        with pytest.raises(IntegrityError, match="duplicate key"):
            _record(Topography.objects.get(pk=topo.pk), task_id, result)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert "duplicate key" in stored.task_error
    assert thumbnail_id(stored) == thumbnail_id(topo)


@pytest.mark.django_db(transaction=True)
def test_a_failed_backend_run_ends_as_a_failure(broker, backend):
    topo = Topography1DFactory()
    old_ids = (thumbnail_id(topo), squeezed_id(topo))
    Topography.objects.filter(pk=topo.pk).update(resolution_x=None)
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)

    assert _record(
        Topography.objects.get(pk=topo.pk), task_id, result, error="out of memory", traceback="Traceback (remote)"
    )

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.task_error == "out of memory"
    assert stored.task_traceback == "Traceback (remote)"
    # What it found is recorded; its files are not
    assert stored.resolution_x is not None
    assert (thumbnail_id(stored), squeezed_id(stored)) == old_ids
    assert not any(default_storage.exists(key) for key in result.written_keys())
    assert len(backend) == 1


@pytest.mark.django_db(transaction=True)
def test_a_backend_run_can_fail_without_a_result(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)

    assert _record(
        Topography.objects.get(pk=topo.pk), task_id, error="the function timed out"
    )

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.task_error == "the function timed out"


@pytest.mark.django_db(transaction=True)
def test_a_backend_result_must_lie_in_the_folder_of_its_run(broker, backend):
    """Files of another run (another measurement's, say) cannot be claimed."""
    topo = Topography1DFactory()
    old_ids = (thumbnail_id(topo), squeezed_id(topo))
    task_id = _start(topo)
    result, writer = _inspect(Topography.objects.get(pk=topo.pk), run="another-run")

    with pytest.raises(ValueError):
        _record(Topography.objects.get(pk=topo.pk), task_id, result)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert (thumbnail_id(stored), squeezed_id(stored)) == old_ids
    # ...and the other run's files are left alone
    assert all(default_storage.exists(key) for key in result.written_keys())
    writer.delete()


@pytest.mark.django_db(transaction=True)
def test_an_edit_during_a_backend_run_supersedes_it(broker, backend):
    topo = Topography1DFactory(detrend_mode="center")
    old_ids = (thumbnail_id(topo), squeezed_id(topo))
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)

    edited = Topography.objects.get(pk=topo.pk)
    edited.detrend_mode = "height"
    edited.save()

    # The edit dispatched the processing again, with the new setting
    assert len(backend) == 2
    rerun = backend[-1][1]
    assert rerun != task_id
    # ...and the result of the stale run is not recorded
    assert not _record(Topography.objects.get(pk=topo.pk), task_id, result)
    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.STARTED
    assert str(stored.task_id) == rerun
    assert stored.detrend_mode == "height"
    assert (thumbnail_id(stored), squeezed_id(stored)) == old_ids
    assert not any(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_a_late_result_of_a_replaced_run_is_discarded(broker, backend):
    topo = Topography1DFactory()
    old_ids = (thumbnail_id(topo), squeezed_id(topo))
    replaced = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=replaced)
    # A forced recompute claims the measurement before the result comes back
    _start(topo, force=True)

    assert not _record(
        Topography.objects.get(pk=topo.pk), replaced, result
    )

    stored = Topography.objects.get(pk=topo.pk)
    assert (thumbnail_id(stored), squeezed_id(stored)) == old_ids
    assert not any(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_a_result_delivered_twice_is_recorded_once(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    assert _record(Topography.objects.get(pk=topo.pk), task_id, result)
    applied = Topography.objects.get(pk=topo.pk)

    # The same run, which has ended, and the same files
    assert not _record(
        Topography.objects.get(pk=topo.pk), task_id, result
    )

    again = Topography.objects.get(pk=topo.pk)
    assert thumbnail_id(again) == thumbnail_id(applied)
    assert squeezed_id(again) == squeezed_id(applied)
    assert again.task_end_time == applied.task_end_time
    assert all(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_a_result_repeating_part_of_the_applied_one_is_refused(broker):
    """Recorded as new, it would adopt a file the current folder holds, which
    retiring that folder would delete."""
    topo = Topography1DFactory()
    result, writer = _inspect(Topography.objects.get(pk=topo.pk))
    assert Topography.objects.get(pk=topo.pk).apply_inspection(
        result, prefix=writer.prefix
    )
    applied = Topography.objects.get(pk=topo.pk)

    # The thumbnail written again under another key, the rest as applied
    key = default_storage.save(
        f"{writer.prefix}/retried/thumbnail.jpeg", ContentFile(b"retried")
    )
    _thumbnail(result)["key"] = key
    with pytest.raises(ValueError, match="repeats only some"):
        Topography.objects.get(pk=topo.pk).apply_inspection(
            result, prefix=writer.prefix
        )

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.derived_id == applied.derived_id
    assert thumbnail_id(stored) == thumbnail_id(applied)
    assert all(
        default_storage.exists(m.file.name) for m in stored.derived.files.all()
    )


@pytest.mark.django_db(transaction=True)
def test_a_late_redelivery_of_an_applied_result_keeps_its_files(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    assert _record(Topography.objects.get(pk=topo.pk), task_id, result)
    # A forced recompute claims the measurement, and the applied result is then
    # delivered once more
    _start(topo, force=True)

    assert not _record(
        Topography.objects.get(pk=topo.pk), task_id, result
    )

    # The files are still the measurement's until the new run replaces them
    stored = Topography.objects.get(pk=topo.pk)
    assert stored.thumbnail_file().file.name in result.written_keys()
    assert all(default_storage.exists(key) for key in result.written_keys())


def _start_on_celery(topo):
    """Dispatch the processing of `topo` to Celery and start it as a worker
    would; returns the run's id and start time."""
    assert run_task(Topography.objects.get(pk=topo.pk), force=True)
    task_id = str(Topography.objects.get(pk=topo.pk).task_id)
    started_at = claim_started(Topography, topo.pk, task_id)
    assert started_at is not None
    return task_id, started_at


def _lost(live):
    return [obj.pk for obj in find_lost(live, min_age=datetime.timedelta(0))
            if isinstance(obj, Topography)]


@pytest.mark.django_db(transaction=True)
def test_without_a_backend_the_workers_decide(broker, settings):
    """A run no worker holds is lost after `min_age`, whatever the hard time
    limit, and nothing is judged while no worker answers."""
    settings.TOPOBANK_PROCESSING_BACKEND = None
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 3600
    topo = Topography1DFactory()
    task_id, _ = _start_on_celery(topo)

    assert topo.pk not in _lost(live={task_id})
    assert topo.pk not in _lost(live=None)
    assert topo.pk in _lost(live=set())


@pytest.mark.django_db(transaction=True)
def test_with_a_backend_a_run_is_given_up_only_past_the_hard_time_limit(
    broker, settings
):
    """Nothing on the row says whether a worker or the backend has the run, so
    neither is judged before a worker would have been killed; past that, both
    are, with or without an answer from the workers."""
    settings.TOPOBANK_PROCESSING_BACKEND = None
    topo = Topography1DFactory()
    task_id, _ = _start_on_celery(topo)  # under way when the backend came on
    settings.TOPOBANK_PROCESSING_BACKEND = (
        "tests.manager.test_processing.recording_backend"
    )

    settings.TOPOBANK_TASK_RECLAIM_AFTER = 3600
    assert topo.pk not in _lost(live=set())
    assert topo.pk not in _lost(live=None)

    settings.TOPOBANK_TASK_RECLAIM_AFTER = 0
    assert topo.pk not in _lost(live={task_id})
    assert topo.pk in _lost(live=set())
    assert topo.pk in _lost(live=None)


@pytest.mark.django_db(transaction=True)
def test_without_a_hard_time_limit_only_the_workers_can_tell(broker, backend, settings):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = None
    assert custodian.lost_after() is None
    topo = Topography1DFactory()
    task_id = _start(topo)

    assert topo.pk not in _lost(live=None)
    assert topo.pk not in _lost(live={task_id})
    assert topo.pk in _lost(live=set())


@pytest.mark.django_db(transaction=True)
def test_a_backend_run_is_given_up_past_the_hard_time_limit_whatever_the_workers_say(
    broker, backend, settings
):
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 3600
    topo = Topography1DFactory()
    _start(topo)

    with mock.patch.object(custodian, "live_task_ids", return_value=set()):
        custodian.reap_lost_tasks(min_age_minutes=0, require_confirmation=False)
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.STARTED

    settings.TOPOBANK_TASK_RECLAIM_AFTER = 0
    with mock.patch.object(custodian, "live_task_ids", return_value=None):
        custodian.reap_lost_tasks(min_age_minutes=0, require_confirmation=False)
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.FAILURE


@pytest.mark.django_db(transaction=True)
def test_a_run_superseded_after_it_started_is_not_handed_to_the_backend(
    broker, backend
):
    """A forced dispatch can claim the row for a newer run between
    `claim_started` and loading the instance: the older run's id must not go to
    the backend with the newer run's instance."""
    topo = Topography1DFactory()
    real_claim = utils.claim_started
    superseded = []

    def claim_then_superseded(model, obj_id, task_id, reclaim_after=None):
        started_at = real_claim(model, obj_id, task_id, reclaim_after)
        if not superseded:
            superseded.append(task_id)
            # A forced dispatch of a newer run, handed over in its own turn
            with mock.patch.object(utils, "claim_started", real_claim):
                assert run_task(Topography.objects.get(pk=obj_id), force=True)
        return started_at

    with mock.patch.object(utils, "claim_started", claim_then_superseded):
        assert run_task(Topography.objects.get(pk=topo.pk))

    stored = Topography.objects.get(pk=topo.pk)
    assert [call[1] for call in backend] == [str(stored.task_id)]
    assert superseded[0] != str(stored.task_id)


@pytest.mark.django_db(transaction=True)
def test_a_message_carries_no_expiry(settings):
    """A crashed run's message is redelivered after the run's hard time limit;
    an expiry at the same distance from its dispatch would revoke it before
    `task_dispatch` could take the run over. A message that waited too long in
    the queue is refused by the worker instead (see `claim_started`)."""
    settings.TOPOBANK_PROCESSING_BACKEND = None
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 600
    topo = Topography1DFactory()
    with mock.patch.object(task_dispatch, "apply_async") as apply_async:
        assert run_task(Topography.objects.get(pk=topo.pk), force=True)
    assert "expires" not in apply_async.call_args.kwargs


@pytest.mark.django_db(transaction=True)
def test_a_backend_that_fails_to_start_fails_the_measurement(broker, settings):
    settings.TOPOBANK_PROCESSING_BACKEND = (
        "tests.manager.test_processing.refusing_backend"
    )
    topo = Topography1DFactory()

    # The request that dispatched the run carries on
    assert run_task(topo)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert "function not found" in stored.task_error
    assert "OSError" in stored.task_traceback


@pytest.mark.django_db(transaction=True)
def test_a_backend_that_cannot_be_loaded_fails_the_measurement(broker, settings):
    settings.TOPOBANK_PROCESSING_BACKEND = "tests.manager.test_processing.no_such_backend"
    topo = Topography1DFactory()

    assert run_task(topo)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert "no_such_backend" in stored.task_error


@pytest.mark.django_db(transaction=True)
def test_a_backend_refuses_task_arguments(broker, backend):
    topo = Topography1DFactory()

    assert run_task(topo, None, "an argument")

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert backend == []


@pytest.mark.django_db(transaction=True)
def test_without_a_backend_the_celery_task_is_sent(broker, settings):
    settings.TOPOBANK_PROCESSING_BACKEND = None
    topo = Topography1DFactory()
    broker.clear()

    assert run_task(topo)

    assert len(broker) == 1


@pytest.mark.django_db(transaction=True)
def test_a_backend_result_that_cannot_be_recorded_leaves_no_files(broker, backend):
    topo = Topography1DFactory()
    old_ids = (thumbnail_id(topo), squeezed_id(topo))
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)

    with mock.patch.object(
        Topography, "_save_inspection", side_effect=RuntimeError("deadlock detected")
    ):
        with pytest.raises(RuntimeError):
            _record(Topography.objects.get(pk=topo.pk), task_id, result)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert (thumbnail_id(stored), squeezed_id(stored)) == old_ids
    assert not any(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_a_result_of_another_version_fails_the_run_and_leaves_no_files(
    broker, backend
):
    """As a backend running other code during a rolling deploy hands back."""
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    result.version += 1

    with pytest.raises(ValueError):
        _record(Topography.objects.get(pk=topo.pk), task_id, result)

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.FAILURE
    assert not any(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_a_late_result_of_another_version_leaves_no_files(broker, backend):
    topo = Topography1DFactory()
    replaced = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=replaced)
    result.version += 1
    _start(topo, force=True)

    assert not _record(
        Topography.objects.get(pk=topo.pk), replaced, result
    )

    assert not any(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_a_failed_run_keeps_its_own_error_over_its_partial_result(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    result.fields["name"] = "not something an inspection sets"

    assert _record(
        Topography.objects.get(pk=topo.pk), task_id, result, error="out of memory"
    )

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.task_error == "out of memory"
    assert stored.name == topo.name
    assert not any(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_a_backend_run_reports_no_memory_or_timing_of_an_earlier_run(
    broker, backend
):
    topo = Topography1DFactory()
    Topography.objects.filter(pk=topo.pk).update(
        task_memory=123456, task_timer={"refresh_cache": 1.0}
    )
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)

    assert _record(Topography.objects.get(pk=topo.pk), task_id, result)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_memory is None
    assert stored.task_timer is None


@pytest.mark.django_db(transaction=True)
def test_backend_runs_are_reaped_while_no_worker_answers(broker, backend):
    topo = Topography1DFactory()
    _start(topo)

    with mock.patch.object(custodian, "live_task_ids", return_value=None):
        outcome = custodian.reap_lost_tasks(
            min_age_minutes=0, require_confirmation=False
        )

    assert outcome["failed"] >= 1
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.FAILURE


@pytest.mark.django_db(transaction=True)
def test_celery_runs_are_not_reaped_while_no_worker_answers(broker, settings):
    settings.TOPOBANK_PROCESSING_BACKEND = None
    topo = Topography1DFactory()
    assert run_task(Topography.objects.get(pk=topo.pk))
    (_, task_id), = broker[-1:]
    assert claim_started(Topography, topo.pk, task_id)

    with mock.patch.object(custodian, "live_task_ids", return_value=None):
        custodian.reap_lost_tasks(min_age_minutes=0, require_confirmation=False)

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.STARTED


@pytest.mark.django_db(transaction=True)
def test_a_broker_error_after_a_worker_started_the_run_leaves_it_running(settings):
    """`apply_async` can fail after the message went out (a confirm timeout)."""
    settings.TOPOBANK_PROCESSING_BACKEND = None
    topo = Topography1DFactory()

    def deliver_then_fail(args=None, kwargs=None, task_id=None, **options):
        claim_started(Topography, topo.pk, task_id)
        raise TimeoutError("no confirm from the broker")

    with mock.patch.object(task_dispatch, "apply_async", side_effect=deliver_then_fail):
        assert run_task(Topography.objects.get(pk=topo.pk))

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.STARTED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("folder", ["root", "other measurement", "backslash"])
def test_a_result_is_refused_with_a_folder_that_is_not_the_measurements(
    broker, folder
):
    topo = Topography1DFactory()
    other = Topography1DFactory()
    before = Topography.objects.filter(pk=topo.pk).values().get()
    result, writer = _inspect(Topography.objects.get(pk=topo.pk))
    prefix = {
        "root": processing_storage_prefix(),
        "other measurement": other.processing_folder(writer.prefix.rsplit("/", 1)[1]),
        "backslash": writer.prefix.replace("/", "\\", 1),
    }[folder]
    for item in result.written_files():
        item["key"] = item["key"].replace(writer.prefix, prefix, 1)

    for record in (
        Topography.objects.get(pk=topo.pk).apply_inspection,
        Topography.objects.get(pk=topo.pk).record_failed_inspection,
    ):
        with pytest.raises(ValueError, match="not a processing folder"):
            record(result, prefix=prefix)

    assert Topography.objects.filter(pk=topo.pk).values().get() == before
    assert all(default_storage.exists(key) for key in writer.keys)
    writer.delete()


def test_the_storage_prefix_setting_is_checked(settings):
    for bad in ("", "/", "data-lake/../processing", "data\\lake"):
        settings.TOPOBANK_PROCESSING_STORAGE_PREFIX = bad
        with pytest.raises(ImproperlyConfigured):
            processing_storage_prefix()
    settings.TOPOBANK_PROCESSING_STORAGE_PREFIX = "/data-lake/processing/"
    assert processing_storage_prefix() == "data-lake/processing"


@pytest.mark.django_db(transaction=True)
def test_an_unsaved_measurement_that_fails_to_save_keeps_no_manifests(broker):
    topo = Topography1DFactory()
    unsaved = Topography(
        surface=topo.surface,
        permissions=topo.permissions,
        created_by=topo.created_by,
        datafile=topo.datafile,
        name="unsaved",
        instrument_parameters={},
    )
    result, writer = _inspect(unsaved)

    with mock.patch.object(
        Topography, "_save_inspection", side_effect=RuntimeError("constraint")
    ):
        with pytest.raises(RuntimeError):
            unsaved.apply_inspection(result, prefix=writer.prefix)

    assert not Manifest.objects.filter(file__in=result.written_keys()).exists()
    writer.delete()


def _run_folder(topo, task_id):
    return list_keys(default_storage, topo.processing_folder(task_id))


@pytest.mark.django_db(transaction=True)
def test_a_lost_backend_run_leaves_no_files(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)
    _inspect(Topography.objects.get(pk=topo.pk), run=task_id)  # and never reports
    assert _run_folder(topo, task_id)

    with mock.patch.object(custodian, "live_task_ids", return_value=None):
        custodian.reap_lost_tasks(min_age_minutes=0, require_confirmation=False)

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.FAILURE
    assert _run_folder(topo, task_id) == []


def _killed_celery_run(topo):
    """A Celery run of `topo` that wrote its files and was then killed;
    returns its task id."""
    task_id, started_at = _start_on_celery(topo)
    worker = Topography.objects.get(pk=topo.pk)
    worker._task_run = TaskRun(task_id, started_at)
    with mock.patch.object(Topography, "apply_inspection", side_effect=SystemExit()):
        with pytest.raises(SystemExit):
            worker.refresh_cache()
    assert _run_folder(topo, task_id)
    return task_id


@pytest.mark.django_db(transaction=True)
def test_a_lost_celery_run_keeps_its_files_until_past_the_hard_time_limit(
    broker, settings
):
    """A Celery run given up before its hard time limit may still record its
    result (the workers can be wrong), so its files stay until a pass after the
    limit; a later pass then cleans up once."""
    settings.TOPOBANK_PROCESSING_BACKEND = None
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 3600
    topo = Topography1DFactory()
    task_id = _killed_celery_run(topo)

    with mock.patch.object(custodian, "live_task_ids", return_value=set()):
        custodian.reap_lost_tasks(min_age_minutes=0, require_confirmation=False)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert _run_folder(topo, task_id)  # kept: the run may still record

    # Within the limit, a pass leaves them
    assert custodian.clean_up_lost_runs() == 0
    assert _run_folder(topo, task_id)

    # Past it, a pass cleans up
    later = stored.task_start_time + datetime.timedelta(seconds=3601)
    assert custodian.clean_up_lost_runs(now=later) == 1
    assert _run_folder(topo, task_id) == []


@pytest.mark.django_db(transaction=True)
def test_a_recompute_does_not_orphan_the_files_of_a_lost_celery_run(
    broker, settings
):
    """The user recomputes before the deferred cleanup: the row gets a new task
    id, but the lost run's files are still cleaned up once it is past the
    limit."""
    settings.TOPOBANK_PROCESSING_BACKEND = None
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 3600
    topo = Topography1DFactory()
    task_id = _killed_celery_run(topo)
    with mock.patch.object(custodian, "live_task_ids", return_value=set()):
        custodian.reap_lost_tasks(min_age_minutes=0, require_confirmation=False)
    started_at = Topography.objects.get(pk=topo.pk).task_start_time

    assert run_task(Topography.objects.get(pk=topo.pk))
    assert str(Topography.objects.get(pk=topo.pk).task_id) != str(task_id)
    assert _run_folder(topo, task_id)

    later = started_at + datetime.timedelta(seconds=3601)
    assert custodian.clean_up_lost_runs(now=later) == 1
    assert _run_folder(topo, task_id) == []
    # Done once
    assert custodian.clean_up_lost_runs(now=later) == 0


@pytest.mark.django_db(transaction=True)
def test_a_lost_celery_run_past_the_hard_time_limit_leaves_no_files(
    broker, settings
):
    """Past the limit no worker runs it any more: its files go at once."""
    settings.TOPOBANK_PROCESSING_BACKEND = None
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 0
    topo = Topography1DFactory()
    task_id = _killed_celery_run(topo)

    with mock.patch.object(custodian, "live_task_ids", return_value=set()):
        custodian.reap_lost_tasks(min_age_minutes=0, require_confirmation=False)

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.FAILURE
    assert _run_folder(topo, task_id) == []


@pytest.mark.django_db(transaction=True)
def test_without_a_hard_time_limit_a_lost_celery_run_keeps_its_files(
    broker, settings
):
    """Nothing bounds the run, so nothing tells when it can no longer record."""
    settings.TOPOBANK_PROCESSING_BACKEND = None
    settings.TOPOBANK_TASK_RECLAIM_AFTER = None
    topo = Topography1DFactory()
    task_id = _killed_celery_run(topo)

    with mock.patch.object(custodian, "live_task_ids", return_value=set()):
        custodian.reap_lost_tasks(min_age_minutes=0, require_confirmation=False)

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.FAILURE
    assert custodian.clean_up_lost_runs() == 0
    assert _run_folder(topo, task_id)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("successor", ["forced dispatch", "redelivery"])
def test_a_run_replaced_after_it_was_judged_lost_is_not_failed(
    broker, settings, successor
):
    """Between `find_lost` and `mark_lost` a forced dispatch can start a new run
    of the row, or a redelivery can take the run over with a new start time;
    neither is the run that was judged lost."""
    settings.TOPOBANK_PROCESSING_BACKEND = None
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 0
    topo = Topography1DFactory()
    task_id, _ = _start_on_celery(topo)
    (judged,) = [
        obj for obj in find_lost(set(), min_age=datetime.timedelta(0))
        if isinstance(obj, Topography) and obj.pk == topo.pk
    ]

    if successor == "forced dispatch":
        new_task_id, _ = _start_on_celery(topo)
        assert new_task_id != task_id
    else:
        # Reclaimed by a redelivery of the same message, past the limit
        assert claim_started(Topography, topo.pk, task_id, reclaim_after=0)

    assert not custodian.mark_lost(judged)
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.STARTED


@pytest.mark.django_db(transaction=True)
def test_a_run_whose_end_cannot_be_recorded_announces_no_change(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    refreshed = []

    def receiver(sender, instance, **kwargs):
        refreshed.append(instance.pk)

    post_refresh_cache.connect(receiver, sender=Topography)
    try:
        with mock.patch.object(
            Topography, "_save_task_result", side_effect=DatabaseError("gone away")
        ):
            with pytest.raises(DatabaseError, match="gone away"):
                _record(Topography.objects.get(pk=topo.pk), task_id, result)
    finally:
        post_refresh_cache.disconnect(receiver, sender=Topography)

    assert refreshed == []


def test_a_bucket_that_is_not_an_s3_bucket_takes_the_generic_path(tmp_path):
    class GcsLikeStorage:
        bucket = object()  # no `objects`, no `delete_objects`
        deleted = []

        def listdir(self, prefix):
            return [], ["a.txt"]

        def delete(self, key):
            self.deleted.append(key)

    storage = GcsLikeStorage()
    assert list_keys(storage, "folder") == ["folder/a.txt"]
    assert delete_keys(storage, ["folder/a.txt"]) == []
    assert storage.deleted == ["folder/a.txt"]


def test_deleting_keys_returns_those_the_storage_could_not_delete(caplog):
    class Storage:
        deleted = []

        def delete(self, key):
            if key.startswith("down/"):
                raise OSError("storage is not available")
            self.deleted.append(key)

    storage = Storage()
    keys = ["down/a.txt", "up/b.txt", "down/c.txt"]

    assert delete_keys(storage, keys) == ["down/a.txt", "down/c.txt"]
    assert storage.deleted == ["up/b.txt"]
    assert "down/a.txt: storage is not available" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_a_failure_without_a_result_leaves_no_files(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)
    _inspect(Topography.objects.get(pk=topo.pk), run=task_id)

    assert _record(
        Topography.objects.get(pk=topo.pk), task_id, error="out of memory"
    )

    assert _run_folder(topo, task_id) == []


@pytest.mark.django_db(transaction=True)
def test_recording_a_result_does_not_touch_storage(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    left = []

    with mock.patch(
        "topobank.manager.storage.list_keys", side_effect=AssertionError("listed")
    ), mock.patch(
        "topobank.manager.models.list_keys", side_effect=AssertionError("listed")
    ), mock.patch.object(
        default_storage, "exists", side_effect=AssertionError("checked")
    ):
        assert _record(
            Topography.objects.get(pk=topo.pk), task_id, result, clean_up=left.append
        )

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.SUCCESS
    assert len(left) == 1


@pytest.mark.django_db(transaction=True)
def test_the_clean_up_is_queued_by_default(broker, backend):
    from topobank.manager.tasks import clean_up_processing_run

    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)

    with mock.patch.object(clean_up_processing_run, "delay") as delay, mock.patch.object(
        Topography, "clean_up_run"
    ) as clean_up_run:
        assert _record(Topography.objects.get(pk=topo.pk), task_id, result)

    ((work_left,), _), = delay.call_args_list
    assert work_left["task_id"] == task_id
    clean_up_run.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_the_clean_up_runs_here_if_it_cannot_be_queued(broker, backend):
    from topobank.manager.tasks import clean_up_processing_run

    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)

    with mock.patch.object(
        clean_up_processing_run, "delay", side_effect=OSError("broker")
    ), mock.patch.object(Topography, "clean_up_run") as clean_up_run:
        assert _record(Topography.objects.get(pk=topo.pk), task_id, result)

    ((work_left,), _), = clean_up_run.call_args_list
    assert work_left["task_id"] == task_id


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "values",
    [
        pytest.param({"unit": "parsec"}, id="unit"),
        pytest.param({"size_x": -1.0}, id="negative size"),
        pytest.param({"instrument_type": "telescope"}, id="instrument type"),
        pytest.param({"height_scale": None}, id="null"),
        pytest.param({"data_source": 3, "channel_names": [["h", "m"]]}, id="channel"),
        pytest.param({"size_x": "wide"}, id="not a number"),
        pytest.param({"unit": ""}, id="blank unit"),
        pytest.param({"instrument_type": ""}, id="blank instrument type"),
        pytest.param({"measurement_date": 123}, id="date of another type"),
    ],
)
def test_a_backend_result_with_impossible_values_is_refused(broker, backend, values):
    topo = Topography1DFactory()
    names = ("unit", "size_x", "instrument_type", "height_scale", "data_source")
    before = Topography.objects.filter(pk=topo.pk).values(*names).get()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    result.fields.update(values)

    with pytest.raises(ValueError):
        _record(Topography.objects.get(pk=topo.pk), task_id, result)

    stored = Topography.objects.filter(pk=topo.pk)
    assert stored.values(*names).get() == before
    assert stored.get().task_state == TaskStateModel.FAILURE
    assert _run_folder(topo, task_id) == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("unit", ["fm", "Gm"])
def test_a_backend_result_in_a_unit_offered_for_no_entry_is_recorded(
    broker, backend, unit
):
    """A reader may report any length unit, and a Celery run stores it."""
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    result.fields["unit"] = unit

    assert _record(Topography.objects.get(pk=topo.pk), task_id, result)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.SUCCESS
    assert stored.unit == unit


@pytest.mark.django_db(transaction=True)
def test_a_failed_run_keeps_its_error_over_an_impossible_partial_value(
    broker, backend
):
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    result.fields["size_x"] = "wide"

    assert _record(
        Topography.objects.get(pk=topo.pk), task_id, result, error="out of memory"
    )

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_error == "out of memory"
    assert stored.size_x == topo.size_x


@pytest.mark.django_db(transaction=True)
def test_a_malformed_tile_fails_the_run_and_leaves_no_files(broker, backend):
    topo = Topography2DFactory(size_x=1, size_y=1)
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    result.derived["deepzoom"]["files"].append({"filename": "dzi_files/0/9_9.jpg"})

    with pytest.raises(ValueError):
        _record(Topography.objects.get(pk=topo.pk), task_id, result)

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.FAILURE
    assert _run_folder(topo, task_id) == []


@pytest.mark.django_db(transaction=True)
def test_a_pass_without_workers_keeps_the_suspects_of_the_last_one(broker, backend):
    """It judges backend runs only; the Celery runs it suspected stay suspects."""
    topo = Topography1DFactory()
    task_id = _start(topo)
    custodian.cache.set(custodian.SUSPECT_CACHE_KEY, {"celery-run"}, 60)

    with mock.patch.object(custodian, "live_task_ids", return_value=None):
        custodian.reap_lost_tasks(min_age_minutes=0)

    assert custodian.cache.get(custodian.SUSPECT_CACHE_KEY) == {"celery-run", task_id}


@pytest.mark.django_db(transaction=True)
def test_a_backend_that_cannot_be_loaded_does_not_stop_the_sweep(broker, settings):
    settings.TOPOBANK_PROCESSING_BACKEND = None
    topo = Topography1DFactory()
    assert run_task(Topography.objects.get(pk=topo.pk))
    (_, task_id), = broker[-1:]
    assert claim_started(Topography, topo.pk, task_id)
    settings.TOPOBANK_PROCESSING_BACKEND = "tests.manager.test_processing.no_such"

    lost = find_lost(live=set(), min_age=datetime.timedelta(0))

    assert topo.pk in [obj.pk for obj in lost if isinstance(obj, Topography)]


def test_the_thumbnail_format_has_a_default(settings):
    del settings.TOPOBANK_THUMBNAIL_FORMAT
    topo = Topography(name="measurement", instrument_parameters={})

    assert topo.inspection_parameters().thumbnail_format == "jpeg"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("task_id", [None, "", "not-a-run"])
def test_a_result_without_a_run_id_is_refused_and_deletes_nothing(
    broker, backend, task_id
):
    other = Topography1DFactory()
    files = [other.thumbnail_file().file.name, other.derived_file(SQUEEZED_FILENAME).file.name]
    topo = Topography1DFactory()
    _start(topo)

    with pytest.raises(ValueError):
        _record(
            Topography.objects.get(pk=topo.pk), task_id, error="lost the id"
        )

    assert all(default_storage.exists(name) for name in files)


@pytest.mark.django_db(transaction=True)
def test_a_result_for_another_measurement_leaves_that_measurement_alone(
    broker, backend
):
    a = Topography1DFactory()
    task_id = _start(a)
    result, _ = _inspect(Topography.objects.get(pk=a.pk), run=task_id)
    assert _record(Topography.objects.get(pk=a.pk), task_id, result)
    b = Topography1DFactory()

    assert not _record(Topography.objects.get(pk=b.pk), task_id, result)

    stored = Topography.objects.get(pk=a.pk)
    assert stored.thumbnail_file().file.name in result.written_keys()
    assert all(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_a_result_after_the_run_was_failed_as_lost_is_not_recorded(broker, backend):
    """The custodian fails the run once its result has been checked."""
    topo = Topography1DFactory()
    old_ids = (thumbnail_id(topo), squeezed_id(topo))
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    real_apply = Topography.apply_inspection

    def lost_meanwhile(self, result, **kwargs):
        assert custodian.mark_lost(Topography.objects.get(pk=topo.pk))
        return real_apply(self, result, **kwargs)

    with mock.patch.object(Topography, "apply_inspection", lost_meanwhile):
        assert not _record(
            Topography.objects.get(pk=topo.pk), task_id, result
        )

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert (thumbnail_id(stored), squeezed_id(stored)) == old_ids
    assert not Manifest.objects.filter(file__in=result.written_keys()).exists()
    assert _run_folder(topo, task_id) == []


@pytest.mark.django_db(transaction=True)
def test_cleaning_up_a_run_waits_for_its_result_being_recorded(broker, backend):
    """The custodian, or a second delivery, cleans up while the first records."""
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    attached = threading.Event()
    proceed = threading.Event()
    real_attach = Topography._attach_derived
    errors = []

    def attach_then_wait(self, result, row):
        retired = real_attach(self, result, row)
        attached.set()
        proceed.wait(10)
        return retired

    def record():
        try:
            with mock.patch.object(Topography, "_attach_derived", attach_then_wait):
                _record(
                    Topography.objects.get(pk=topo.pk), task_id, result
                )
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)
        finally:
            connection.close()

    def clean_up():
        try:
            Topography.objects.get(pk=topo.pk).discard_run(task_id)
        finally:
            connection.close()

    recording = threading.Thread(target=record)
    recording.start()
    assert attached.wait(10)
    cleaning = threading.Thread(target=clean_up)
    cleaning.start()
    # The cleanup waits for the row lock the recording holds
    cleaning.join(1)
    assert cleaning.is_alive()
    proceed.set()
    recording.join(10)
    cleaning.join(10)

    assert errors == []
    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.SUCCESS
    assert stored.thumbnail_file().file.name in result.written_keys()
    assert all(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_files_of_the_run_its_result_does_not_name_are_deleted(broker, backend):
    """A retried attempt's leftovers, say."""
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    leftover = default_storage.save(
        topo.processing_folder(task_id) + "/thumbnail/first-attempt.jpeg",
        ContentFile(b"jpeg"),
    )

    assert _record(Topography.objects.get(pk=topo.pk), task_id, result)

    assert not default_storage.exists(leftover)
    assert sorted(_run_folder(topo, task_id)) == sorted(result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_a_failed_run_keeps_its_error_over_a_failure_to_record_its_partial_result(
    broker, backend
):
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)

    with mock.patch.object(
        Topography, "_save_inspection", side_effect=RuntimeError("deadlock detected")
    ):
        assert _record(
            Topography.objects.get(pk=topo.pk), task_id, result, error="out of memory"
        )

    assert Topography.objects.get(pk=topo.pk).task_error == "out of memory"


@pytest.mark.django_db(transaction=True)
def test_a_result_recorded_twice_in_one_run_keeps_its_files(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    prefix = topo.processing_folder(task_id)
    instance = Topography.objects.get(pk=topo.pk)
    ids = []

    def record_twice():
        for _ in range(2):
            assert instance.apply_inspection(result, prefix=prefix)
            ids.append(thumbnail_id(Topography.objects.get(pk=topo.pk)))

    assert instance.complete_task(task_id, record_twice)

    assert ids[0] == ids[1]
    assert all(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_a_recorded_result_invalidates_analyses_however_the_run_ends(broker, backend):
    """The custodian fails the run between recording its result and its end."""
    topo = Topography1DFactory()
    _edited(topo)
    old_thumbnail = thumbnail_id(topo)
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    real_apply = Topography.apply_inspection
    refreshed = []

    def then_lost(self, result, **kwargs):
        recorded = real_apply(self, result, **kwargs)
        assert custodian.mark_lost(Topography.objects.get(pk=topo.pk))
        return recorded

    def receiver(sender, instance, **kwargs):
        refreshed.append(instance.pk)

    post_refresh_cache.connect(receiver, sender=Topography)
    try:
        with mock.patch.object(Topography, "apply_inspection", then_lost):
            assert not _record(
                Topography.objects.get(pk=topo.pk), task_id, result
            )
    finally:
        post_refresh_cache.disconnect(receiver, sender=Topography)

    stored = Topography.objects.get(pk=topo.pk)
    assert refreshed == [topo.pk]
    assert stored.thumbnail_file().file.name in result.written_keys()
    assert all(default_storage.exists(key) for key in result.written_keys())
    assert not Manifest.objects.filter(pk=old_thumbnail).exists()


@pytest.mark.django_db(transaction=True)
def test_the_replaced_files_are_deleted_after_the_end_of_the_run_is_recorded(
    broker, backend
):
    topo = Topography1DFactory()
    old_thumbnail = thumbnail_id(topo)
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    real_save = TaskStateModel._save_task_result
    seen = []

    def save_task_result(self):
        seen.append(Manifest.objects.filter(pk=old_thumbnail).exists())
        return real_save(self)

    with mock.patch.object(TaskStateModel, "_save_task_result", save_task_result):
        assert _record(Topography.objects.get(pk=topo.pk), task_id, result)

    assert seen == [True]
    assert not Manifest.objects.filter(pk=old_thumbnail).exists()


@pytest.mark.django_db(transaction=True)
def test_a_lost_run_of_a_deleted_measurement_is_reaped(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)
    _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    Topography.objects.get(pk=topo.pk).lazy_delete()

    with mock.patch.object(custodian, "live_task_ids", return_value=None):
        custodian.reap_lost_tasks(min_age_minutes=0, require_confirmation=False)

    stored = Topography.all_objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert _run_folder(topo, task_id) == []


@pytest.mark.django_db(transaction=True)
def test_a_run_in_progress_is_not_cleaned_up(broker, backend):
    """A delivery that failed before it ended the run, say."""
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)

    Topography.objects.get(pk=topo.pk).discard_run(task_id)

    assert all(default_storage.exists(key) for key in result.written_keys())
    assert _record(Topography.objects.get(pk=topo.pk), task_id, result)


@pytest.mark.django_db(transaction=True)
def test_a_result_reading_a_channel_without_naming_them_is_refused(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    del result.fields["channel_names"]
    result.fields["data_source"] = 99

    with pytest.raises(ValueError):
        _record(Topography.objects.get(pk=topo.pk), task_id, result)

    assert Topography.objects.get(pk=topo.pk).data_source == topo.data_source


@pytest.mark.django_db(transaction=True)
def test_a_traceback_that_is_no_text_is_recorded_as_text(broker, backend):
    topo = Topography1DFactory()
    task_id = _start(topo)

    assert _record(
        Topography.objects.get(pk=topo.pk), task_id, error="out of memory", traceback=["frame 1", "frame 2"]
    )

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_error == "out of memory"
    assert "frame 1" in stored.task_traceback


class _Bucket:
    """The part of a boto3 bucket that `list_keys` and `delete_keys` use."""

    def __init__(self, keys, errors=()):
        self.stored = set(keys)
        self.errors = set(errors)
        self.listings = []
        self.deletions = []
        self.objects = self

    def filter(self, Prefix):
        self.listings.append(Prefix)
        return [
            mock.Mock(key=key) for key in sorted(self.stored) if key.startswith(Prefix)
        ]

    def delete_objects(self, Delete):
        keys = [obj["Key"] for obj in Delete["Objects"]]
        self.deletions.append(keys)
        self.stored -= set(keys) - self.errors
        return {
            "Errors": [
                {"Key": key, "Message": "Access Denied"}
                for key in keys
                if key in self.errors
            ]
        }


class _S3Storage:
    """A storage with a bucket under a location, as `S3Storage` has."""

    location = "media"

    def __init__(self, bucket):
        self.bucket = bucket

    def _normalize_name(self, name):
        return f"{self.location}/{name}"

    def listdir(self, path):  # pragma: no cover - the fast path must not walk
        raise AssertionError("walked the folders")

    def delete(self, name):  # pragma: no cover - the fast path deletes in batches
        raise AssertionError("deleted one key")


def test_listing_a_folder_on_s3_takes_one_listing():
    bucket = _Bucket(
        ["media/run/a.jpg", "media/run/tiles/0/b.jpg", "media/runner/c.jpg"]
    )

    keys = list_keys(_S3Storage(bucket), "run")

    assert keys == ["run/a.jpg", "run/tiles/0/b.jpg"]
    assert bucket.listings == ["media/run/"]


def test_deleting_keys_on_s3_takes_a_request_per_thousand(caplog):
    keys = [f"run/tiles/{i}.jpg" for i in range(2500)]
    bucket = _Bucket([f"media/{key}" for key in keys], errors=["media/run/tiles/7.jpg"])

    failed = delete_keys(_S3Storage(bucket), keys)

    assert [len(batch) for batch in bucket.deletions] == [1000, 1000, 500]
    assert bucket.stored == {"media/run/tiles/7.jpg"}
    assert "run/tiles/7.jpg: Access Denied" in caplog.text
    # Returned as the storage key the caller passed, not as the object key
    assert failed == ["run/tiles/7.jpg"]


def test_deleting_keys_on_s3_returns_a_key_the_storage_does_not_accept(caplog):
    # A key outside the storage's location is refused when it is turned into
    # an object key (`S3Storage._normalize_name` raises SuspiciousOperation):
    # that key failed, and the others, in this request and later ones, are
    # deleted
    class Storage(_S3Storage):
        def _normalize_name(self, name):
            if name.startswith(".."):
                raise ValueError(f"Attempted access to '{name}' denied.")
            return super()._normalize_name(name)

    keys = [f"run/tiles/{i}.jpg" for i in range(1500)]
    bucket = _Bucket([f"media/{key}" for key in keys])
    asked = keys[:5] + ["../outside.txt"] + keys[5:]

    failed = delete_keys(Storage(bucket), asked)

    assert failed == ["../outside.txt"]
    assert bucket.stored == set()
    assert [len(batch) for batch in bucket.deletions] == [999, 501]
    assert "../outside.txt: Attempted access" in caplog.text


def _refuses_keys_outside():
    class Storage(_S3Storage):
        def _normalize_name(self, name):
            if name.startswith(".."):
                raise ValueError(f"Attempted access to '{name}' denied.")
            return super()._normalize_name(name)

    return Storage


def test_deleting_keys_on_s3_returns_mixed_failures_in_the_order_given():
    # One key the object store refuses to delete, then one the storage does
    # not accept, which fails before the request is sent; and so again, with
    # the keys the other way round
    keys = ["blocked.txt", "../outside.txt", "a.txt", "../other.txt", "denied.txt"]
    bucket = _Bucket(
        ["media/blocked.txt", "media/a.txt", "media/denied.txt"],
        errors=["media/blocked.txt", "media/denied.txt"],
    )

    failed = delete_keys(_refuses_keys_outside()(bucket), keys)

    assert failed == ["blocked.txt", "../outside.txt", "../other.txt", "denied.txt"]
    assert bucket.stored == {"media/blocked.txt", "media/denied.txt"}


def test_deleting_keys_on_s3_returns_a_failed_request_in_the_order_given():
    # The request fails as a whole, after a key of its batch failed on its
    # own, and before one of the next batch does
    keys = ["a.txt", "../outside.txt", "b.txt"] + [f"{i}.txt" for i in range(997)]
    keys += ["../other.txt", "c.txt"]
    bucket = _Bucket([f"media/{key}" for key in keys if not key.startswith("..")])
    delete_objects = bucket.delete_objects

    def fail_the_first_request(Delete):
        if not bucket.deletions:
            bucket.deletions.append([])
            raise OSError("connection reset")
        return delete_objects(Delete)

    bucket.delete_objects = fail_the_first_request

    failed = delete_keys(_refuses_keys_outside()(bucket), keys)

    assert failed == keys[:1001]
    assert bucket.stored == {
        f"media/{key}" for key in keys[:1000] if not key.startswith("..")
    }


def test_deleting_keys_on_s3_sends_no_request_without_a_key_to_delete():
    class Storage(_S3Storage):
        def _normalize_name(self, name):
            raise ValueError("denied")

    bucket = _Bucket(["media/a.txt"])

    assert delete_keys(Storage(bucket), ["../a.txt"]) == ["../a.txt"]
    assert bucket.deletions == []


def test_deleting_keys_on_s3_returns_the_keys_of_a_request_that_failed(caplog):
    # The second of three requests does not reach the object store: its keys
    # are not deleted, those of the other two are
    keys = [f"run/tiles/{i}.jpg" for i in range(2500)]
    bucket = _Bucket([f"media/{key}" for key in keys])
    delete_objects = bucket.delete_objects

    def fail_the_second_request(Delete):
        if len(bucket.deletions) == 1:
            bucket.deletions.append([])
            raise OSError("connection reset")
        return delete_objects(Delete)

    bucket.delete_objects = fail_the_second_request

    failed = delete_keys(_S3Storage(bucket), keys)

    assert failed == keys[1000:2000]
    assert bucket.stored == {f"media/{key}" for key in failed}
    assert "Could not delete 1000 derived file(s)" in caplog.text


def test_listing_a_folder_skips_the_names_a_storage_lists_for_empty_segments():
    class Storage:
        def listdir(self, path):
            return ([".", "", "tiles"], ["a.jpg"]) if path == "run" else ([], ["b.jpg"])

    assert list_keys(Storage(), "run") == ["run/a.jpg", "run/tiles/b.jpg"]


@pytest.mark.django_db(transaction=True)
def test_a_retried_attempt_cannot_touch_the_files_of_the_one_recorded(
    broker, backend
):
    topo = Topography1DFactory()
    task_id = _start(topo)
    folder = topo.processing_folder(task_id)
    params = Topography.objects.get(pk=topo.pk).inspection_parameters(
        filename=topo.datafile.filename
    )

    def attempt():
        writer = FolderWriter(DjangoStorage(default_storage), f"{folder}/{uuid.uuid4().hex}")
        with topo.datafile.open("rb") as source:
            return inspect_datafile(source, params, writer), writer

    first, _ = attempt()
    assert _record(Topography.objects.get(pk=topo.pk), task_id, first)
    # A retry of the same run writes everything once more, then fails and
    # cleans up after itself, and reports late
    second, writer = attempt()
    writer.delete()
    assert not _record(
        Topography.objects.get(pk=topo.pk), task_id, error="out of memory"
    )

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.SUCCESS
    assert stored.thumbnail_file().file.name in first.written_keys()
    assert all(default_storage.exists(key) for key in first.written_keys())
    assert sorted(_run_folder(topo, task_id)) == sorted(first.written_keys())


def test_the_squeezed_file_has_a_fixed_name_whatever_the_data_file(tmp_path):
    writer = LocalWriter(str(tmp_path))
    with open(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "rb") as source:
        result = inspect_datafile(
            source, _parameters(filename="m" * 250 + ".txt"), writer
        )

    assert _files(result, "squeezed") == ["squeezed.nc"]


@pytest.mark.django_db(transaction=True)
def test_the_clean_up_can_be_left_to_a_worker(broker, backend):
    topo = Topography1DFactory()
    old_thumbnail = thumbnail_id(topo)
    task_id = _start(topo)
    result, _ = _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    leftover = default_storage.save(
        topo.processing_folder(task_id) + "/thumbnail/first-attempt.jpeg",
        ContentFile(b"jpeg"),
    )
    handed = []

    assert _record(
        Topography.objects.get(pk=topo.pk), task_id, result, clean_up=handed.append
    )

    # Recorded, with nothing deleted yet
    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.SUCCESS
    assert stored.thumbnail_file().file.name in result.written_keys()
    assert Manifest.objects.filter(pk=old_thumbnail).exists()
    assert default_storage.exists(leftover)
    (work_left,) = handed
    assert json.loads(json.dumps(work_left)) == work_left

    Topography.clean_up_run(work_left)
    Topography.clean_up_run(work_left)  # once more, as a redelivered task would

    assert not Manifest.objects.filter(pk=old_thumbnail).exists()
    assert not default_storage.exists(leftover)
    assert all(default_storage.exists(key) for key in result.written_keys())


@pytest.mark.django_db(transaction=True)
def test_the_clean_up_deletes_nothing_in_use_or_uploaded(broker):
    topo = Topography2DFactory(size_x=1, size_y=1)
    files = [
        topo.datafile.file.name,
        topo.thumbnail_file().file.name,
        *(m.file.name for m in topo.derived.files.all()),
    ]

    Topography.clean_up_run(
        {
            "topography": topo.pk,
            "task_id": str(uuid.uuid4()),
            "manifests": [topo.datafile_id, thumbnail_id(topo)],
            "folders": [deepzoom_id(topo), topo.attachments_id],
        }
    )

    stored = Topography.objects.get(pk=topo.pk)
    assert (stored.datafile_id, thumbnail_id(stored)) == (
        topo.datafile_id,
        thumbnail_id(topo),
    )
    assert (deepzoom_id(stored), stored.attachments_id) == (
        deepzoom_id(topo),
        topo.attachments_id,
    )
    assert all(default_storage.exists(name) for name in files)


@pytest.mark.django_db(transaction=True)
def test_the_clean_up_after_a_deleted_measurement_empties_its_run_folder(
    broker, backend
):
    topo = Topography1DFactory()
    task_id = _start(topo)
    _inspect(Topography.objects.get(pk=topo.pk), run=task_id)
    folder = topo.processing_folder(task_id)
    Topography.objects.filter(pk=topo.pk).delete()

    Topography.clean_up_run(
        {"topography": topo.pk, "task_id": task_id, "manifests": [], "folders": []}
    )

    assert list_keys(default_storage, folder) == []


@pytest.mark.django_db
def test_a_run_whose_report_cannot_be_stored_fails_and_leaves_nothing():
    """`run` hands every error of the run back in its report, except one: a
    report it cannot store, which it raises after deleting its files. So the
    call is outside the cleanup in `refresh_cache`: there is nothing to clean
    up or record, and the error fails the task."""
    from topobank.manager.storage import DjangoStorage

    topo = Topography.objects.get(pk=Topography1DFactory().pk)
    derived = topo.derived_id
    measurement_folder = topo.processing_folder("").rstrip("/")
    before = list_keys(default_storage, measurement_folder)
    real_upload = DjangoStorage.upload

    def upload(self, path, key):
        if key.endswith("/result.json"):
            raise OSError("storage is full")
        return real_upload(self, path, key)

    with mock.patch.object(DjangoStorage, "upload", upload):
        with pytest.raises(OSError, match="storage is full"):
            topo.refresh_cache()

    assert list_keys(default_storage, measurement_folder) == before
    assert Topography.objects.get(pk=topo.pk).derived_id == derived
