"""`json_values.to_json`: Python values as JSON can hold them."""

import json

import pytest
from topobank_file_processing.json_values import to_json


def test_values_are_made_safe_for_json():
    import datetime

    import numpy as np

    value = {
        1: np.float32(1.5),
        "array": np.arange(3),
        "nan": float("nan"),
        "inf": np.inf,
        "date": datetime.date(2026, 12, 19),
        "text": b"\xc2\xb5m",
        "binary": b"\xff\x00",
        "nested": ({"flag": np.bool_(True)}, {1, 2}),
        "other": object,
    }
    safe = to_json(value)

    assert safe["1"] == 1.5
    assert safe["array"] == [0, 1, 2]
    assert safe["nan"] is None and safe["inf"] is None
    assert safe["date"] == "2026-12-19"
    assert safe["text"] == "\u00b5m"
    assert safe["binary"] == {"base64": "/wA="}
    assert safe["nested"][0] == {"flag": True}
    assert sorted(safe["nested"][1]) == [1, 2]
    assert safe["other"] == str(object)
    json.dumps(safe, allow_nan=False)


def test_extended_precision_is_made_safe_for_json():
    """`tolist` of an extended-precision scalar returns a scalar of the same
    type, which must not send the conversion into endless recursion."""
    import numpy as np

    value = {
        "longdouble": np.longdouble(1.5),
        "clongdouble": np.clongdouble(1 + 2j),
        "longdouble_nan": np.longdouble("nan"),
        "longdouble_array": np.array([1, 2], dtype=np.longdouble),
        "clongdouble_array": np.array([1j], dtype=np.clongdouble),
        "integer": np.int64(7),
    }
    safe = to_json(value)

    assert safe["longdouble"] == 1.5
    assert safe["clongdouble"] == [1.0, 2.0]
    assert safe["longdouble_nan"] is None
    assert safe["longdouble_array"] == [1.0, 2.0]
    assert safe["clongdouble_array"] == [[0.0, 1.0]]
    assert safe["integer"] == 7 and type(safe["integer"]) is int
    json.dumps(safe, allow_nan=False)


def test_a_value_whose_tolist_returns_its_own_type_is_kept_as_text():
    class Stubborn:
        def tolist(self):
            return Stubborn()

        def __str__(self):
            return "stubborn"

    assert to_json(Stubborn()) == "stubborn"


def test_a_default_decides_on_values_that_are_none_of_these():
    marker = object()
    assert to_json({"a": [object()]}, default=lambda value: marker) == {"a": [marker]}

    def refuse(value):
        raise TypeError(f"{type(value).__name__} is no JSON")

    with pytest.raises(TypeError):
        to_json({"a": object()}, default=refuse)


def test_keys_are_written_as_json_dumps_writes_them():
    """None, True and False must not collide with the keys "None", "True" and
    "False"."""
    value = {None: 1, "None": 2, True: 3, "True": 4, False: 5, 6: 7}
    assert to_json(value) == {
        "null": 1,
        "None": 2,
        "true": 3,
        "True": 4,
        "false": 5,
        "6": 7,
    }
    assert json.loads(json.dumps(to_json(value))) == json.loads(json.dumps(value))


def test_numpy_keys_that_are_not_finite_are_written_as_json_spells_them():
    import numpy as np

    assert to_json({np.float32("nan"): 1, np.float64("-inf"): 2}) == {
        "NaN": 1,
        "-Infinity": 2,
    }


def test_keys_that_are_not_finite_are_written_as_json_dumps_writes_them():
    """NaN and infinities must not collide with the keys "nan", "inf" and
    "-inf"."""
    value = {
        float("nan"): 1,
        "nan": 2,
        float("inf"): 3,
        "inf": 4,
        float("-inf"): 5,
        "-inf": 6,
        1.5: 7,
    }
    assert to_json(value) == {
        "NaN": 1,
        "nan": 2,
        "Infinity": 3,
        "inf": 4,
        "-Infinity": 5,
        "-inf": 6,
        "1.5": 7,
    }
    assert json.loads(json.dumps(to_json(value))) == json.loads(json.dumps(value))
