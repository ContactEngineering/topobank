# `ExtendedJSONEncoder` moved to `topobank_file_processing.json_values`. This
# module is kept for plugins that still import from it; remove once none does.
import warnings

import numpy as np
import xarray
from topobank_file_processing.json_values import ExtendedJSONEncoder  # noqa: F401

try:
    from jaxlib._jax import ArrayImpl
except ModuleNotFoundError:
    ArrayImpl = np.ndarray


def nan_to_none(obj):
    """Deprecated: `obj` with every NaN replaced by None and arrays as lists.
    `ExtendedJSONEncoder` writes NaN as null by itself."""
    warnings.warn(
        "`nan_to_none` is deprecated: `ExtendedJSONEncoder` writes NaN as null.",
        DeprecationWarning,
        stacklevel=2,
    )
    return _nan_to_none(obj)


def none_to_nan(obj):
    """Deprecated: `obj` with every None replaced by NaN."""
    warnings.warn(
        "`none_to_nan` is deprecated and will be removed from topobank.",
        DeprecationWarning,
        stacklevel=2,
    )
    return _none_to_nan(obj)


def _nan_to_none(obj):
    if isinstance(obj, dict):
        return {k: _nan_to_none(v) for k, v in obj.items()}
    elif isinstance(obj, (list, set)):
        return [_nan_to_none(v) for v in obj]
    elif isinstance(obj, np.ma.MaskedArray):
        if obj.ndim == 0:
            return None if obj.mask else _nan_to_none(obj.item())
        return [_nan_to_none(v) for v in obj]
    elif isinstance(obj, (np.ndarray, xarray.DataArray, ArrayImpl)):
        if obj.ndim == 0:
            return _nan_to_none(obj.item())
        return [_nan_to_none(v) for v in obj]
    elif isinstance(obj, float) and np.isnan(obj):
        return None
    return obj


def _none_to_nan(obj):
    if isinstance(obj, dict):
        return {k: _none_to_nan(v) for k, v in obj.items()}
    elif isinstance(obj, (list, set)):
        return [_none_to_nan(v) for v in obj]
    elif obj is None:
        return np.nan
    return obj
