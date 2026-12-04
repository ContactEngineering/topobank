"""Metadata computed from the data of a measurement: what detrending removed,
how much of it is undefined, and its bandwidth."""

import numpy as np
from SurfaceTopography.Exceptions import UndefinedDataError
from SurfaceTopography.Support.UnitConversion import get_unit_conversion_factor

#: Curvature below which a fitted paraboloid is treated as flat. The least-squares
#: fit of a plane leaves quadratic coefficients at the level of numerical noise
#: (~1e-18 / length²), and inverting those yields radii of order 1e17 length
#: units. Scaled by the scan size, genuine curvatures sit many orders of magnitude
#: above this.
_FLAT_CURVATURE = 1e-9


def detrend_parameters(st_topo):
    """
    The trend that was subtracted from a measurement, in physical units.

    A detrended topography carries the coefficients of the polynomial it removed,
    but in units of fractional position (`x = index / nb_grid_pts`), which are not
    meaningful to report. They are converted here: slopes to the dimensionless
    ratio of height over lateral distance, curvatures to a radius in the lateral
    unit of the measurement.

    The mixed term of a fitted paraboloid is left out. It is part of the removed
    trend, but it does not describe a radius in either lateral direction, which is
    what a reader is after.

    Parameters
    ----------
    st_topo : SurfaceTopography.HeightContainer.AbstractHeightContainer
        Topography, as returned by `detrend`.

    Returns
    -------
    dict
        Keys `slope_x`, `slope_y`, `radius_x` and `radius_y`, each present only
        where the fit determines it: a detrend mode that only subtracts the mean
        yields an empty dict, a line scan has no `y` component, and a direction the
        fit found to be flat has no radius. Radii are in the lateral unit of the
        measurement.
    """
    coeffs = getattr(st_topo, "coeffs", None)
    if coeffs is None:
        # Not a detrended topography; nothing was fitted.
        return {}

    directions = ["x", "y"][: st_topo.dim]
    sizes = st_topo.physical_sizes
    parameters = {}

    # A fit on a uniform grid is parameterized in fractional position
    # (`x = index / nb_grid_pts`), so its linear coefficients have to be divided
    # by the extent of the scan; a fit on a nonuniform line scan uses the real
    # positions and is already per unit length.
    extents = sizes if st_topo.is_uniform else (1,) * len(directions)

    # coeffs[0] is the offset, followed by one linear coefficient per direction.
    # A mode that only subtracts the mean stops after the offset.
    for index, (direction, extent) in enumerate(zip(directions, extents), start=1):
        if len(coeffs) > index:
            parameters[f"slope_{direction}"] = float(coeffs[index]) / extent

    # `curvatures` returns 1/R per direction, followed by the mixed term, and
    # already accounts for the parameterization of the fit.
    curvatures = getattr(st_topo, "curvatures", ())
    for direction, size, curvature in zip(directions, sizes, curvatures):
        if abs(curvature) * size > _FLAT_CURVATURE:
            parameters[f"radius_{direction}"] = 1 / float(curvature)

    return parameters


def undefined_data_fraction(st_topo):
    """
    Fraction of the data points of a measurement that carry no value, in [0, 1].

    The number describes the data as it was *measured*, not the filtered
    instance: a topography with filling enabled reports no undefined data by
    definition (`interpolate_undefined_data_harmonic` overrides
    `has_undefined_data` to False and replaces the mask with interpolated
    values), so asking the instance itself would report zero for exactly those
    measurements where the answer matters. The mask is therefore read from the
    bottom of the pipeline, which is the node holding the data as read from the
    file.

    Parameters
    ----------
    st_topo : SurfaceTopography.HeightContainer.AbstractHeightContainer
        Topography, possibly the result of a chain of filters.

    Returns
    -------
    float or None
        The fraction of undefined data points, or None for an empty topography.
    """
    while hasattr(st_topo, "parent_topography"):
        st_topo = st_topo.parent_topography
    # Topographies without any undefined data carry a plain array rather than a
    # masked one; `getmaskarray` returns an all-False mask for those.
    mask = np.ma.getmaskarray(st_topo.heights())
    if mask.size == 0:
        return None
    return float(mask.sum()) / mask.size


def bandwidth_fields(st_topo):
    """The bandwidth and reliability cutoff of `st_topo`, in meters, by field name.

    Empty for a topography without a unit, whose fields are then left as they are.
    """
    if st_topo.unit is None:
        return {}
    bandwidth_lower, bandwidth_upper = st_topo.bandwidth()
    fac = get_unit_conversion_factor(st_topo.unit, "m")
    try:
        short_reliability_cutoff = st_topo.short_reliability_cutoff()  # float or None
    except UndefinedDataError:
        # Short reliability cutoff can only be computed on topographies without undefined data
        short_reliability_cutoff = None
    if short_reliability_cutoff is not None:
        short_reliability_cutoff *= fac
    return {
        "bandwidth_lower": fac * bandwidth_lower,
        "bandwidth_upper": fac * bandwidth_upper,
        "short_reliability_cutoff": short_reliability_cutoff,  # None is also saved
    }


#
# Derived files
#
