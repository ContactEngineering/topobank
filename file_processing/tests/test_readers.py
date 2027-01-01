"""A measurement is read with its stored values for what the file lacks."""

import os

import numpy as np
import pydantic
import pytest
from numpy.testing import assert_allclose
from SurfaceTopography import NonuniformLineScan, open_topography

from topobank_file_processing.metadata import detrend_parameters
from topobank_file_processing.readers import (
    instrument_info,
    instrument_parameters_model,
    read_topography,
)

from fp_helpers import parameters


def test_stored_values_fill_in_what_the_file_lacks(tmp_path):
    fn = os.path.join(tmp_path, "heights.txt")
    np.savetxt(fn, np.arange(12.0).reshape(3, 4))
    params = parameters(size_x=4.0, size_y=3.0, unit="µm", height_scale=2.0)

    topography = read_topography(open_topography(fn), params, apply_filters=False)

    assert topography.physical_sizes == (4.0, 3.0)
    assert topography.unit == "µm"
    expected = open_topography(fn).topography(
        physical_sizes=(4.0, 3.0), unit="µm", height_scale_factor=2.0
    )
    assert_allclose(topography.heights(), expected.heights())


def test_the_files_own_values_win(tmp_path):
    fn = os.path.join(tmp_path, "line.nc")
    NonuniformLineScan([0.0, 0.5, 2.0], [1.0, 2.0, 0.0], unit="µm").to_netcdf(fn)
    # A nonuniform line scan takes its size from its positions
    params = parameters(size_x=7.0, size_y=None, unit="mm")

    topography = read_topography(open_topography(fn), params, apply_filters=False)

    assert_allclose(topography.positions(), [0.0, 0.5, 2.0])
    assert topography.unit == "µm"


def test_the_stored_instrument_replaces_the_files():
    """The OPDx reader used to let the file's instrument win."""
    fn = os.path.join(
        os.path.dirname(__file__), "..", "..", "topobank", "testing", "data", "opdx-3.opdx"
    )
    assert "instrument" in open_topography(fn).default_channel.info
    params = parameters(
        instrument_name="AFM",
        instrument_parameters={"tip_radius": {"value": 10, "unit": "nm"}},
    )

    topography = read_topography(open_topography(fn), params, apply_filters=False)
    assert topography.info["instrument"] == {
        "name": "AFM",
        "parameters": {"tip_radius": {"value": 10, "unit": "nm"}},
    }


#
# Instrument parameters without a value
#


def test_a_parameter_without_a_value_is_not_set():
    """The form stores the unit of a field that was left empty. Such a
    measurement could not be read: '' is no number."""
    stored = {
        "resolution": {"unit": "nm", "value": ""},
        "tip_radius": {"unit": "nm", "value": "7"},
    }

    assert instrument_info("AFM", stored) == {
        "instrument": {
            "name": "AFM",
            "parameters": {"tip_radius": {"value": 7.0, "unit": "nm"}},
        }
    }


@pytest.mark.parametrize(
    "entry",
    [
        {"unit": "nm", "value": ""},
        {"unit": "nm", "value": "   "},
        {"unit": "nm", "value": None},
        {"unit": "nm"},
        {},
        None,
        "",
    ],
)
def test_the_ways_a_parameter_has_no_value(entry):
    model = instrument_parameters_model({"resolution": entry})

    assert model.resolution is None
    assert model == instrument_parameters_model({})


def test_no_stored_parameters_are_no_parameters():
    assert instrument_parameters_model(None) == instrument_parameters_model({})


def test_a_value_of_zero_is_a_value():
    model = instrument_parameters_model({"resolution": {"unit": "nm", "value": 0}})

    assert model.resolution.value == 0


def test_a_value_that_is_no_number_is_still_refused():
    with pytest.raises(pydantic.ValidationError):
        instrument_parameters_model({"resolution": {"unit": "nm", "value": "fine"}})


def test_a_measurement_with_a_parameter_without_a_value_is_read(tmp_path):
    fn = os.path.join(tmp_path, "heights.txt")
    np.savetxt(fn, np.arange(12.0).reshape(3, 4))
    params = parameters(
        size_x=4.0,
        size_y=3.0,
        unit="µm",
        instrument_name="AFM",
        instrument_parameters={
            "resolution": {"unit": "nm", "value": ""},
            "tip_radius": {"unit": "nm", "value": "7"},
        },
    )

    topography = read_topography(open_topography(fn), params, apply_filters=False)

    assert topography.info["instrument"] == {
        "name": "AFM",
        "parameters": {"tip_radius": {"value": 7.0, "unit": "nm"}},
    }


