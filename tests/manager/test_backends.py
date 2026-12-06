"""Processing elsewhere: `topobank.manager.backends`.

The runtime is played by `topobank_file_processing.handler.run`, on Django's
storage, as a serverless function would run it on the bucket.
"""

import json
import threading
import warnings
from datetime import timedelta
from unittest import mock

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from topobank_file_processing.handler import run
from topobank_file_processing.schemas import RunReport

from topobank.manager import backends
from topobank.manager.models import Topography
from topobank.manager.storage import DjangoStorage
from topobank.taskapp import custodian
from topobank.taskapp.models import TaskStateModel
from topobank.taskapp.utils import run_task, task_dispatch
from topobank.testing.factories import Topography1DFactory

requests = []


def submit(request):
    """A backend as a deployment provides one: it is handed the request."""
    requests.append(request)


def legacy_backend(topography, task_id):
    requests.append((topography.pk, task_id))


@pytest.fixture
def broker():
    messages = []
    lock = threading.Lock()

    def apply_async(args=None, kwargs=None, task_id=None, **options):
        with lock:
            messages.append((list(args), task_id))

    with mock.patch.object(task_dispatch, "apply_async", side_effect=apply_async):
        yield messages


@pytest.fixture
def backend(settings):
    settings.TOPOBANK_PROCESSING_BACKEND = "tests.manager.test_backends.submit"
    settings.TOPOBANK_TASK_RECLAIM_AFTER = 0
    requests.clear()
    yield requests


def _start(topo):
    """Dispatch `topo`'s processing to the backend; returns its request."""
    assert run_task(Topography.objects.get(pk=topo.pk), force=True)
    return requests[-1]


def _run(request, attempt="attempt", fail=None):
    """Do what the runtime does; returns the report."""
    target = backends.attempt_target(request, attempt)
    if fail is not None:
        with mock.patch(
            "topobank_file_processing.handler.inspect_datafile", side_effect=fail
        ):
            return run(target, DjangoStorage(default_storage))
    return run(target, DjangoStorage(default_storage))


#
# The hand-off
#


@pytest.mark.django_db(transaction=True)
def test_a_backend_is_handed_the_request(broker, backend):
    topo = Topography1DFactory()

    request = _start(topo)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.STARTED
    assert request["task_id"] == str(stored.task_id)
    assert request["measurement"] == topo.pk
    assert request["target"] == stored.processing_folder(stored.task_id)
    assert request["source"] == stored.datafile.file.name
    assert request["parameters"]["steps"] == list(
        stored.inspection_parameters().steps
    )
    # JSON-safe
    assert json.loads(json.dumps(request)) == request
    assert broker == []


@pytest.mark.django_db(transaction=True)
def test_a_backend_of_the_first_kind_is_still_called(broker, backend, settings):
    settings.TOPOBANK_PROCESSING_BACKEND = "tests.manager.test_backends.legacy_backend"
    topo = Topography1DFactory()

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        assert run_task(Topography.objects.get(pk=topo.pk), force=True)

    stored = Topography.objects.get(pk=topo.pk)
    assert requests == [(topo.pk, str(stored.task_id))]
    assert any(issubclass(w.category, DeprecationWarning) for w in caught)


def test_each_attempt_writes_into_a_folder_of_its_own():
    request = {
        "version": 1,
        "task_id": "e3c1a3a2-55a7-4b0c-8f3e-0d8f6a3f6b11",
        "measurement": 7,
        "source": "uploads/7/m.txt",
        "target": "derived/7/e3c1a3a2-55a7-4b0c-8f3e-0d8f6a3f6b11",
        "parameters": {
            "name": "m",
            "filename": "m.txt",
            "data_source": None,
            "size_x": 1.0,
            "size_y": None,
            "unit": "um",
            "height_scale": 1.0,
            "is_periodic": False,
            "fill_undefined_data_mode": "do-not-fill",
            "detrend_mode": "center",
            "instrument_name": "",
            "instrument_parameters": {},
        },
    }
    assert backends.attempt_target(request, "a").target == f"{request['target']}/a"


