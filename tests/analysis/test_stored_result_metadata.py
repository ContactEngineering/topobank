"""The copy of a result's top-level file (`result.json`) in the database,
`WorkflowResult.stored_result_metadata`, which spares the object store a request
per result whenever a list or a plot reads the result's units, labels or
series names."""

import json
import math
import uuid
from unittest import mock

import numpy as np
import pytest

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
    assert analysis.stored_result_metadata == _file_content(analysis)
    with _no_storage_reads():
        assert analysis.result_metadata == analysis.stored_result_metadata


@pytest.mark.django_db
def test_a_result_written_by_its_workflow_is_stored_when_first_read(
    two_topos, test_workflow
):
    """`topobank.testing.test` writes its result file itself and returns none:
    the copy is made the first time the file is read."""
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")
    execute_workflow.apply(args=(analysis.id,))
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.stored_result_metadata is None

    metadata = analysis.result_metadata

    assert metadata == _file_content(analysis)
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.stored_result_metadata == metadata
    with _no_storage_reads():
        assert analysis.result_metadata == metadata


@pytest.mark.django_db
def test_an_older_result_is_stored_when_first_read(test_workflow):
    analysis = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=analysis.pk).update(stored_result_metadata=None)
    analysis = WorkflowResult.objects.get(pk=analysis.pk)

    metadata = analysis.result_metadata

    assert metadata == _file_content(analysis)
    assert WorkflowResult.objects.get(pk=analysis.pk).stored_result_metadata == metadata


@pytest.mark.django_db
def test_the_copy_is_not_filled_for_another_run(test_workflow):
    """The instance was loaded before another run replaced the result: what it
    read may be the old file, which must not become the copy."""
    analysis = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=analysis.pk).update(stored_result_metadata=None)
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    WorkflowResult.objects.filter(pk=analysis.pk).update(task_id=uuid.uuid4())

    analysis.result_metadata

    assert WorkflowResult.objects.get(pk=analysis.pk).stored_result_metadata is None


@pytest.mark.django_db
def test_the_copy_is_not_filled_for_an_unfinished_result(test_workflow):
    analysis = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        stored_result_metadata=None, task_state=WorkflowResult.STARTED
    )
    analysis = WorkflowResult.objects.get(pk=analysis.pk)

    analysis.result_metadata

    assert WorkflowResult.objects.get(pk=analysis.pk).stored_result_metadata is None


@pytest.mark.django_db
def test_a_large_result_file_is_not_stored(two_topos, returning_workflow, monkeypatch):
    monkeypatch.setattr(analysis_models, "STORED_RESULT_METADATA_MAX_SIZE", 10)
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")

    execute_workflow.apply(args=(analysis.id,))

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.task_state == WorkflowResult.SUCCESS
    assert analysis.stored_result_metadata is None
    # Read from storage instead, every time
    assert analysis.result_metadata == _file_content(analysis)
    assert WorkflowResult.objects.get(pk=analysis.pk).stored_result_metadata is None


@pytest.mark.django_db
def test_the_full_result_reads_only_the_series_from_storage(test_workflow):
    analysis = TopographyAnalysisFactory()
    expected = WorkflowResult.objects.get(pk=analysis.pk).result
    # The factory's workflow writes its file itself; reading fills the copy
    WorkflowResult.objects.get(pk=analysis.pk).result_metadata
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.stored_result_metadata is not None

    with mock.patch.object(
        ManifestSet, "open_file", autospec=True, side_effect=ManifestSet.open_file
    ) as open_file:
        assert analysis.result == expected

    opened = [call.args[1] for call in open_file.call_args_list]
    assert f"{RESULT_FILE_BASENAME}.json" not in opened


@pytest.mark.django_db
def test_reading_the_full_result_fills_the_copy(test_workflow):
    analysis = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=analysis.pk).update(stored_result_metadata=None)
    analysis = WorkflowResult.objects.get(pk=analysis.pk)

    analysis.result

    assert (
        WorkflowResult.objects.get(pk=analysis.pk).stored_result_metadata
        == _file_content(analysis)
    )


@pytest.mark.django_db
def test_a_resubmitted_result_drops_the_previous_copy(two_topos, returning_workflow):
    """A run need not end in `save_result`: a dispatcher other than Celery may
    write the result file itself. The previous run's copy must not outlive it."""
    analysis = _pending_analysis(Topography.objects.first(), "topobank.testing.test")
    execute_workflow.apply(args=(analysis.id,))
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result_metadata["name"] == "Returned"
    assert analysis.result["name"] == "Returned"

    analysis.submit()

    assert analysis.stored_result_metadata is None
    assert WorkflowResult.objects.get(pk=analysis.pk).stored_result_metadata is None

    # The new run writes its result itself and succeeds
    new_result = {"name": "Rerun", "xunit": "m", "series": []}
    store_split_dict(analysis.folder, RESULT_FILE_BASENAME, new_result)
    WorkflowResult.objects.filter(pk=analysis.pk).update(
        task_state=WorkflowResult.SUCCESS, task_id=uuid.uuid4()
    )

    # Neither this instance nor a fresh one sees the previous run's result
    assert analysis.result_metadata["name"] == "Rerun"
    assert analysis.result["name"] == "Rerun"
    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.result_metadata == new_result
    assert WorkflowResult.objects.get(pk=analysis.pk).stored_result_metadata == (
        new_result
    )


@pytest.mark.django_db
def test_non_finite_values_are_stored(two_topos, test_workflow, monkeypatch):
    """The database stores standard JSON only, which has no NaN or Infinity; a
    result file has them, e.g. for a roughness parameter that is undefined."""

    def topography_implementation(self, analysis, progress_recorder=None, timer=None):
        return {
            "name": "Non-finite",
            "undefined": np.float32("nan"),  # written as NaN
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
    assert analysis.stored_result_metadata is not None
    with _no_storage_reads():
        metadata = analysis.result_metadata
    assert math.isnan(metadata["undefined"])
    assert metadata["large"] == math.inf
    assert metadata["small"] == -math.inf
    assert math.isnan(metadata["rows"][0]["value"])
    assert metadata["rows"][1]["value"] == 1.5


@pytest.mark.django_db
def test_non_finite_values_are_stored_when_first_read(test_workflow):
    """An older result whose file holds `Infinity` gets its copy like any other,
    the first time it is read."""
    analysis = TopographyAnalysisFactory()
    store_split_dict(
        analysis.folder,
        RESULT_FILE_BASENAME,
        {"name": "Older", "large": math.inf, "small": -math.inf, "series": []},
    )
    WorkflowResult.objects.filter(pk=analysis.pk).update(stored_result_metadata=None)
    analysis = WorkflowResult.objects.get(pk=analysis.pk)

    assert analysis.result_metadata["large"] == math.inf

    analysis = WorkflowResult.objects.get(pk=analysis.pk)
    assert analysis.stored_result_metadata is not None
    with _no_storage_reads():
        metadata = analysis.result_metadata
    assert metadata["large"] == math.inf
    assert metadata["small"] == -math.inf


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
    assert analysis.stored_result_metadata is None
    assert not analysis.folder.exists(f"{RESULT_FILE_BASENAME}.json")
