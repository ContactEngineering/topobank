"""Python values as JSON can hold them.

`to_json` turns a value into one made of what `json.dumps` writes without help
and without `allow_nan`: dicts with text keys, lists, text, finite numbers,
booleans and None. Data files and the libraries that read them hand over
NumPy scalars and arrays, NaN and infinities, dates and bytes; this is the one
place they are converted.

JSON has no word for a number that is not finite: NaN and infinities become
None. Reading the JSON back therefore gives None where there was NaN or an
infinity, and cannot tell those apart.

`ExtendedJSONEncoder` is `to_json` as an encoder class for `json.dumps` and
`json.dump`, which also takes Pydantic models and refuses unknown objects.
"""

import base64
import datetime
import decimal
import json
import math
import numbers
import uuid

import numpy as np
import pydantic

_DURATION = pydantic.TypeAdapter(datetime.timedelta)


def _key(key):
    """`key` as the text `json.dumps` writes for it; the text of `key` where
    `json.dumps` refuses it."""
    if key is None or isinstance(key, bool):
        return json.dumps(key)
    # Not `str(key)`, which for an enum of texts or integers is its name
    if isinstance(key, str):
        return str.__str__(key)
    if isinstance(key, numbers.Integral):
        return str(int(key))
    # NumPy's floats included, even those `json.dumps` refuses as keys
    if isinstance(key, numbers.Real):
        number = float(key)
        if not math.isfinite(number):
            return json.dumps(number)  # "NaN", "Infinity" or "-Infinity"
    return str(key)


def to_json(value, default=str, key=_key):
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

    `key` is called with every key and returns its text, or None to leave the
    entry out. It may raise as well.
    """
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, dict):
        return {
            text: to_json(item, default, key)
            for name, item in value.items()
            if (text := key(name)) is not None
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_json(item, default, key) for item in value]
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
        return to_json([value.real, value.imag], default, key)
    tolist = getattr(value, "tolist", None)  # NumPy arrays and other scalars
    if callable(tolist):
        converted = tolist()
        # A conversion to a value of the same type would never end
        if type(converted) is not type(value):
            return to_json(converted, default, key)
    return default(value)


class ExtendedJSONEncoder(json.JSONEncoder):
    """JSON encoder for results, built on `to_json`: NumPy numbers and arrays
    become numbers and lists (also of masked arrays, whose masked entries
    become null), xarray and other array-likes become lists, and Pydantic
    models become what `model_dump` gives.

    A number that is not finite (NaN, an infinity) becomes null, which JSON has
    in its place: reading back gives None and cannot tell NaN from infinity.

    UUIDs and decimals become text and durations ISO 8601 text. Anything else is
    refused with a `TypeError`, so a result never stores the mere text of an
    unknown object. So is a key that is not text, a number, a boolean or None,
    unless `skipkeys` is set, which leaves its entry out.
    """

    def iterencode(self, o, _one_shot=False):
        # `encode` (`json.dumps`) and `json.dump` both come here
        return super().iterencode(self._to_json(o), _one_shot)

    def default(self, obj):
        if isinstance(obj, (decimal.Decimal, uuid.UUID)):
            return str(obj)
        if isinstance(obj, datetime.timedelta):
            return _DURATION.dump_python(obj, mode="json")
        return super().default(obj)

    def _to_json(self, value):
        return to_json(value, self._convert, self._key)

    def _key(self, key):
        if key is None or isinstance(key, (str, numbers.Real)):
            return _key(key)
        if self.skipkeys:
            return None
        raise TypeError(
            f"keys must be str, int, float, bool or None, not {type(key).__name__}"
        )

    def _convert(self, obj):
        if isinstance(obj, pydantic.BaseModel):
            return self._to_json(obj.model_dump())
        if hasattr(obj, "__array__"):  # xarray, say
            array = np.asarray(obj)
            # An object that is its own array's only element would come back
            if not (
                array.ndim == 0 and array.dtype.kind == "O" and array.item() is obj
            ):
                return self._to_json(array)
        # `self.default`, which a `default=` callback or a subclass replaces
        return self._to_json(self.default(obj))
