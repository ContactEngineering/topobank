"""The scan line detrend modes (#74, #969): `detrend_mode` "scan-line-x" or
"scan-line-y" aligns the scan lines of a map, then fills in undefined data and
subtracts the mean height (`topobank_file_processing.readers.read_topography`)."""

import numpy as np
import pytest
from numpy.testing import assert_allclose
from SurfaceTopography.Uniform.ScanLineAlignment import ScanLineAlignedTopography

from topobank.manager.models import Topography
from topobank.testing.factories import Topography1DFactory, Topography2DFactory


def _fresh(topo):
    return Topography.objects.get(pk=topo.pk)


def _alignment(st_topo):
    while st_topo is not None:
        if isinstance(st_topo, ScanLineAlignedTopography):
            return st_topo
        st_topo = getattr(st_topo, "parent_topography", None)
    return None


def test_the_scan_line_modes_are_choices_for_maps_only():
    modes = [mode for mode, _ in Topography.DETREND_MODE_CHOICES]
    assert modes == ["center", "height", "curvature", "scan-line-x", "scan-line-y"]
    assert Topography.MAP_ONLY_DETREND_MODES == ("scan-line-x", "scan-line-y")


@pytest.mark.django_db
def test_choosing_a_scan_line_mode_reprocesses_the_measurement():
    topo = Topography2DFactory(size_x=1, size_y=1)
    unaligned = _fresh(topo).read(allow_squeezed=False).heights()
    assert _alignment(_fresh(topo).read(allow_squeezed=False)) is None

    version = _fresh(topo).data_version
    edited = _fresh(topo)
    edited.detrend_mode = "scan-line-x"
    edited.save()

    stored = _fresh(topo)
    assert stored.data_version == version + 1
    assert not stored.squeezed_datafile_is_current()

    stored.refresh_cache()
    stored = _fresh(topo)
    assert stored.squeezed_datafile_is_current()
    # No trend was fitted to the whole map
    assert stored.detrend_parameters == {}

    raw = stored.read(allow_squeezed=False)
    aligned = _alignment(raw)
    assert (aligned.direction, aligned.mode, aligned.degree) == ("x", "median", 1)
    # The data file is a step across x: every scan line along x is flat, and
    # aligning them levels the step
    assert np.ptp(unaligned) > 1
    assert_allclose(raw.heights(), 0, atol=1e-12)
    # The squeezed datafile holds the aligned data
    assert_allclose(stored.read().heights(), raw.heights())


@pytest.mark.django_db
def test_a_line_scan_with_a_scan_line_mode_is_detrended_for_tilt():
    tilted = Topography1DFactory(detrend_mode="height")
    topo = Topography1DFactory(detrend_mode="scan-line-x")

    st_topo = _fresh(topo).read(allow_squeezed=False)
    assert st_topo.dim == 1
    assert _alignment(st_topo) is None
    assert st_topo.detrend_mode == "height"
    assert_allclose(_fresh(topo).read().heights(), _fresh(tilted).read().heights())
