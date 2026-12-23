"""Python values as JSON can hold them.

`to_json` turns a value into one made of what `json.dumps` writes without help
and without `allow_nan`: dicts with text keys, lists, text, finite numbers,
booleans and None. Data files and the libraries that read them hand over
NumPy scalars and arrays, NaN and infinities, dates and bytes; this is the one
place they are converted.

JSON has no word for a number that is not finite: NaN and infinities become
None. Reading the JSON back therefore gives None where there was NaN or an
infinity, and cannot tell those apart.
"""

import base64
import datetime
import json
import math
import numbers


def to_json(value, default=str):
    """`value` as JSON can hold it: arrays as lists, NumPy and other numbers as
    numbers (a number that is not finite as None, complex numbers as
    `[real, imag]`), dates as ISO strings, bytes as text if they are UTF-8 and
    as `{"base64": ...}` otherwise. Keys become text, the text `json.dumps`
    writes for them (None, True and False as "null", "true" and "false", and
    numbers that are not finite as "NaN", "Infinity" and "-Infinity", so that
    they do not collide with the keys "None", "True", "False", "nan", "inf"
    and "-inf"); tuples and sets become lists.

    `default` is called with a value that is none of these and returns what to
    put in its place: its text by default. It may raise, as a JSON encoder's
    `default` does, to refuse the value.
    """
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, dict):
        return {_key(key): to_json(item, default) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_json(item, default) for item in value]
    if isinstance(value, (datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return {"base64": base64.b64encode(bytes(value)).decode("ascii")}
    # Numbers, also NumPy's, which register with the abstract number types:
    # among them extended precision (`longdouble`, `clongdouble`), whose
    # `tolist` returns a scalar of the same type rather than a Python number
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, numbers.Complex):
        return to_json([value.real, value.imag], default)
    tolist = getattr(value, "tolist", None)  # NumPy arrays and other scalars
    if callable(tolist):
        converted = tolist()
        # A conversion to a value of the same type would never end
        if type(converted) is not type(value):
            return to_json(converted, default)
    return default(value)


def _key(key):
    """`key` as the text `json.dumps` writes for it."""
    if key is None or isinstance(key, bool):
        return json.dumps(key)
    # NumPy's floats included, even those `json.dumps` refuses as keys
    if isinstance(key, numbers.Real) and not isinstance(key, numbers.Integral):
        number = float(key)
        if not math.isfinite(number):
            return json.dumps(number)  # "NaN", "Infinity" or "-Infinity"
    return str(key)
