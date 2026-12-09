import logging
import tempfile

import numpy as np
import pytest
import zarr
from SurfaceTopography.Support.UnitConversion import get_unit_conversion_factor
from topobank_file_processing import steps
from topobank_file_processing.files import DEEPZOOM_FILENAME, PYRAMID_FILENAME

from topobank.manager.models import Topography
from topobank.manager.utils import render_deepzoom
from topobank.testing.factories import (
    ManifestFactory,
    ManifestSetFactory,
    SurfaceFactory,
    Topography2DFactory,
)
from topobank.testing.steps import DeepZoomStep


@pytest.mark.django_db
def test_deepzoom_creation_fails(mocker):
    topo = Topography2DFactory(size_x=1, size_y=1)
    topo.refresh_cache()
    # should have a deepzoom images
    assert topo.derived_file(DEEPZOOM_FILENAME) is not None

    mocker.patch.object(DeepZoomStep, "write", side_effect=Exception("Test"))
    topo.refresh_cache()
    # should have no deepzoom images
    assert topo.derived_file(DEEPZOOM_FILENAME) is None


@pytest.mark.django_db
def test_missing_thumbnail_is_logged_but_not_fatal(mocker, caplog):
    """A failed thumbnail stays non-fatal but is surfaced via an ERROR log."""
    topo = Topography2DFactory(size_x=1, size_y=1)

    mocker.patch.object(
        steps.BUILTIN_STEPS["thumbnail"], "write", side_effect=Exception("Test")
    )

    with caplog.at_level(logging.ERROR, logger="topobank.manager"):
        topo.refresh_cache()  # must not raise

    # Generation stayed resilient: thumbnail cleared, no exception propagated.
    assert topo.thumbnail_file() is None
    # ...but the failure is now observable: both the inspection and the
    # end-of-refresh verification block log at ERROR mentioning "thumbnail".
    assert any(
        record.levelno == logging.ERROR and "thumbnail" in record.getMessage()
        for record in caplog.records
    )
    assert any(
        "missing derived files" in record.getMessage() for record in caplog.records
    )


@pytest.mark.django_db
def test_deepzoom_writes_height_pyramid():
    """The derived folder holds the JPG pyramid of the deployment's step and the
    heights in one .ozx, of the step `pyramid`"""
    topo = Topography2DFactory(size_x=1, size_y=1)
    topo.refresh_cache()
    assert topo.derived_file(DEEPZOOM_FILENAME) is not None
    names = set(topo.derived.files.values_list("filename", flat=True))
    assert "dzi.json" in names
    assert PYRAMID_FILENAME in names
    # No NetCDF tiles any more
    assert not any(name.startswith("dzi-nc") for name in names)

    st_topo = topo.read()
    manifest = topo.derived.files.get(filename=PYRAMID_FILENAME)
    with tempfile.NamedTemporaryFile(suffix=".ozx") as tmp:
        with manifest.file.open("rb") as f:
            tmp.write(f.read())
        tmp.flush()
        with zarr.storage.ZipStore(tmp.name, mode="r") as store:
            root = zarr.open_group(store, mode="r")
            array = root["0"]
            heights = array.attrs["add_offset"] + array.attrs["scale_factor"] * array[...]
            # The writer picks the unit of the heights; arrays are (y, x)
            factor = get_unit_conversion_factor(
                root.attrs["zoomdata"]["unit"], st_topo.unit
            )
            np.testing.assert_allclose(
                factor * heights.T,
                st_topo.heights(),
                atol=1e-6 * np.ptp(st_topo.heights()),
            )


@pytest.mark.django_db
def test_deepzoom_without_height_pyramid():
    topo = Topography2DFactory(size_x=1, size_y=1)
    topo.refresh_cache()
    folder = topo.derived
    folder.files.filter(filename=PYRAMID_FILENAME).delete()
    render_deepzoom(topo.read(), folder, generate_pyramid=False)
    assert not folder.exists(PYRAMID_FILENAME)


def _open_pyramid(manifest):
    """Copy a stored ``.ozx`` to a local file and return its root group and the
    heights of level 0 in the unit recorded in the file, with (x, y) axes."""
    tmp = tempfile.NamedTemporaryFile(suffix=".ozx")
    with manifest.file.open("rb") as f:
        tmp.write(f.read())
    tmp.flush()
    store = zarr.storage.ZipStore(tmp.name, mode="r")
    root = zarr.open_group(store, mode="r")
    array = root["0"]
    heights = array.attrs["add_offset"] + array.attrs["scale_factor"] * array[...]
    return tmp, store, root, heights.T


@pytest.mark.django_db
def test_deepzoom_height_pyramid_keeps_undefined_points():
    """Missing heights stay missing in the pyramid, and a pyramid is written at
    all: a failing writer would leave the deepzoom reference empty."""
    surface = SurfaceFactory()
    datafile = ManifestFactory(
        filename="10x10_undefined.txt", permissions=surface.permissions
    )
    topo = Topography(
        surface=surface,
        created_by=surface.created_by,
        permissions=surface.permissions,
        name="10x10_undefined.txt",
        datafile=datafile,
        data_source=0,
        size_x=10,
        size_y=10,
        unit="µm",
        height_scale=1,
    )
    topo.save()
    topo.refresh_cache()
    topo.refresh_from_db()
    assert topo.has_undefined_data

    assert topo.derived_file(DEEPZOOM_FILENAME) is not None
    assert topo.derived.exists(PYRAMID_FILENAME)

    expected = topo._visualization_topography(topo.read())
    expected_heights = expected.heights()
    missing = np.ma.getmaskarray(expected_heights)
    assert missing.sum() == 7

    tmp, store, root, heights = _open_pyramid(
        topo.derived.files.get(filename=PYRAMID_FILENAME)
    )
    try:
        np.testing.assert_array_equal(np.isnan(heights), missing)
        factor = get_unit_conversion_factor(root.attrs["zoomdata"]["unit"], expected.unit)
        np.testing.assert_allclose(
            factor * heights[~missing],
            expected_heights[~missing],
            atol=1e-6 * np.ptp(expected_heights.compressed()),
        )
    finally:
        store.close()
        tmp.close()


@pytest.mark.django_db
def test_deepzoom_height_pyramid_from_array():
    """An array with explicit physical sizes and unit takes the standalone
    writer's path; the pyramid holds its heights and physical metadata."""
    nx, ny = 12, 8
    sx, sy = 3.0, 2.0
    data = np.random.default_rng(0).normal(size=(nx, ny))
    folder = ManifestSetFactory()
    render_deepzoom(
        data,
        folder,
        physical_sizes=(sx, sy),
        unit="µm",
        colorbar_title="Height",
        cmap="viridis",
    )
    assert folder.exists("dzi.json")
    assert folder.exists(PYRAMID_FILENAME)

    tmp, store, root, heights = _open_pyramid(
        folder.files.get(filename=PYRAMID_FILENAME)
    )
    try:
        zoomdata = root.attrs["zoomdata"]
        assert zoomdata["unit"] == "um"
        assert zoomdata["colorbarTitle"] == "Height"
        np.testing.assert_allclose(heights, data, atol=1e-6 * np.ptp(data))
        # Pixel size of level 0, in (y, x) order
        (scale,) = [
            t["scale"]
            for t in root.attrs["ome"]["multiscales"][0]["datasets"][0][
                "coordinateTransformations"
            ]
            if t["type"] == "scale"
        ]
        np.testing.assert_allclose(scale, [sy / ny, sx / nx])
    finally:
        store.close()
        tmp.close()
