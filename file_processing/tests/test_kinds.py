"""The measurement adapters (`topobank_file_processing.kinds`)."""

import types

import numpy as np
import pytest
from SurfaceTopography import NonuniformLineScan, Topography, UniformLineScan

from topobank_file_processing import kinds


def _channel(dim, unit="um", is_uniform=True):
    return types.SimpleNamespace(
        name="channel", dim=dim, unit=unit, is_uniform=is_uniform
    )


@pytest.mark.parametrize(
    "channel, kind",
    [
        (_channel(2), "topography-map"),
        (_channel(1), "uniform-line-scan"),
        (_channel(1, is_uniform=False), "nonuniform-line-scan"),
    ],
)
def test_each_height_channel_is_claimed_by_one_kind(channel, kind):
    assert kinds.infer_kind(channel) == kind
    claiming = [
        name
        for name, adapter in kinds.get_adapters().items()
        if adapter.claims_channel(channel)
    ]
    assert claiming == [kind]


def test_data_other_than_heights_is_claimed_by_no_kind():
    with pytest.raises(kinds.UnsupportedChannelError):
        kinds.infer_kind(_channel(2, unit=("um", "nN")))


def test_an_unknown_kind_is_reported_as_such():
    with pytest.raises(kinds.UnknownMeasurementKindError, match="not be installed"):
        kinds.get_adapter("xps-spectrum")


def test_a_kind_cannot_be_registered_twice():
    class Other(kinds.TopographyMapAdapter):
        class Meta:
            name = "topography-map"

    with pytest.raises(kinds.AlreadyRegisteredError):
        kinds.register_adapter(Other)


def test_a_plugin_can_register_a_kind_of_its_own():
    @kinds.register_adapter
    class Spectrum(kinds.MeasurementAdapter):
        class Meta:
            name = "test-spectrum"

        @classmethod
        def claims_channel(cls, channel):
            return channel.dim == 0

        def read(self, reader, params, apply_filters=True, with_instrument_info=True):
            return None

    try:
        assert kinds.infer_kind(_channel(0)) == "test-spectrum"
        adapter = kinds.get_adapter("test-spectrum")
        assert not adapter.has_deepzoom and not adapter.has_canonical_file
    finally:
        kinds.unregister_adapter("test-spectrum")


def test_only_a_map_has_deep_zoom_images():
    assert [
        name for name, adapter in kinds.get_adapters().items() if adapter.has_deepzoom
    ] == ["topography-map"]


def test_the_kind_of_data_read_without_one():
    assert kinds.adapter_of_data(Topography(np.zeros((4, 4)), (1, 1))).Meta.name == (
        "topography-map"
    )
    assert kinds.adapter_of_data(UniformLineScan(np.zeros(4), 1)).Meta.name == (
        "uniform-line-scan"
    )
    assert kinds.adapter_of_data(
        NonuniformLineScan(np.arange(4.0), np.zeros(4))
    ).Meta.name == ("nonuniform-line-scan")


def test_a_flat_map_has_a_thumbnail():
    """Normalizing the heights of a flat map would divide by zero."""
    image = kinds.get_adapter("topography-map").render_thumbnail(
        Topography(np.zeros((8, 8)), (1, 1)), format="png"
    )
    assert image.getvalue().startswith(b"\x89PNG")


def _block_means(heights, fx, fy):
    mx, my = heights.shape[0] // fx, heights.shape[1] // fy
    blocks = heights[:mx * fx, :my * fy].reshape(mx, fx, my, fy)
    return blocks.mean(axis=(1, 3))


@pytest.mark.parametrize("block_size", [2**20, 60, 7])
def test_shrinking_averages_over_blocks(block_size, monkeypatch):
    """The blocks are the largest that leave at least the size asked for
    along each axis, and the result does not depend on how many are averaged
    at a time: several rows of blocks, one row, or part of one."""
    monkeypatch.setattr(kinds, "_SHRINK_BLOCK_SIZE", block_size)
    heights = np.random.default_rng(0).standard_normal((103, 47))
    # 103 // 20 = 5 and 47 // 15 = 3
    shrunk = kinds._shrink(heights, 20, 15)
    assert shrunk.shape == (20, 15)
    assert not np.ma.isMaskedArray(shrunk)
    np.testing.assert_allclose(shrunk, _block_means(heights, 5, 3))
    # Shrunk along the one axis that has the points for it
    np.testing.assert_allclose(kinds._shrink(heights, 52, 15), _block_means(heights, 1, 3))
    np.testing.assert_allclose(kinds._shrink(heights, 20, 24), _block_means(heights, 5, 1))
    # Too small to shrink: as it is
    np.testing.assert_array_equal(kinds._shrink(heights, 52, 24), heights)


