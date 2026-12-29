import datetime
import decimal
import enum
import json
import uuid

import numpy as np
import pytest
import xarray
from pydantic import BaseModel

try:
    import jax.numpy as jnp
except ModuleNotFoundError:
    jnp = np

from topobank_file_processing.json_values import ExtendedJSONEncoder


class SampleModel(BaseModel):
    name: str
    value: int


class NestedModel(BaseModel):
    inner: SampleModel
    items: list[int]


def test_json_encoder():
    d = {
        "a": 1,
        "b": np.int64(2),
        "c": np.array([1, 2, 3], dtype=np.int64),
        "d": [1, 2, 4],
        "e": np.nan,
        "f": np.array([5, 6, np.nan]),
        "g": set([3, 4, 4]),
        "h": jnp.array([11, 12, 13], dtype=np.int64),
        "i": jnp.array([11, np.nan, 13]),
        "j": jnp.array([np.nan, np.nan, np.nan]),
        "k": np.ma.masked_invalid(np.array([14, np.nan, 15], dtype=np.float64)),
        "l": xarray.DataArray(data=[16, 17, np.nan], dims=["x"]),
    }

    s = json.dumps(d, cls=ExtendedJSONEncoder)

    assert s == (
        '{"a": 1, "b": 2, "c": [1, 2, 3], "d": [1, 2, 4], "e": null, '
        '"f": [5.0, 6.0, null], "g": [3, 4], "h": [11, 12, 13], '
        '"i": [11.0, null, 13.0], "j": [null, null, null], "k": [14.0, null, 15.0], '
        '"l": [16.0, 17.0, null]}'
    )


def test_used_json_encoder_with_nan():
    data = {"x": np.array([np.nan, np.nan])}
    encoded_data = json.dumps(data, cls=ExtendedJSONEncoder)
    assert "null" in encoded_data


def test_json_encoder_pydantic_model():
    """Test that Pydantic models are serialized via model_dump()."""
    model = SampleModel(name="test", value=42)
    result = json.dumps(model, cls=ExtendedJSONEncoder)
    assert result == '{"name": "test", "value": 42}'


def test_json_encoder_nested_pydantic_model():
    """Test that nested Pydantic models are serialized correctly."""
    model = NestedModel(inner=SampleModel(name="inner", value=1), items=[1, 2, 3])
    result = json.dumps(model, cls=ExtendedJSONEncoder)
    assert result == '{"inner": {"name": "inner", "value": 1}, "items": [1, 2, 3]}'


def test_json_encoder_pydantic_model_in_list():
    """Test that Pydantic models inside lists are serialized."""
    models = [SampleModel(name="a", value=1), SampleModel(name="b", value=2)]
    result = json.dumps(models, cls=ExtendedJSONEncoder)
    assert result == '[{"name": "a", "value": 1}, {"name": "b", "value": 2}]'


def test_json_encoder_pydantic_model_in_dict():
    """Test that Pydantic models inside dicts are serialized."""
    data = {"model": SampleModel(name="test", value=42), "other": "value"}
    result = json.dumps(data, cls=ExtendedJSONEncoder)
    assert result == '{"model": {"name": "test", "value": 42}, "other": "value"}'


@pytest.mark.parametrize(
    "value",
    [
        float("inf"),
        float("-inf"),
        np.float32("nan"),
        np.float64("inf"),
        np.longdouble("nan"),
        np.array([np.inf]),
        np.ma.masked_invalid(np.array([np.inf])),
    ],
)
def test_numbers_that_are_not_finite_become_null(value):
    """Not `NaN` or `Infinity`, which are no JSON (a JSONB column refuses them,
    as does `JSON.parse`)."""
    encoded = json.dumps({"x": value}, cls=ExtendedJSONEncoder)
    assert json.loads(encoded) == {"x": None if np.ndim(value) == 0 else [None]}
    json.dumps(json.loads(encoded), allow_nan=False)


