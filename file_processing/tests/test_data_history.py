"""What a data file says about how its data was processed
(`channel.info["processing"]`), as an inspection keeps it."""

import json

import numpy as np
import pytest
from topobank_file_processing import data_history


class _Channel:
    def __init__(self, info):
        self.info = info


def test_absent_processing_is_unknown():
    assert data_history.processing_fields(_Channel({})) == {
        "detected_data_history": None,
        "data_processing_steps": None,
    }


@pytest.mark.parametrize("processing", [None, "raw", ["raw"], 1])
def test_processing_of_another_shape_is_unknown(processing):
    fields = data_history.processing_fields(_Channel({"processing": processing}))
    assert fields == {"detected_data_history": None, "data_processing_steps": None}


def test_a_channel_without_info_is_unknown():
    class Broken:
        @property
        def info(self):
            raise RuntimeError("no info")

    assert data_history.processing_fields(Broken())["detected_data_history"] is None


@pytest.mark.parametrize("history", data_history.DATA_HISTORIES)
def test_known_histories(history):
    fields = data_history.processing_fields(
        _Channel({"processing": {"history": history}})
    )
    assert fields == {"detected_data_history": history, "data_processing_steps": None}


@pytest.mark.parametrize("history", ["cooked", "RAW", 1, None, ["raw"]])
def test_unknown_histories(history):
    assert data_history.normalize_data_history(history) is None


def test_steps_are_kept_in_the_contracts_shape():
    steps = [
        {
            "name": " plane fit ",
            "applied_by": "software",
            "software": "Gwyddion",
            "parameters": {
                "order": np.int64(1),
                "scale": np.float64(0.5),
                "flags": np.array([True, False]),
                "nested": {"a": [1, 2, {"b": "c"}]},
            },
            "comment": "an unknown key",
        },
        {"name": "median filter", "applied_by": "instrument", "parameters": {}},
    ]
    normalized = data_history.normalize_processing_steps(steps)
    assert normalized == [
        {
            "name": "plane fit",
            "applied_by": "software",
            "software": "Gwyddion",
            "parameters": {
                "order": 1,
                "scale": 0.5,
                "flags": [True, False],
                "nested": {"a": [1, 2]},
            },
        },
        {"name": "median filter", "applied_by": "instrument"},
    ]
    json.dumps(normalized, allow_nan=False)


def test_malformed_steps_are_dropped():
    steps = [
        None,
        "plane fit",
        {"applied_by": "software"},
        {"name": ""},
        {"name": 3},
        {
            "name": "filter",
            "applied_by": "a cat",
            "software": ["x"],
            "parameters": {"nan": float("nan"), "inf": float("inf"), 1: 2,
                           "obj": object()},
        },
    ]
    assert data_history.normalize_processing_steps(steps) == [
        {"name": "filter", "parameters": {"nan": None, "inf": None}}
    ]


def test_parameters_are_converted_as_json_values():
    """NumPy numbers, also those that are not finite, and bytes become what
    JSON holds; a number that is not finite becomes None."""
    steps = [{"name": "filter", "parameters": {
        "order": np.int64(2), "cutoff": np.float32("nan"), "unit": b"\xc2\xb5m",
        "weights": np.array([1.5, np.inf]),
    }}]
    normalized = data_history.normalize_processing_steps(steps)
    assert normalized == [{"name": "filter", "parameters": {
        "order": 2, "cutoff": None, "unit": "\u00b5m", "weights": [1.5, None],
    }}]
    json.dumps(normalized, allow_nan=False)


@pytest.mark.parametrize(
    "applied_by",
    [np.array(["instrument", "software"]), np.array("instrument"), ["instrument"], 1],
)
def test_applied_by_that_is_no_text_is_dropped(applied_by):
    """Not compared to the choices: an array would raise doing so."""
    steps = [{"name": "filter", "applied_by": applied_by}]
    assert data_history.normalize_processing_steps(steps) == [{"name": "filter"}]


def test_applied_by_that_is_no_text_does_not_fail_the_channel():
    channel = _Channel(
        {"processing": {"history": "raw", "steps": [
            {"name": "filter", "applied_by": np.array(["instrument", "software"])}
        ]}}
    )
    assert data_history.processing_fields(channel) == {
        "detected_data_history": "raw",
        "data_processing_steps": [{"name": "filter"}],
    }


@pytest.mark.parametrize("steps", [None, "plane fit", {"name": "x"}, 3])
def test_steps_that_are_no_list_are_unknown(steps):
    assert data_history.normalize_processing_steps(steps) is None


def test_steps_are_bounded_in_size():
    steps = [
        {"name": "x" * 1000, "parameters": {f"p{i}": "y" * 1000 for i in range(100)}}
        for _ in range(1000)
    ]
    normalized = data_history.normalize_processing_steps(steps)
    assert 0 < len(normalized) <= data_history.MAX_STEPS
    assert len(normalized[0]["name"]) == data_history.MAX_TEXT_LENGTH
    assert len(normalized[0]["parameters"]) == data_history.MAX_PARAMETERS
    assert len(json.dumps(normalized)) <= data_history.MAX_STEPS_SIZE