#
# Recording a report
#


@pytest.mark.django_db(transaction=True)
def test_a_report_is_recorded(broker, backend):
    topo = Topography1DFactory()
    Topography.objects.filter(pk=topo.pk).update(resolution_x=None)
    request = _start(topo)
    report = _run(request)
    cleaned_up = []

    assert backends.record_report(report.model_dump(mode="json"), clean_up=cleaned_up.append)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.SUCCESS
    assert stored.resolution_x is not None
    names = set(stored.derived.files.values_list("filename", flat=True))
    assert {"squeezed.nc", "thumbnail.jpeg", "index.json", "result.json"} <= names
    (work_left,) = cleaned_up
    assert topo.derived_id in work_left["folders"]
    # Delivered again: the run has ended
    assert not backends.record_report(report.model_dump(mode="json"), clean_up=cleaned_up.append)


@pytest.mark.django_db(transaction=True)
def test_a_failed_run_is_recorded_as_failed(broker, backend):
    topo = Topography1DFactory()
    request = _start(topo)
    report = _run(request, fail=MemoryError("out of memory"))

    assert backends.record_report(report.model_dump(mode="json"), clean_up=lambda work: None)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.task_error == "out of memory"
    assert "MemoryError" in stored.task_traceback
    assert stored.derived_id == topo.derived_id


