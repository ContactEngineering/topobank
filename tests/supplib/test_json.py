"""What `topobank.supplib.json` keeps for plugins that still import from it."""

import math

import numpy as np
import pytest
from topobank_file_processing import json_values

from topobank.supplib import json as supplib_json


def test_the_encoder_is_the_one_of_json_values():
    assert supplib_json.ExtendedJSONEncoder is json_values.ExtendedJSONEncoder


def test_none_to_nan_is_deprecated_but_works():
    with pytest.warns(DeprecationWarning, match="none_to_nan") as record:
        result = supplib_json.none_to_nan({"a": [1.0, None], "b": "x"})
    assert len(record) == 1  # not one for each nested value
    assert result["a"][0] == 1.0 and math.isnan(result["a"][1])
    assert result["b"] == "x"


def test_nan_to_none_is_deprecated_but_works():
    with pytest.warns(DeprecationWarning, match="nan_to_none") as record:
        result = supplib_json.nan_to_none(
            {
                "list": [1.0, float("nan")],
                "array": np.array([np.nan, 2.0]),
                "masked": np.ma.masked_invalid([3.0, np.nan]),
            }
        )
    assert len(record) == 1
    assert result == {"list": [1.0, None], "array": [None, 2.0], "masked": [3.0, None]}