class _Windows:
    """An array that records the sizes of the windows it is asked for"""

    def __init__(self, heights):
        self.heights = heights
        self.shape = heights.shape
        self.sizes = []

    def __getitem__(self, key):
        window = self.heights[key]
        self.sizes.append(window.size)
        return window


def test_shrinking_reads_windows_of_bounded_size(monkeypatch):
    monkeypatch.setattr(kinds, "_SHRINK_BLOCK_SIZE", 2**10)
    heights = np.random.default_rng(6).standard_normal((640, 4096))
    # A map with few points along one axis and many along the other, in
    # blocks of 1 x 64: a row of blocks has 4096 values
    windows = _Windows(heights)
    np.testing.assert_allclose(kinds._shrink(windows, 400, 64), _block_means(heights, 1, 64))
    assert max(windows.sizes) <= 2**10
    # Blocks of 16 x 256, each larger than a window should be: one at a time
    windows = _Windows(heights)
    np.testing.assert_allclose(kinds._shrink(windows, 40, 16), _block_means(heights, 16, 256))
    assert max(windows.sizes) == 16 * 256


@pytest.mark.parametrize("block_size", [2**20, 20, 7])
def test_shrinking_leaves_undefined_points_out(block_size, monkeypatch):
    monkeypatch.setattr(kinds, "_SHRINK_BLOCK_SIZE", block_size)
    values = np.random.default_rng(1).standard_normal((12, 8))
    mask = np.zeros(values.shape, dtype=bool)
    mask[0, 0] = True
    mask[1, 1] = True
    # A block without a defined point
    mask[4:6, 2:4] = True
    # The values under the mask do not count
    heights = np.ma.masked_array(np.where(mask, 1e30, values), mask=mask)
    shrunk = kinds._shrink(heights, 6, 4)
    assert shrunk.shape == (6, 4)
    expected_mask = np.zeros((6, 4), dtype=bool)
    expected_mask[2, 1] = True
    np.testing.assert_array_equal(np.ma.getmaskarray(shrunk), expected_mask)
    expected = np.ma.masked_array(values, mask=mask).reshape(6, 2, 4, 2).mean(axis=(1, 3))
    np.testing.assert_allclose(shrunk.filled(0), expected.filled(0))
    assert shrunk[0, 0] == pytest.approx((values[0, 1] + values[1, 0]) / 2)

    # A mask that masks nothing is no reason for a masked result
    unmasked = np.ma.masked_array(values, mask=np.zeros(values.shape, dtype=bool))
    assert not np.ma.isMaskedArray(kinds._shrink(unmasked, 6, 4))


def test_the_thumbnail_of_a_detrended_map_does_not_hold_its_heights(monkeypatch):
    """With `heights_view` of SurfaceTopography, the detrended heights are
    evaluated a few rows at a time."""
    import tracemalloc

    if not hasattr(Topography, "heights_view"):
        pytest.skip("SurfaceTopography without heights_view")
    adapter = kinds.get_adapter("topography-map")

    def detrended(seed):
        rng = np.random.default_rng(seed)
        heights = rng.standard_normal((2048, 2048)) + np.linspace(0, 50, 2048)[:, None]
        heights = np.ma.masked_array(heights, mask=rng.random(heights.shape) < 0.01)
        return Topography(heights, (1, 1)).detrend("curvature")

    # Imports and caches of the libraries are not what is measured: they are
    # filled by rendering another map first
    adapter.render_thumbnail(detrended(5), format="png")

    # The first rendering of this map, which fits the curvature too
    topography = detrended(4)
    tracemalloc.start()
    try:
        image = adapter.render_thumbnail(topography, format="png")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < topography.heights().nbytes / 2
    image.seek(0)
    thumbnail = _decode(image)
    assert thumbnail.shape == (400, 400, 3)

    # The same picture as from all heights at once
    monkeypatch.setattr(kinds, "_heights_by_window", lambda data: data.heights())
    image = adapter.render_thumbnail(topography, format="png")
    image.seek(0)
    np.testing.assert_array_equal(thumbnail, _decode(image))


def _decode(image):
    import PIL.Image

    return np.asarray(PIL.Image.open(image).convert("RGB"), dtype=float)


