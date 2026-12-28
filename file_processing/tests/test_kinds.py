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


def _full_size_thumbnail(st_topo, width=400, height=400):
    """The thumbnail as it was rendered before: every point of the map is
    colored, and the image of the colors is shrunk."""
    import matplotlib
    import PIL.Image

    heights = st_topo.heights()
    mx, mn = heights.max(), heights.min()
    heights = (heights - mn) / (mx - mn)
    cmap = matplotlib.colormaps[matplotlib.rcParams["image.cmap"]]
    colors = (cmap(heights.T) * 255).astype(np.uint8)
    return np.asarray(PIL.Image.fromarray(colors[:, :, :3]).resize((width, height)))


def _thumbnail(st_topo):
    import PIL.Image

    image = kinds.get_adapter("topography-map").render_thumbnail(st_topo, format="png")
    return np.asarray(PIL.Image.open(image))


def _rough_map(nx, ny, seed=1):
    rng = np.random.default_rng(seed)
    return np.cumsum(np.cumsum(rng.standard_normal((nx, ny)), axis=0), axis=1)


@pytest.mark.parametrize("shape", [(8, 8), (300, 500), (790, 1500)])
def test_the_thumbnail_of_a_small_map_colors_every_point(shape):
    """A map of less than four times the size of the thumbnail is not
    averaged: the image is what it was."""
    st_topo = Topography(_rough_map(*shape), (1.0, 1.0 * shape[1] / shape[0]))
    width = 400 * shape[0] // max(shape)
    height = 400 * shape[1] // max(shape)
    np.testing.assert_array_equal(
        _thumbnail(st_topo), _full_size_thumbnail(st_topo, width, height)
    )


@pytest.mark.parametrize("masked", [False, True])
def test_the_thumbnail_of_a_large_map_is_the_same_picture(masked):
    """A large map is averaged in blocks before it is colored. The image
    differs from coloring every point only by what averaging heights instead
    of colors does."""
    heights = _rough_map(2400, 1900)
    if masked:
        heights = np.ma.masked_array(heights, mask=np.zeros(heights.shape, dtype=bool))
        heights.mask[300:330, 1200:1260] = True
    st_topo = Topography(heights, (2.4, 1.9))
    image = _thumbnail(st_topo).astype(int)
    reference = _full_size_thumbnail(st_topo, 400, 316).astype(int)
    assert image.shape == reference.shape == (316, 400, 3)
    assert np.abs(image - reference).mean() < 2


def test_the_thumbnail_of_a_large_map_takes_little_memory():
    """Coloring every point took seven times the memory of the heights."""
    import tracemalloc

    st_topo = Topography(_rough_map(4000, 4000), (1.0, 1.0))
    nbytes = st_topo.heights().nbytes
    tracemalloc.start()
    kinds.get_adapter("topography-map").render_thumbnail(st_topo, format="png")
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert peak < 0.5 * nbytes, f"peak of {peak / nbytes:.1f} times the heights"


@pytest.mark.parametrize("shape", [(10, 7), (33, 17), (16, 16), (5, 40)])
@pytest.mark.parametrize("masked", [False, True])
def test_block_means(shape, masked):
    rng = np.random.default_rng(3)
    heights = rng.standard_normal(shape)
    if masked:
        heights = np.ma.masked_array(heights, mask=rng.random(shape) < 0.3)
        # A block without a defined point
        heights.mask[:4, :4] = True
    means, mx, mn = kinds._block_means(heights, 4, 4)
    fx, fy = max(1, shape[0] // 4), max(1, shape[1] // 4)
    assert means.shape == (-(-shape[0] // fx), -(-shape[1] // fy))
    for i in range(means.shape[0]):
        for j in range(means.shape[1]):
            block = heights[i * fx:(i + 1) * fx, j * fy:(j + 1) * fy]
            if masked and np.ma.getmaskarray(block).all():
                assert np.ma.getmaskarray(means)[i, j]
            else:
                np.testing.assert_allclose(means[i, j], block.mean())
    assert mx == heights.max() and mn == heights.min()
    assert np.ma.isMaskedArray(means) == masked


def test_block_means_of_a_map_without_a_defined_point():
    heights = np.ma.masked_all((40, 40))
    means, mx, mn = kinds._block_means(heights, 4, 4)
    assert np.ma.getmaskarray(means).all()
    assert mx is np.ma.masked and mn is np.ma.masked
    image = kinds.get_adapter("topography-map").render_thumbnail(
        Topography(np.ma.masked_all((1700, 1700)), (1, 1)), format="png"
    )
    assert image.getvalue().startswith(b"\x89PNG")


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
