"""A measurement is read with its stored values for what the file lacks."""

import os

import numpy as np
from numpy.testing import assert_allclose
from SurfaceTopography import NonuniformLineScan, open_topography

from topobank_file_processing.readers import read_topography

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
