import numpy as np
from django.core.serializers.json import DjangoJSONEncoder
from pydantic import BaseModel
from topobank_file_processing.json_values import to_json


class ExtendedJSONEncoder(DjangoJSONEncoder):
    """JSON encoder for results, built on `json_values.to_json`: NumPy numbers
    and arrays become numbers and lists (also of masked arrays, whose masked
    entries become null), xarray and other array-likes become lists, and
    Pydantic models become what `model_dump` gives.

    A number that is not finite (NaN, an infinity) becomes null, which JSON has
    in its place: reading back gives None and cannot tell NaN from infinity.

    What none of these covers goes to Django's encoder (UUID, Decimal, lazy
    text, durations); what Django cannot encode either is refused with a
    `TypeError`, so a result never stores the mere text of an unknown object.
    """

    def iterencode(self, o, _one_shot=False):
        # `encode` (`json.dumps`) and `json.dump` both come here
        return super().iterencode(to_json(o, self._convert), _one_shot)

    def _convert(self, obj):
        if isinstance(obj, BaseModel):
            return to_json(obj.model_dump(), self._convert)
        if hasattr(obj, "__array__"):  # xarray, say
            array = np.asarray(obj)
            # An object that is its own array's only element would come back
            if not (
                array.ndim == 0 and array.dtype.kind == "O" and array.item() is obj
            ):
                return to_json(array, self._convert)
        # `self.default`, which a `default=` callback or a subclass replaces
        return to_json(self.default(obj), self._convert)
