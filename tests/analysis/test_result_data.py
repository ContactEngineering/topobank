"""The result in the database, `WorkflowResult.result_data`: what the workflow
returned, as written to its result file (`result.json`). It spares the object
store a request per result whenever a list or a plot reads a result, and it can
be queried."""

import json
import math
import uuid
from unittest import mock

import numpy as np
import pytest
from django.core.files.base import ContentFile

from topobank.analysis import models as analysis_models
from topobank.analysis.models import RESULT_FILE_BASENAME, Workflow, WorkflowResult
from topobank.analysis.tasks import execute_workflow
from topobank.files.models import ManifestSet
from topobank.manager.models import Topography
from topobank.supplib.dict import store_split_dict
from topobank.testing.factories import TopographyAnalysisFactory


def _pending_analysis(topo, workflow_name):
    return TopographyAnalysisFactory.create(
        subject_topography=topo,
        workflow_name=workflow_name,
        kwargs=Workflow(name=workflow_name).get_default_kwargs(),
        result=None,
        task_state=WorkflowResult.PENDING,
    )


@pytest.fixture
def returning_workflow(test_workflow, monkeypatch):
    """`topobank.testing.test`, changed to return its result, which the run then
    writes, as the workflows of the plugins do; it writes the file itself."""
    implementation = test_workflow.implementation

    def topography_implementation(self, analysis, progress_recorder=None, timer=None):
        return {"name": "Returned", "xunit": "m", "series": []}

    monkeypatch.setattr(implementation, "topography_implementation", topography_implementation)
    return test_workflow


def _file_content(analysis):
    with analysis.folder.open_file(f"{RESULT_FILE_BASENAME}.json", "rb") as f:
        return json.loads(f.read())


def _no_storage_reads():
    """Fails any read of a file from a folder."""
    return mock.patch.object(
        ManifestSet, "open_file", side_effect=AssertionError("read from storage")
    )


@pytest.mark.django_db
def test_a_run_stores_its_result_file_in_the_database(two_topos, returning_workflow):
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")

    execute_workflow.apply(args=(analysis.id,))

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.task_state == WorkflowResult.SUCCESS
    assert analysis.result_data == _file_content(analysis)
    with _no_storage_reads():
        assert analysis.result == analysis.result_data


@pytest.mark.django_db
def test_a_result_written_by_its_workflow_is_stored_when_first_read(
    two_topos, test_workflow
):
    """`topobank.testing.test` writes its result file itself and returns none:
    the copy is made the first time the file is read."""
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")
    execute_workflow.apply(args=(analysis.id,))
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result_data is None

    metadata = analysis.result

    assert metadata == _file_content(analysis)
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result_data == metadata
    with _no_storage_reads():
        assert analysis.result == metadata


@pytest.mark.django_db
def test_an_older_result_is_stored_when_first_read(test_workflow):
    analysis = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=analysis.pk).update(result_data=None)
    analysis = WorkflowResult.objects.get(pk=analysis.pk)

    metadata = analysis.result

    assert metadata == _file_content(analysis)
    assert WorkflowResult.objects.get(pk=analysis.pk).result_data == metadata


@pytest.mark.django_db
def test_the_copy_is_not_filled_for_another_run(test_workflow):
    """The instance was loaded before another run replaced the result: what it
    read may be the old file, which must not become the copy."""
    analysis = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=analysis.pk).update(result_data=None)
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    WorkflowResult.objects.filter(pk=analysis.pk).update(task_id=uuid.uuid4())

    analysis.result

    assert WorkflowResult.objects.get(pk=analysis.pk).result_data is None


@pytest.mark.django_db
def test_the_copy_is_not_filled_for_an_unfinished_result(test_workflow):
    analysis = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        result_data=None, task_state=WorkflowResult.STARTED
    )
    analysis = WorkflowResult.objects.get(pk=analysis.pk)

    analysis.result

    assert WorkflowResult.objects.get(pk=analysis.pk).result_data is None


@pytest.mark.django_db
def test_a_large_result_file_is_not_stored(two_topos, returning_workflow, monkeypatch):
    monkeypatch.setattr(analysis_models, "RESULT_DATA_MAX_BYTES", 10)
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")

    execute_workflow.apply(args=(analysis.id,))

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.task_state == WorkflowResult.SUCCESS
    assert analysis.result_data is None
    # ...but its size is known, which tells that it is too large
    assert analysis.result_size == len(
        analysis.folder.find_file(f"{RESULT_FILE_BASENAME}.json").read()
    )
    # Read from storage instead, every time
    assert analysis.result == _file_content(analysis)
    assert WorkflowResult.objects.get(pk=analysis.pk).result_data is None


