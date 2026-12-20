"""How the data in a data file was processed before it was uploaded, as the file
itself says (GH 998).

A reader of SurfaceTopography describes it per channel, in
`channel.info["processing"]`:

    {
        "history": "raw" | "instrument-processed" | "manually-processed" | None,
        "steps": [
            {
                "name": "plane fit",
                "applied_by": "instrument" | "software",
                "software": "Gwyddion",       # optional
                "parameters": {"order": 1},   # optional
            },
            ...
        ],
    }

The key is absent where the file says nothing about it. What comes from a file
is not trusted to have this shape: `processing_fields` keeps what does, drops
what does not, and bounds the size of what it keeps, so that it can be stored
and shown as it is.
"""

import itertools
import json
import numbers

import numpy as np

from .json_values import to_json

#: What can have been done to the data (`Topography.DATA_HISTORY_CHOICES`)
DATA_HISTORIES = ("raw", "instrument-processed", "manually-processed")

#: Who can have applied a processing step
APPLIED_BY = ("instrument", "software")

#: The most steps that are kept, the first ones the file lists
MAX_STEPS = 50

#: The most parameters of a step, and of each mapping or list within them
MAX_PARAMETERS = 32

#: How deep parameters may nest; deeper values are dropped
MAX_DEPTH = 3

#: The longest text kept: a name, a software, a parameter value or key
MAX_TEXT_LENGTH = 200

#: The most the steps may take as JSON; steps beyond are dropped
MAX_STEPS_SIZE = 32 * 1024


def _text(value):
    """`value` as text, if it is non-empty text; shortened; else None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value:
        return None
    return value[:MAX_TEXT_LENGTH]


def _json_value(value, depth=0):
    """`value` as a JSON value (as `json_values.to_json` converts it: numbers, a
    number that is not finite as None, text, mappings with text keys, lists),
    bounded in size; `_DROP` where it cannot be one.

    The bounds apply before the items of a container or an array are
    converted: only the items kept are converted, each on its own, so that
    one that cannot be does not take the others with it."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value[:MAX_TEXT_LENGTH]
    if isinstance(value, (set, frozenset)):
        value = list(itertools.islice(value, MAX_PARAMETERS))
    if isinstance(value, (dict, list, tuple)):
        if depth >= MAX_DEPTH:
            return _DROP
        if isinstance(value, dict):
            return _json_mapping(value, depth + 1)
        items = [_json_value(item, depth + 1) for item in value[:MAX_PARAMETERS]]
        return [item for item in items if item is not _DROP]
    tolist = getattr(value, "tolist", None)
    if callable(tolist) and not isinstance(value, numbers.Number):
        ndim = getattr(value, "ndim", None)
        if ndim:
            # An array: a list of its first `MAX_PARAMETERS` items along the
            # first axis, each converted on its own (rows of a matrix, say,
            # which are bounded the same way), so that no item that is not
            # kept is converted, and nothing is beyond the depth
            if depth >= MAX_DEPTH:
                return _DROP
            if isinstance(value, np.matrix):
                # A row of a matrix is a matrix of as many dimensions, which
                # would never reach its numbers; a view as an array does
                value = np.asarray(value)
            try:
                rows = [value[i] for i in range(min(len(value), MAX_PARAMETERS))]
            except Exception:
                return _DROP
            items = [_json_value(row, depth + 1) for row in rows]
            return [item for item in items if item is not _DROP]
        if ndim is None and depth >= MAX_DEPTH:
            # An array-like that does not tell its dimensions, beyond the
            # depth: not converted, as what it converts to is likely a list,
            # which would be dropped here, and possibly a large one
            return _DROP
        try:
            converted = tolist()
        except Exception:
            return _DROP
        # A conversion to a value of the same type would never end
        if type(converted) is type(value):
            return _DROP
        return _json_value(converted, depth)
    # A number (also NumPy's, of any precision), bytes, a date
    try:
        converted = to_json(value, default=_drop)
    except Exception:
        return _DROP
    if isinstance(converted, (dict, list, str)):
        # Bytes that are no text (`{"base64": ...}`), a complex number
        return _json_value(converted, depth)
    return converted


def _json_mapping(mapping, depth=0):
    result = {}
    for key, value in mapping.items():
        if len(result) >= MAX_PARAMETERS:
            break
        if not isinstance(key, str) or not key:
            continue
        value = _json_value(value, depth)
        if value is not _DROP:
            result[key[:MAX_TEXT_LENGTH]] = value
    return result


_DROP = object()


def _drop(value):
    """What stands in for a value that cannot be JSON: a mark to drop it."""
    return _DROP


def _step(entry):
    """A processing step as the contract has it, or None where `entry` is none."""
    if not isinstance(entry, dict):
        return None
    name = _text(entry.get("name"))
    if name is None:
        return None
    step = {"name": name}
    applied_by = entry.get("applied_by")
    # Text first: comparing an array, say, to text gives no truth value
    if isinstance(applied_by, str) and applied_by in APPLIED_BY:
        step["applied_by"] = applied_by
    software = _text(entry.get("software"))
    if software is not None:
        step["software"] = software
    parameters = entry.get("parameters")
    if isinstance(parameters, dict):
        parameters = _json_mapping(parameters, 1)
        if parameters:
            step["parameters"] = parameters
    return step


def normalize_data_history(value):
    """`value` if it is one of `DATA_HISTORIES`, else None (unknown)."""
    return value if isinstance(value, str) and value in DATA_HISTORIES else None


def normalize_processing_steps(steps):
    """The processing steps `steps` lists, as the contract has them: a list of
    `{"name", "applied_by", "software", "parameters"}`, each but `name`
    present only where it is valid. Entries without a name are dropped, as are
    the steps beyond `MAX_STEPS` or `MAX_STEPS_SIZE`. None (unknown) where
    `steps` is no list."""
    if not isinstance(steps, (list, tuple)):
        return None
    result = []
    size = len("[]")
    for entry in steps:
        if len(result) >= MAX_STEPS:
            break
        step = _step(entry)
        if step is None:
            continue
        # `json.dumps` separates the steps by ", "
        size += len(json.dumps(step)) + (len(", ") if result else 0)
        if size > MAX_STEPS_SIZE:
            break
        result.append(step)
    return result


def processing_fields(channel):
    """What the data file says about how the data of `channel` was processed,
    as the fields `detected_data_history` and `data_processing_steps`.

    Both are None where the file says nothing (no `processing` in the channel's
    info, or not of the contract's shape). Each is also None on its own where
    its part is missing or malformed: `data_processing_steps` is a list,
    possibly empty, only where the file gives `steps` as a list, so a file that
    names the history but lists no steps has a history and None for the steps.
    """
    try:
        processing = channel.info.get("processing")
    except Exception:
        processing = None
    if not isinstance(processing, dict):
        return {"detected_data_history": None, "data_processing_steps": None}
    return {
        "detected_data_history": normalize_data_history(processing.get("history")),
        "data_processing_steps": normalize_processing_steps(processing.get("steps")),
    }