@pytest.mark.parametrize(
    "tamper",
    [
        pytest.param(lambda r: r["result"]["fields"].update(name="x"), id="field"),
        pytest.param(lambda r: r.update(version=99), id="version"),
        pytest.param(
            lambda r: r["result"]["derived"]["thumbnail"]["files"][0].update(
                key="uploads/1/raw.txt"
            ),
            id="file elsewhere",
        ),
        pytest.param(lambda r: r.update(target="derived/0/x"), id="folder elsewhere"),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_a_report_that_is_none_fails_the_run(broker, backend, tamper):
    topo = Topography1DFactory()
    request = _start(topo)
    data = _run(request).model_dump(mode="json")
    tamper(data)

    with pytest.raises(ValueError):
        backends.record_report(data, clean_up=lambda work: None)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.derived_id == topo.derived_id


@pytest.mark.django_db(transaction=True)
def test_a_report_of_another_measurement_is_refused(broker, backend):
    topo = Topography1DFactory()
    other = Topography1DFactory()
    report = _run(_start(topo))

    with pytest.raises(ValueError):
        Topography.objects.get(pk=other.pk).record_report(report)

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.STARTED


@pytest.mark.django_db(transaction=True)
def test_the_report_of_a_deleted_measurement_is_cleaned_up_after(broker, backend):
    topo = Topography1DFactory()
    report = _run(_start(topo))
    Topography.objects.filter(pk=topo.pk).delete()
    cleaned_up = []

    assert not backends.record_report(report, clean_up=cleaned_up.append)

    (work_left,) = cleaned_up
    assert work_left["topography"] == topo.pk
    assert work_left["task_id"] == report.task_id


#
# Reports in storage
#


@pytest.mark.django_db(transaction=True)
def test_the_report_of_a_run_is_told_by_its_key(broker, backend):
    topo = Topography1DFactory()
    request = _start(topo)
    stored = Topography.objects.get(pk=topo.pk)
    name = backends.result_file_key(stored, stored.task_id, "a1")

    assert backends.parse_result_key(f"media/{name}") == (
        name,
        topo.pk,
        request["task_id"],
    )
    assert backends.parse_result_key(name.replace("result.json", "index.json")) is None
    assert backends.parse_result_key(f"uploads/{topo.pk}/result.json") is None


@pytest.mark.django_db(transaction=True)
def test_a_stored_report_is_recorded(broker, backend):
    topo = Topography1DFactory()
    report = _run(_start(topo))
    name = report.result.run_files[-1]["key"]

    assert backends.record_result_file(f"media/{name}", clean_up=lambda work: None)

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.SUCCESS
    # Notified again
    assert not backends.record_result_file(name, clean_up=lambda work: None)


@pytest.mark.parametrize(
    "content, message",
    [
        pytest.param(b"{oops", "could not be read", id="no JSON"),
        pytest.param(b"[]", "no JSON object", id="no object"),
    ],
)
@pytest.mark.django_db(transaction=True)
def test_a_stored_report_that_cannot_be_read_fails_the_run(
    broker, backend, content, message
):
    topo = Topography1DFactory()
    request = _start(topo)
    name = f"{request['target']}/a/result.json"
    default_storage.save(name, ContentFile(content))

    assert backends.record_result_file(name, clean_up=lambda work: None)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert message in stored.task_error


@pytest.mark.django_db(transaction=True)
def test_a_stored_report_for_another_run_fails_the_run(broker, backend):
    topo = Topography1DFactory()
    report = _run(_start(topo))
    name = report.result.run_files[-1]["key"]
    data = report.model_dump(mode="json")
    data["measurement"] = 0
    default_storage.delete(name)
    default_storage.save(name, ContentFile(json.dumps(data).encode()))

    assert backends.record_result_file(name, clean_up=lambda work: None)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert "does not answer" in stored.task_error


@pytest.mark.django_db(transaction=True)
def test_an_error_the_database_cannot_store_is_recorded_escaped(broker, backend):
    topo = Topography1DFactory()
    report = _run(_start(topo), fail=RuntimeError("Cannot read 'scan\x00.sur'."))
    name = report.result.run_files[-1]["key"]

    assert backends.record_result_file(name, clean_up=lambda work: None)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.task_error == "Cannot read 'scan\\x00.sur'."


def _age(topo, minutes):
    Topography.objects.filter(pk=topo.pk).update(
        task_start_time=timezone.now() - timedelta(minutes=minutes)
    )


@pytest.mark.django_db(transaction=True)
def test_a_report_without_its_notification_is_recorded_by_the_sweep(
    broker, backend, settings
):
    settings.TOPOBANK_PROCESSING_REPORTS_IN_STORAGE = True
    topo = Topography1DFactory()
    request = _start(topo)
    _run(request)

    # Within its grace: not looked at, nor to be failed as lost
    assert backends.sweep_unrecorded_results(clean_up=lambda work: None) == (
        0,
        frozenset({request["task_id"]}),
    )
    _age(topo, 10)
    assert backends.sweep_unrecorded_results(clean_up=lambda work: None) == (
        1,
        frozenset(),
    )

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.SUCCESS


@pytest.mark.django_db(transaction=True)
def test_without_reports_in_storage_nothing_is_swept(broker, backend):
    topo = Topography1DFactory()
    _run(_start(topo))
    _age(topo, 10)

    with mock.patch.object(default_storage, "listdir") as listdir:
        assert backends.sweep_unrecorded_results().recorded == 0
    assert not listdir.called
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.STARTED


@pytest.mark.django_db(transaction=True)
def test_the_custodian_records_a_stored_report_rather_than_fail_its_run(
    broker, backend, settings
):
    settings.TOPOBANK_PROCESSING_REPORTS_IN_STORAGE = True
    topo = Topography1DFactory()
    _run(_start(topo))
    _age(topo, 10)

    with mock.patch.object(custodian, "live_task_ids", return_value=None), mock.patch(
        "topobank.manager.models._queue_clean_up_run"
    ):
        summary = custodian.reap_lost_tasks(
            min_age_minutes=0, require_confirmation=False
        )

    assert summary["recorded"] == 1
    assert summary["failed"] == 0
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.SUCCESS


@pytest.mark.django_db(transaction=True)
def test_a_run_without_a_report_is_left_to_the_custodian(broker, backend, settings):
    settings.TOPOBANK_PROCESSING_REPORTS_IN_STORAGE = True
    topo = Topography1DFactory()
    _start(topo)
    _age(topo, 10)

    with mock.patch.object(custodian, "live_task_ids", return_value=None):
        summary = custodian.reap_lost_tasks(
            min_age_minutes=0, require_confirmation=False
        )

    assert summary["recorded"] == 0
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.FAILURE


@pytest.mark.django_db(transaction=True)
def test_a_run_whose_report_could_not_be_looked_for_is_not_failed_as_lost(
    broker, backend, settings
):
    """Storage failing during the sweep: the run may well have a report, so the
    custodian keeps it a suspect but does not fail it this pass."""
    settings.TOPOBANK_PROCESSING_REPORTS_IN_STORAGE = True
    topo = Topography1DFactory()
    _run(_start(topo))
    _age(topo, 10)
    task_id = str(Topography.objects.get(pk=topo.pk).task_id)

    with mock.patch.object(
        default_storage, "listdir", side_effect=OSError("SlowDown")
    ), mock.patch.object(custodian, "live_task_ids", return_value=None):
        assert backends.sweep_unrecorded_results() == (0, frozenset({task_id}))
        summary = custodian.reap_lost_tasks(
            min_age_minutes=0, require_confirmation=False
        )

    assert summary["failed"] == 0
    assert summary["spared"] == 1
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.STARTED

    # With storage back, the report is recorded
    with mock.patch.object(custodian, "live_task_ids", return_value=None), mock.patch(
        "topobank.manager.models._queue_clean_up_run"
    ):
        summary = custodian.reap_lost_tasks(
            min_age_minutes=0, require_confirmation=False
        )
    assert summary["recorded"] == 1
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.SUCCESS


@pytest.mark.django_db(transaction=True)
def test_runs_of_a_model_whose_sweep_failed_are_not_failed_as_lost(
    broker, backend, settings
):
    settings.TOPOBANK_PROCESSING_REPORTS_IN_STORAGE = True
    topo = Topography1DFactory()
    _start(topo)
    _age(topo, 10)

    with mock.patch.object(
        Topography, "sweep_unrecorded_results", side_effect=RuntimeError("broken")
    ), mock.patch.object(custodian, "live_task_ids", return_value=None):
        summary = custodian.reap_lost_tasks(
            min_age_minutes=0, require_confirmation=False
        )

    assert summary["failed"] == 0
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.STARTED


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "result", [{"fields": None}, {"derived": ["squeezed"]}, "result"]
)
def test_a_report_that_cannot_be_decoded_fails_its_run(broker, backend, result):
    """It still names its run: that run is failed and cleaned up after, rather
    than left started."""
    topo = Topography1DFactory()
    request = _start(topo)
    data = _run(request).model_dump(mode="json")
    data["result"] = result
    cleaned_up = []

    with pytest.raises(ValueError, match="cannot be read"):
        backends.record_report(data, clean_up=cleaned_up.append)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert "cannot be read" in stored.task_error
    assert cleaned_up and cleaned_up[0]["task_id"] == request["task_id"]


@pytest.mark.django_db(transaction=True)
def test_a_run_within_the_grace_of_the_sweep_is_not_failed_as_lost(
    broker, backend, settings
):
    """However short the custodian's own threshold: its report may be about to
    be notified."""
    settings.TOPOBANK_PROCESSING_REPORTS_IN_STORAGE = True
    settings.TOPOBANK_RESULT_SWEEP_GRACE = 30 * 60
    topo = Topography1DFactory()
    _run(_start(topo))
    _age(topo, 20)

    with mock.patch.object(custodian, "live_task_ids", return_value=None):
        summary = custodian.reap_lost_tasks(
            min_age_minutes=0, require_confirmation=False
        )

    assert summary["failed"] == 0
    assert summary["spared"] == 1
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.STARTED


@pytest.mark.django_db(transaction=True)
def test_the_files_of_a_measurement_gone_are_deleted_only_once_that_commits(
    broker, backend
):
    topo = Topography1DFactory()
    report = _run(_start(topo)).model_dump(mode="json")
    cleaned_up = []

    with pytest.raises(RuntimeError):
        with transaction.atomic():
            Topography.all_objects.filter(pk=topo.pk).delete()
            assert not backends.record_report(report, clean_up=cleaned_up.append)
            raise RuntimeError("rolled back")

    assert cleaned_up == []
    assert Topography.objects.filter(pk=topo.pk).exists()

    Topography.all_objects.filter(pk=topo.pk).delete()
    assert not backends.record_report(report, clean_up=cleaned_up.append)
    assert [work["topography"] for work in cleaned_up] == [topo.pk]


@pytest.mark.django_db(transaction=True)
def test_a_report_of_the_wrong_structure_fails_its_run(broker, backend):
    """It decodes, but its checks trip over it: no report, all the same."""
    topo = Topography1DFactory()
    request = _start(topo)
    report = _run(request)
    name = report.result.run_files[-1]["key"]
    data = report.model_dump(mode="json")
    data["result"]["derived"]["squeezed"] = {
        "version": "1",
        "required": False,
        "error": "failed",
        "files": 7,
    }
    default_storage.delete(name)
    default_storage.save(name, ContentFile(json.dumps(data).encode()))

    assert backends.record_result_file(name, clean_up=lambda work: None)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert "malformed" in stored.task_error


def test_a_report_round_trips_through_json():
    report = RunReport(target="derived/1/x/a", task_id="t", measurement=1)
    assert RunReport.model_validate(json.loads(json.dumps(report.model_dump(mode="json")))) == report


@pytest.mark.django_db(transaction=True)
def test_a_run_that_ended_without_a_report_is_failed(broker, backend):
    topo = Topography1DFactory()
    request = _start(topo)
    stored = Topography.objects.get(pk=topo.pk)
    cleaned_up = []

    assert backends.fail_run(
        stored, request["task_id"], "Task timed out\x00", "trace", cleaned_up.append
    )

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.task_error == "Task timed out\\x00"
    assert stored.task_traceback == "trace"
    assert cleaned_up and cleaned_up[0]["task_id"] == request["task_id"]
    # Once ended, nothing more
    assert not backends.fail_run(stored, request["task_id"], "again")


@pytest.mark.django_db(transaction=True)
def test_a_stored_report_is_recorded_once_storage_comes_back(broker, backend):
    """Not the run's error: the run stays started for the notification to be
    delivered again."""
    topo = Topography1DFactory()
    report = _run(_start(topo))
    name = report.result.run_files[-1]["key"]

    with mock.patch.object(
        Topography, "apply_inspection", side_effect=OSError("SlowDown")
    ), pytest.raises(OSError):
        backends.record_result_file(name, clean_up=lambda work: None)

    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.STARTED
    assert backends.record_result_file(name, clean_up=lambda work: None)
    assert Topography.objects.get(pk=topo.pk).task_state == TaskStateModel.SUCCESS


@pytest.mark.django_db(transaction=True)
def test_a_failed_run_keeps_its_error_over_values_the_database_refuses(
    broker, backend
):
    topo = Topography1DFactory()
    report = _run(_start(topo), fail=RuntimeError("The file is truncated."))
    name = report.result.run_files[-1]["key"]
    data = report.model_dump(mode="json")
    data["result"]["fields"]["instrument_name"] = "AFM\x00"
    default_storage.delete(name)
    default_storage.save(name, ContentFile(json.dumps(data).encode()))

    assert backends.record_result_file(name, clean_up=lambda work: None)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.task_error == "The file is truncated."
    assert stored.instrument_name == topo.instrument_name