@pytest.mark.django_db
def test_a_resubmitted_result_drops_the_previous_copy(two_topos, returning_workflow):
    """A run need not end in `save_result`: a dispatcher other than Celery may
    write the result file itself. The previous run's copy must not outlive it."""
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")
    execute_workflow.apply(args=(analysis.id,))
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result["name"] == "Returned"

    analysis.submit()

    assert analysis.result_data is None
    assert WorkflowResult.objects.get(pk=analysis.pk).result_data is None

    # The new run writes its result itself and succeeds
    new_result = {"name": "Rerun", "xunit": "m", "series": []}
    store_split_dict(analysis.folder, RESULT_FILE_BASENAME, new_result)
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        task_state=WorkflowResult.SUCCESS, task_id=uuid.uuid4()
    )

    # Neither this instance nor a fresh one sees the previous run's result
    assert analysis.result["name"] == "Rerun"
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result == new_result
    assert WorkflowResult.objects.get(pk=analysis.pk).result_data == (
        new_result
    )


@pytest.mark.django_db
def test_non_finite_values_are_stored_as_null(two_topos, test_workflow, monkeypatch):
    """JSON has no NaN or Infinity: a value that is not finite, e.g. a roughness
    parameter that is undefined, is written to the result file as null, which
    every reader of the file can parse, and is None in the result."""

    def topography_implementation(self, analysis, progress_recorder=None, timer=None):
        return {
            "name": "Non-finite",
            "undefined": np.float32("nan"),
            "large": math.inf,
            "small": -math.inf,
            "rows": [{"value": np.float32("nan")}, {"value": 1.5}],
            "series": [],
        }

    monkeypatch.setattr(
        test_workflow.implementation, "topography_implementation",
        topography_implementation,
    )
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")

    execute_workflow.apply(args=(analysis.id,))

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.task_state == WorkflowResult.SUCCESS
    content = analysis.folder.find_file(f"{RESULT_FILE_BASENAME}.json").read()
    json.loads(content, parse_constant=_refuse)
    assert analysis.result_data is not None
    with _no_storage_reads():
        metadata = analysis.result
    assert metadata["undefined"] is None
    assert metadata["large"] is None
    assert metadata["small"] is None
    assert metadata["rows"] == [{"value": None}, {"value": 1.5}]


def _refuse(constant):
    raise ValueError(f"{constant} is not JSON")


@pytest.mark.django_db
def test_non_finite_values_are_stored_when_first_read(test_workflow):
    """An older result whose file holds `NaN` or `Infinity`, which results were
    written with before they were written as null, gets its copy like any
    other, the first time it is read."""
    analysis = TopographyAnalysisFactory()
    analysis.folder.save_file(
        f"{RESULT_FILE_BASENAME}.json",
        "der",
        ContentFile(
            b'{"name": "Older", "large": Infinity, "small": -Infinity, '
            b'"undefined": NaN, "series": []}'
        ),
    )
    WorkflowResult.objects.filter(pk=analysis.pk).update(result_data=None)
    analysis = WorkflowResult.objects.get(pk=analysis.pk)

    assert analysis.result["large"] == math.inf

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result_data is not None
    with _no_storage_reads():
        metadata = analysis.result
    assert metadata["large"] == math.inf
    assert metadata["small"] == -math.inf
    assert math.isnan(metadata["undefined"])


@pytest.mark.django_db
def test_the_size_is_recorded(two_topos, returning_workflow):
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")
    execute_workflow.apply(args=(analysis.id,))
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    content = analysis.folder.find_file(f"{RESULT_FILE_BASENAME}.json").read()
    assert analysis.result_size == len(content)

    analysis.submit()
    assert WorkflowResult.objects.get(pk=analysis.pk).result_size is None


@pytest.mark.django_db
def test_the_size_of_a_large_older_result_is_recorded_when_first_read(
    test_workflow, monkeypatch
):
    analysis = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        result_data=None, result_size=None
    )
    monkeypatch.setattr(analysis_models, "RESULT_DATA_MAX_BYTES", 10)
    analysis = WorkflowResult.objects.get(pk=analysis.pk)

    assert analysis.result == _file_content(analysis)

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result_data is None
    assert analysis.result_size > 10