#
# Scan line detrend modes
#


def _striped(tmp_path, mask=False):
    """A map whose scan lines along x are offset from each other and tilted
    each in its own way, on top of a little roughness."""
    from SurfaceTopography import Topography

    rng = np.random.default_rng(7)
    nx, ny = 16, 12
    x = np.arange(nx) / nx
    offsets = rng.normal(scale=10.0, size=ny)
    tilts = rng.normal(scale=5.0, size=ny)
    heights = offsets[None, :] + tilts[None, :] * x[:, None]
    heights += rng.normal(scale=0.01, size=(nx, ny))
    if mask:
        heights[3:5, 4:6] = np.nan
    fn = os.path.join(tmp_path, "striped.nc")
    Topography(heights, (1.0, 1.0), unit="nm").to_netcdf(fn)
    return fn


def test_a_global_detrend_mode_leaves_the_scan_lines_alone(tmp_path):
    fn = _striped(tmp_path)

    topography = read_topography(open_topography(fn), parameters(detrend_mode="height"))

    expected = open_topography(fn).topography().detrend("height")
    assert_allclose(topography.heights(), expected.heights())
    # The offsets between the lines are still there
    assert topography.heights().std() > 1


def test_scan_lines_are_aligned_then_centered(tmp_path):
    fn = _striped(tmp_path)

    topography = read_topography(
        open_topography(fn), parameters(detrend_mode="scan-line-x")
    )

    assert topography.detrend_mode == "center"
    aligned = topography.parent_topography
    assert (aligned.direction, aligned.mode, aligned.degree) == ("x", "median", 1)
    expected = (
        open_topography(fn).topography().scan_line_align("x", degree=1).detrend("center")
    )
    assert_allclose(topography.heights(), expected.heights())
    # Offset and tilt of every line are gone, the roughness is left
    assert topography.heights().std() < 0.05
    # Nothing was fitted to the whole map
    assert detrend_parameters(topography) == {}


def test_scan_lines_along_y(tmp_path):
    fn = _striped(tmp_path)

    topography = read_topography(
        open_topography(fn), parameters(detrend_mode="scan-line-y")
    )

    assert topography.parent_topography.direction == "y"
    # Lines along y cut across the stripes, which therefore stay
    assert topography.heights().std() > 1


def test_scan_lines_are_aligned_before_undefined_data_is_filled(tmp_path):
    fn = _striped(tmp_path, mask=True)
    params = parameters(detrend_mode="scan-line-x", fill_undefined_data_mode="harmonic")

    topography = read_topography(open_topography(fn), params)

    assert topography.detrend_mode == "center"
    filled = topography.parent_topography
    assert not filled.has_undefined_data
    aligned = filled.parent_topography
    assert aligned.direction == "x"
    assert aligned.has_undefined_data
    # The gap is filled from aligned neighbours: no stripes carried into it
    assert not np.ma.is_masked(topography.heights())
    assert topography.heights().std() < 0.05


def test_scan_lines_are_not_aligned_without_filters(tmp_path):
    fn = _striped(tmp_path)

    topography = read_topography(
        open_topography(fn), parameters(detrend_mode="scan-line-x"), apply_filters=False
    )

    assert_allclose(topography.heights(), open_topography(fn).topography().heights())


def test_a_line_scan_with_a_scan_line_mode_is_detrended_for_tilt(tmp_path):
    fn = os.path.join(tmp_path, "line.txt")
    np.savetxt(fn, np.array([[0.0, 1.0], [1.0, 3.0], [2.0, 2.0], [3.0, 5.0]]))
    sizes = dict(size_x=None, size_y=None)

    topography = read_topography(
        open_topography(fn), parameters(detrend_mode="scan-line-x", **sizes)
    )
    tilted = read_topography(open_topography(fn), parameters(detrend_mode="height", **sizes))

    assert topography.dim == 1
    assert topography.detrend_mode == "height"
    assert_allclose(topography.heights(), tilted.heights())


def test_a_reader_before_the_scan_line_modes_refuses_them(tmp_path):
    """Its parameters took any detrend mode, which it handed to
    SurfaceTopography's `detrend`: reading fails rather than detrend otherwise."""
    import pytest

    topography = open_topography(_striped(tmp_path)).topography()
    with pytest.raises(ValueError, match="Unsupported detrend mode"):
        topography.detrend(detrend_mode="scan-line-x").heights()