def test_extended_precision_and_complex_numbers_are_encoded():
    encoded = json.dumps(
        {"l": np.longdouble(1.5), "c": np.complex128(1 + 2j), "f": np.float32(2)},
        cls=ExtendedJSONEncoder,
    )
    assert json.loads(encoded) == {"l": 1.5, "c": [1.0, 2.0], "f": 2.0}


def test_json_dump_converts_like_json_dumps(tmp_path):
    path = tmp_path / "data.json"
    with open(path, "w") as fobj:
        json.dump({"x": np.array([1.0, np.nan])}, fobj, cls=ExtendedJSONEncoder)
    assert json.loads(path.read_text()) == {"x": [1.0, None]}


def test_identifiers_decimals_durations_and_dates_are_encoded():
    value = {
        "uuid": uuid.UUID("12345678-1234-5678-1234-567812345678"),
        "decimal": decimal.Decimal("1.10"),
        "duration": datetime.timedelta(seconds=90),
        "date": datetime.date(2026, 12, 20),
    }
    assert json.loads(json.dumps(value, cls=ExtendedJSONEncoder)) == {
        "uuid": "12345678-1234-5678-1234-567812345678",
        "decimal": "1.10",
        "duration": "PT1M30S",
        "date": "2026-12-20",
    }


def test_an_unknown_object_is_refused():
    with pytest.raises(TypeError):
        json.dumps({"x": object()}, cls=ExtendedJSONEncoder)


def test_keys_that_are_not_text_do_not_collide():
    value = {True: 1, "True": 2, None: 3, "None": 4}
    assert json.loads(json.dumps(value, cls=ExtendedJSONEncoder)) == {
        "true": 1,
        "True": 2,
        "null": 3,
        "None": 4,
    }


def test_keys_that_are_not_finite_do_not_collide():
    value = {float("inf"): 1, "inf": 2, float("nan"): 3, "nan": 4, float("-inf"): 5}
    assert json.loads(json.dumps(value, cls=ExtendedJSONEncoder)) == {
        "Infinity": 1,
        "inf": 2,
        "NaN": 3,
        "nan": 4,
        "-Infinity": 5,
    }


def test_an_array_holding_another_object_is_encoded():
    assert json.dumps(xarray.DataArray(None), cls=ExtendedJSONEncoder) == "null"


def test_a_default_callback_is_used():
    encoded = json.dumps(
        {"x": object()}, cls=ExtendedJSONEncoder, default=lambda _: "custom"
    )
    assert json.loads(encoded) == {"x": "custom"}


def test_a_subclass_default_is_used():
    class Encoder(ExtendedJSONEncoder):
        def default(self, obj):
            return "subclass"

    assert json.loads(json.dumps({"x": object()}, cls=Encoder)) == {"x": "subclass"}


def test_keys_json_has_no_text_for_are_refused_or_skipped():
    value = {"a": {(1, 2): 1, "(1, 2)": 2}}
    with pytest.raises(TypeError, match="keys must be"):
        json.dumps(value, cls=ExtendedJSONEncoder)
    encoded = json.dumps(value, cls=ExtendedJSONEncoder, skipkeys=True)
    assert json.loads(encoded) == {"a": {"(1, 2)": 2}}


def test_keys_are_written_as_json_dumps_writes_them():
    class Text(str, enum.Enum):
        A = "a"

    class Number(enum.IntEnum):
        ONE = 1

    value = {Text.A: 1, Number.ONE: 2, 1.5: 3, True: 4, None: 5}
    assert json.dumps(value, cls=ExtendedJSONEncoder) == json.dumps(value)


def test_numpy_numbers_are_keys():
    value = {np.int64(1): 1, np.float32(0.5): 2}
    assert json.loads(json.dumps(value, cls=ExtendedJSONEncoder)) == {"1": 1, "0.5": 2}
