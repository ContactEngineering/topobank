"""The data migration that renames `__external__` to `file` in `result_data`."""

import importlib

import pytest
from django.apps import apps
from django.db import connection

from topobank.analysis.models import WorkflowResult
from topobank.analysis.workflows import series_entry
from topobank.testing.factories import TopographyAnalysisFactory

migration = importlib.import_module(
    "topobank.analysis.migrations.0071_workflowresult_result_data"
)


@pytest.mark.django_db
def test_legacy_file_keys_are_renamed_in_the_database(test_workflow):
    legacy = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=legacy.pk).update(
        result_data={
            "name": "Older",
            "label": '"__external__": is only a key',
            "series": [{"__external__": "series-0.json", "name": "A"}],
        }
    )
    untouched = TopographyAnalysisFactory()
    WorkflowResult.objects.filter(pk=untouched.pk).update(
        result_data={"name": "New", "series": [{"file": "series-0.json"}]}
    )

    with connection.schema_editor() as schema_editor:
        migration.rename_legacy_file_keys(apps, schema_editor)

    assert WorkflowResult.objects.get(pk=legacy.pk).result_data == {
        "name": "Older",
        "label": '"__external__": is only a key',
        "series": [{"file": "series-0.json", "name": "A"}],
    }
    assert WorkflowResult.objects.get(pk=untouched.pk).result_data == {
        "name": "New",
        "series": [{"file": "series-0.json"}],
    }


def test_series_entry():
    assert series_entry(
        {"name": "A", "x": [1, 2, float("nan")], "y": [3, float("inf"), 4]},
        "series-0.json",
    ) == {
        "file": "series-0.json",
        "name": "A",
        "nbDataPoints": 3,
        "xRange": [1.0, 2.0],
        "yRange": [3.0, 4.0],
    }
    assert series_entry(
        {"name": "B", "q": [1], "visible": False}, "b.json", primary_key="q"
    ) == {"file": "b.json", "name": "B", "nbDataPoints": 1, "visible": False, "xRange": [1.0, 1.0]}