def test_the_thumbnail_of_a_large_map_shows_the_same_picture():
    """Shrinking the map before coloring it gives the image that coloring all
    of its points and shrinking the colors gave."""
    import matplotlib
    import PIL.Image

    nx, ny = 1200, 800
    x = np.arange(nx)[:, None] / nx
    y = np.arange(ny)[None, :] / ny
    heights = np.sin(2 * np.pi * 2 * x) * np.cos(2 * np.pi * 3 * y) + 0.5 * x
    image = kinds.get_adapter("topography-map").render_thumbnail(
        Topography(heights, (3.0, 2.0)), format="png"
    )
    image.seek(0)
    thumbnail = _decode(image)
    # 400 wide, and as high as the sizes of the map say
    assert thumbnail.shape == (266, 400, 3)

    normalized = (heights - heights.min()) / (heights.max() - heights.min())
    cmap = matplotlib.colormaps[matplotlib.rcParams["image.cmap"]]
    colors = (cmap(normalized.T) * 255).astype(np.uint8)[:, :, :3]
    reference = np.asarray(PIL.Image.fromarray(colors).resize((400, 266)), dtype=float)
    assert np.abs(thumbnail - reference).mean() < 2


def test_the_thumbnail_of_a_large_map_needs_little_memory():
    """Not the colors of all points (32 bytes each), nor a copy of the map."""
    import tracemalloc

    heights = np.random.default_rng(2).standard_normal((2048, 2048))
    topography = Topography(heights, (1, 1))
    adapter = kinds.get_adapter("topography-map")
    # matplotlib and its colormaps are loaded
    adapter.render_thumbnail(Topography(np.zeros((8, 8)), (1, 1)), format="png")
    tracemalloc.start()
    try:
        adapter.render_thumbnail(topography, format="png")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < heights.nbytes / 2


def test_a_map_of_undefined_points_has_a_thumbnail():
    for mask in (np.ones((900, 900), dtype=bool), np.eye(900, dtype=bool)):
        heights = np.ma.masked_array(np.zeros((900, 900)), mask=mask)
        image = kinds.get_adapter("topography-map").render_thumbnail(
            Topography(heights, (1, 1)), format="png"
        )
        image.seek(0)
        assert _decode(image).shape == (400, 400, 3)


@pytest.mark.parametrize("nb_grid_pts,masked", [(800, True), (1200, False), (8, False)])
def test_a_flat_map_has_a_thumbnail_of_one_color(nb_grid_pts, masked):
    """The averages of equal values differ by rounding errors, which are not
    features of the map."""
    heights = np.full((nb_grid_pts, nb_grid_pts), 0.1)
    if masked:
        heights = np.ma.masked_array(heights, mask=np.zeros(heights.shape, dtype=bool))
        # A block with three defined points
        heights[4, 6] = np.ma.masked
        shrunk = kinds._shrink(heights, 400, 400)
        assert shrunk.max() != shrunk.min()
    image = kinds.get_adapter("topography-map").render_thumbnail(
        Topography(heights, (1, 1)), format="png"
    )
    image.seek(0)
    colors = _decode(image)
    assert (colors == colors[0, 0]).all()


def test_a_line_scan_thumbnail_is_a_plot():
    image = kinds.get_adapter("uniform-line-scan").render_thumbnail(
        UniformLineScan(np.sin(np.arange(16.0)), 1), format="png"
    )
    assert image.getvalue().startswith(b"\x89PNG")


def _loaded_after(code, modules=("matplotlib", "PIL")):
    """Modules of `modules` loaded after running `code` in a fresh interpreter."""
    import json
    import subprocess
    import sys

    script = f"import json, sys\n{code}\nprint(json.dumps([m for m in {list(modules)!r} if m in sys.modules]))"
    out = subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, text=True).stdout
    return json.loads(out.splitlines()[-1])


def test_import_does_not_load_plotting():
    # matplotlib and PIL only where a thumbnail is drawn. SurfaceTopography up
    # to 1.29.0 loads matplotlib on import itself.
    if _loaded_after("import SurfaceTopography"):
        pytest.skip("SurfaceTopography loads matplotlib on import")
    assert _loaded_after("import topobank_file_processing.kinds") == []


@pytest.mark.parametrize(
    "kind, resolution_x, resolution_y, points",
    [
        ("topography-map", 1000, 500, 500_000),
        ("uniform-line-scan", 1000, None, 1000),
        # The positions are held as well as the heights
        ("nonuniform-line-scan", 1000, None, 2000),
        # Not inspected yet
        ("topography-map", 1000, None, None),
        ("uniform-line-scan", None, None, None),
    ],
)
def test_how_many_data_points_a_measurement_holds(
    kind, resolution_x, resolution_y, points
):
    measurement = types.SimpleNamespace(
        resolution_x=resolution_x, resolution_y=resolution_y
    )
    assert kinds.get_adapter(kind).nb_data_points(measurement) == points
