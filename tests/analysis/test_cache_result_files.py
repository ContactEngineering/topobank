"""The management command `cache_result_files`."""

import json

import pytest
from django.core.management import call_command

from topobank.files.models import Manifest
from topobank.testing.factories import TopographyAnalysisFactory


@pytest.mark.django_db
def test_cache_result_files_command(db):
    analysis = TopographyAnalysisFactory()
    folder = analysis.folder
    folder.save_json("series-0.json", {"x": [1]})
    folder.save_json("series-1.json", {"x": [2]})
    folder.save_json("other.json", {"x": [3]})

    call_command("cache_result_files", "--dry-run")
    assert not Manifest.objects.filter(cached_content__isnull=False).exists()

    call_command("cache_result_files")
    copied = {
        m.filename: m.cached_content for m in Manifest.with_content.filter(folder=folder)
    }
    assert json.loads(copied["series-0.json"]) == {"x": [1]}
    assert json.loads(copied["series-1.json"]) == {"x": [2]}
    assert copied["other.json"] is None

    # Only results of the given workflows
    call_command(
        "cache_result_files",
        "--filename-regex",
        r"^other\.json$",
        "--workflow",
        "some.other.workflow",
    )
    assert (
        Manifest.with_content.get(folder=folder, filename="other.json").cached_content
        is None
    )
    call_command(
        "cache_result_files",
        "--filename-regex",
        r"^other\.json$",
        "--workflow",
        analysis.workflow_name,
    )
    assert json.loads(
        Manifest.with_content.get(folder=folder, filename="other.json").cached_content
    ) == {"x": [3]}