@pytest.mark.django_db
def test_legacy_file_keys_are_renamed(test_workflow):
    """Result files from before the key `file` name the files of their series
    under `__external__`; the result has `file`, in the database and when read
    from storage."""
    analysis = TopographyAnalysisFactory()
    legacy = {
        "name": "Older",
        "series": [{"__external__": "series-0.json", "name": "A", "nbDataPoints": 3}],
    }
    analysis.folder.save_json(f"{RESULT_FILE_BASENAME}.json", legacy)
    expected = {
        "name": "Older",
        "series": [{"file": "series-0.json", "name": "A", "nbDataPoints": 3}],
    }

    # An unfinished result is read from storage, without a copy
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        result_data=None, task_state=WorkflowResult.STARTED
    )
    assert WorkflowResult.objects.get(pk=analysis.pk).result == expected

    WorkflowResult.objects.filter(pk=analysis.pk).update(
        task_state=WorkflowResult.SUCCESS
    )
    assert WorkflowResult.objects.get(pk=analysis.pk).result == expected
    assert WorkflowResult.objects.get(pk=analysis.pk).result_data == expected


@pytest.mark.django_db
def test_split_dictionaries_are_named_under_file(two_topos, test_workflow, monkeypatch):
    """A workflow that still returns `SplitDictionaryHere` (deprecated) gets its
    series written, and named under `file`."""
    from topobank.analysis.workflows import wrap_series

    def topography_implementation(self, analysis, progress_recorder=None, timer=None):
        return {
            "name": "Split",
            "series": wrap_series([{"name": "A", "x": [1, 2], "y": [3, 4]}]),
        }

    monkeypatch.setattr(
        test_workflow.implementation, "topography_implementation",
        topography_implementation,
    )
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")

    with pytest.warns(DeprecationWarning):
        execute_workflow.apply(args=(analysis.id,))

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result["series"] == [
        {
            "name": "A",
            "nbDataPoints": 2,
            "xRange": [1.0, 2.0],
            "yRange": [3.0, 4.0],
            "file": "series-0.json",
        }
    ]
    assert analysis.folder.read_json("series-0.json") == {
        "name": "A", "x": [1, 2], "y": [3, 4]
    }


@pytest.mark.django_db
def test_result_metadata_is_a_deprecated_alias(test_workflow):
    analysis = TopographyAnalysisFactory()
    with pytest.warns(DeprecationWarning):
        assert analysis.result_metadata == analysis.result


@pytest.mark.django_db
def test_constants_read_the_same_from_storage_and_database(test_workflow, monkeypatch):
    """A result file may hold the constants as strings; whichever way the result
    is read, they come out as floats."""
    analysis = TopographyAnalysisFactory()
    analysis.folder.save_json(
        f"{RESULT_FILE_BASENAME}.json", {"name": "Quoted", "value": "Infinity"}
    )
    WorkflowResult.objects.filter(pk=analysis.pk).update(result_data=None)

    # From the database
    WorkflowResult.objects.get(pk=analysis.pk).result
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result_data is not None
    assert analysis.result["value"] == math.inf

    # From storage, for a file too large for the database
    WorkflowResult.objects.filter(pk=analysis.pk).update(result_data=None)
    monkeypatch.setattr(analysis_models, "RESULT_DATA_MAX_BYTES", 10)
    assert WorkflowResult.objects.get(pk=analysis.pk).result["value"] == math.inf

    # From storage, for an unfinished result
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        task_state=WorkflowResult.STARTED
    )
    assert WorkflowResult.objects.get(pk=analysis.pk).result["value"] == math.inf


@pytest.mark.django_db
def test_a_run_submitted_again_meanwhile_records_nothing(
    two_topos, test_workflow, monkeypatch
):
    """A resubmission while the run computes takes the row over: the old run,
    computed for the data as it was, writes neither its result file nor the
    row, which stays the new run's."""
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")
    resubmission = str(uuid.uuid4())

    def submitted_again_meanwhile(self, analysis, progress_recorder=None, timer=None):
        row = WorkflowResult.objects.get(pk=analysis.pk)
        row.set_pending_state()
        WorkflowResult.objects.filter(pk=analysis.pk).update(task_id=resubmission)
        return {"name": "Stale", "xunit": "m", "series": []}

    monkeypatch.setattr(
        test_workflow.implementation,
        "topography_implementation",
        submitted_again_meanwhile,
    )

    execute_workflow.apply(args=(analysis.id,))

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.task_state == WorkflowResult.PENDING
    assert str(analysis.task_id) == resubmission
    assert analysis.task_end_time is None
    assert analysis.result_data is None
    assert not analysis.folder.exists(f"{RESULT_FILE_BASENAME}.json")