def test_steps_are_bounded_in_size_with_their_separators():
    """Steps that fit counting one character between two of them, but not
    counting the two `json.dumps` puts there."""
    count = data_history.MAX_STEPS
    # The shortest step whose `count` copies, with separators, are too large
    length = (data_history.MAX_STEPS_SIZE - len("[]") - (count - 1) * len(", ")) // count + 1
    assert len("[]") + count * (length + 1) <= data_history.MAX_STEPS_SIZE
    step = {"name": "s", "parameters": {}}
    for i in range(count):
        missing = length - len(json.dumps(step))
        if missing <= 0:
            break
        key = f"p{i}"
        step["parameters"][key] = ""
        value = max(0, min(data_history.MAX_TEXT_LENGTH, length - len(json.dumps(step))))
        step["parameters"][key] = "y" * value
    assert len(json.dumps(step)) == length
    normalized = data_history.normalize_processing_steps([step] * count)
    assert normalized == [step] * (count - 1)
    assert len(json.dumps(normalized)) <= data_history.MAX_STEPS_SIZE


class _ArrayLike:
    """An array-like as a reader might hand it over: converted by `tolist`."""

    def __init__(self, items):
        self.items = items

    def tolist(self):
        return list(self.items)


class _Unconvertible:
    def tolist(self):
        raise RuntimeError("cannot be converted")


@pytest.mark.parametrize(
    "values", [list, tuple, _ArrayLike], ids=["list", "tuple", "array-like"]
)
def test_an_item_beyond_the_bound_is_never_converted(values):
    """Only the items kept are converted: one beyond `MAX_PARAMETERS` that
    cannot be does not drop those before it."""
    items = [1] * data_history.MAX_PARAMETERS + [_Unconvertible()]
    steps = [{"name": "filter", "parameters": {"values": values(items)}}]
    assert data_history.normalize_processing_steps(steps) == [
        {"name": "filter",
         "parameters": {"values": [1] * data_history.MAX_PARAMETERS}}
    ]


def test_an_item_that_cannot_be_converted_is_dropped_alone():
    steps = [{"name": "filter", "parameters": {
        "values": _ArrayLike([1, _Unconvertible(), 2]),
        "set": {_Unconvertible()},
    }}]
    assert data_history.normalize_processing_steps(steps) == [
        {"name": "filter", "parameters": {"values": [1, 2], "set": []}}
    ]


def test_a_large_array_is_cut_before_it_is_converted():
    array = np.arange(10**6, dtype=np.longdouble).reshape(1000, 1000)
    steps = [{"name": "filter", "parameters": {"array": array}}]
    normalized = data_history.normalize_processing_steps(steps)
    values = normalized[0]["parameters"]["array"]
    assert len(values) == data_history.MAX_PARAMETERS
    assert values[1] == [float(i) for i in range(1000, 1000 + data_history.MAX_PARAMETERS)]


class _CountingArray:
    """An array of `shape` that counts the items it hands out, and fails
    `tolist`, which would convert all of them."""

    def __init__(self, shape, counter):
        self.shape = shape
        self.counter = counter

    @property
    def ndim(self):
        return len(self.shape)

    def __len__(self):
        return self.shape[0]

    def __getitem__(self, index):
        if self.ndim == 1:
            self.counter.append(index)
            return 1.5
        return _CountingArray(self.shape[1:], self.counter)

    def tolist(self):
        raise AssertionError("converted whole")


def test_the_inner_axes_of_an_array_are_bounded_too():
    counter = []
    steps = [{"name": "filter", "parameters": {"array": _CountingArray((1, 10**6), counter)}}]
    normalized = data_history.normalize_processing_steps(steps)
    assert normalized[0]["parameters"]["array"] == [[1.5] * data_history.MAX_PARAMETERS]
    assert len(counter) == data_history.MAX_PARAMETERS


def test_an_array_beyond_the_depth_is_dropped_unconverted():
    counter = []
    # Parameters at depth 1: rows at 2, items at 3, and their items beyond
    steps = [{"name": "filter", "parameters": {"array": _CountingArray((2, 2, 2), counter)}}]
    normalized = data_history.normalize_processing_steps(steps)
    assert normalized[0]["parameters"]["array"] == [[], []]
    assert counter == []


def test_a_wide_numpy_array_is_bounded_in_both_axes():
    array = np.arange(10**6, dtype=np.longdouble).reshape(1, 10**6)
    steps = [{"name": "filter", "parameters": {"array": array}}]
    values = data_history.normalize_processing_steps(steps)[0]["parameters"]["array"]
    assert values == [[float(i) for i in range(data_history.MAX_PARAMETERS)]]


@pytest.mark.filterwarnings("ignore::PendingDeprecationWarning")
def test_a_matrix_keeps_its_numbers():
    """A row of a `numpy.matrix` is a matrix of two dimensions again: it is
    taken apart as the array it views, so its numbers are reached."""
    steps = [{"name": "filter", "parameters": {"matrix": np.matrix([[1, 2], [3, 4]])}}]
    normalized = data_history.normalize_processing_steps(steps)
    assert normalized[0]["parameters"]["matrix"] == [[1, 2], [3, 4]]


class _RecordingArrayLike:
    """An array-like without `ndim` that records being converted."""

    def __init__(self, calls):
        self.calls = calls

    def tolist(self):
        self.calls.append(True)
        return list(range(10))


def test_an_array_like_beyond_the_depth_is_dropped_unconverted():
    calls = []
    # Parameters at depth 1: the outer list at 1, the inner at 2, its items at 3
    steps = [{"name": "filter", "parameters": {"nested": [[_RecordingArrayLike(calls)]]}}]
    normalized = data_history.normalize_processing_steps(steps)
    assert normalized[0]["parameters"]["nested"] == [[]]
    assert calls == []
