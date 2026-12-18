"""Tests for utils module on topobank level"""

import json

import numpy as np
import pytest

from topobank.supplib.dict import (
    SplitDictionaryHere,
    rename_legacy_file_keys,
    store_split_dict,
)
from topobank.testing.factories import ManifestSetFactory

pytestmark = pytest.mark.filterwarnings(
    "ignore:`SplitDictionaryHere` is deprecated:DeprecationWarning"
)


def test_split_dictionary_here_is_deprecated():
    with pytest.warns(DeprecationWarning):
        SplitDictionaryHere("series-0", {"x": [1]})


@pytest.mark.django_db
def test_store_split_dict_with_supplementary():
    folder = ManifestSetFactory()

    series_0 = SplitDictionaryHere(
        "series-0",
        {
            "x": [1, 2, 3],
            "y": np.array([2, 4, 6]),
        },
        supplementary=dict(extra_info="This is some supplementary data"),
    )

    result_dict = {
        "name": "Test result",
        "series": [series_0],
    }

    store_split_dict(folder, "result", result_dict)

    # The supplementary data is part of the top level dict, which names the file
    # the series went to under `file`
    split_result = json.load(folder.open_file("result.json"))
    assert split_result["series"] == [
        {"extra_info": "This is some supplementary data", "file": "series-0.json"}
    ]
    # ...but not of the series
    assert folder.read_json("series-0.json") == {"x": [1, 2, 3], "y": [2, 4, 6]}


@pytest.mark.django_db
def test_store_split_dict_with_nan():
    folder = ManifestSetFactory()

    series_0 = SplitDictionaryHere(
        "series-0",
        {
            "x": [1, 2, 3],
            "y": np.array([np.nan, 2, np.nan]),
        },
    )

    result_dict = {
        "name": "Test result",
        "series": [series_0],
    }

    store_split_dict(folder, "result", result_dict)

    # `NaN` should be represented as `null`
    series_0_json_file = folder.open_file("series-0.json", "rb")
    assert b"null" in series_0_json_file.read()


def test_rename_legacy_file_keys():
    assert rename_legacy_file_keys(
        {
            "name": "x",
            "series": [{"__external__": "series-0.json", "name": "A"}, 3],
            "nested": {"inner": {"__external__": "a.json"}},
            "value": "__external__",
        }
    ) == {
        "name": "x",
        "series": [{"file": "series-0.json", "name": "A"}, 3],
        "nested": {"inner": {"file": "a.json"}},
        "value": "__external__",
    }
