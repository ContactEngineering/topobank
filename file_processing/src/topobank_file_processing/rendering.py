"""Writers of the images derived from a measurement: thumbnail and deep zoom.

`write_deepzoom` is also what `topobank.manager.utils.render_deepzoom` writes
maps of other data with.
"""

import os
import tempfile

from SurfaceTopography.IO.DZI import write_dzi

from .files import PYRAMID_FILENAME
from .kinds import UnsupportedChannelError, adapter_of_data
from .schemas import GLOBAL_DETREND_MODES


def applied_detrend_mode(detrend_mode):
    """
    The trend that reading a map with `detrend_mode` removes from it as a
    whole (see `readers.read_topography`): the mode itself, and the mean
    height for the scan line modes, which align the lines and then center the
    map.
    """
    return detrend_mode if detrend_mode in GLOBAL_DETREND_MODES else "center"


def visualization_topography(st_topo, detrend_mode, visualization_detrend_mode):
    """
    Return the topography as its thumbnail and deep zoom images show it.

    The images are a visualization, not data. A tilt of the sample across the
    scan easily dwarfs its roughness and then renders as a plain color
    gradient, so a deployment can remove tilt (or curvature) from the images
    through ``TOPOBANK_VISUALIZATION_DETREND_MODE`` even when the
    measurement's own ``detrend_mode`` keeps it. A measurement that is
    already detrended at least that far is shown as it is, and so is one whose
    scan lines are aligned, which leaves no tilt across the scan. Analyses and
    the squeezed datafile are unaffected.

    Parameters
    ----------
    st_topo : SurfaceTopography.Topography or line scan
        The measurement as read with its own filters applied.
    detrend_mode : str
        The measurement's own detrend mode.
    visualization_detrend_mode : str or None
        The detrending the images get at least.

    Returns
    -------
    st_topo : SurfaceTopography.Topography or line scan
        The topography to render.
    """
    mode = visualization_detrend_mode
    if mode is None:
        return st_topo
    # The scan line modes are a correction of a measurement, not a
    # visualization
    if mode not in GLOBAL_DETREND_MODES:
        raise ValueError(
            "TOPOBANK_VISUALIZATION_DETREND_MODE must be one of "
            f"{list(GLOBAL_DETREND_MODES)} or None, not '{mode}'."
        )
    if detrend_mode not in GLOBAL_DETREND_MODES:
        if st_topo.dim == 2:
            # An aligned map is shown as it is
            return st_topo
        # A line scan is read with tilt removed instead (see
        # `readers.read_topography`), and treated like one set to that
        detrend_mode = "height"
    if GLOBAL_DETREND_MODES.index(mode) <= GLOBAL_DETREND_MODES.index(detrend_mode):
        return st_topo
    return st_topo.detrend(detrend_mode=mode)


def render_thumbnail(st_topo, width=400, height=400, cmap=None, format="jpeg"):
    """
    Make thumbnail image, as the adapter of the topography's kind renders it
    (see `kinds.MeasurementAdapter.render_thumbnail`).

    Parameters
    ----------
    st_topo : SurfaceTopography.Topography or line scan
        The topography to render.
    width : int, optional
        Maximum width of the thumbnail. (Default: 400)
    height : int, optional
        Maximum height of the thumbnail. (Default: 400)
    cmap : str or colormap, optional
        Color map for rendering the topography. (Default: None)
    format : str, optional
        Image format, as Pillow and Matplotlib name it. (Default: "jpeg")

    Returns
    -------
    image : bytes-like
        Thumbnail image.
    """
    try:
        adapter = adapter_of_data(st_topo)
    except UnsupportedChannelError:
        raise RuntimeError(
            f"Don't know how to create thumbnail for topography of dimension {st_topo.dim}."
        )
    return adapter.render_thumbnail(
        st_topo, width=width, height=height, cmap=cmap, format=format
    )


def write_deepzoom(
    data,
    save,
    physical_sizes=None,
    unit=None,
    quality=95,
    colorbar_title=None,
    cmap=None,
    storage_prefix="",
    generate_pyramid=True,
):
    """
    Make JPG Deep Zoom Image (DZI) files given data on a two-dimensional grid,
    and hand each to `save(filename, path)`.

    See `topobank.manager.utils.render_deepzoom` for the parameters; this is its
    body, without the assumption about where the files go.
    """
    with tempfile.TemporaryDirectory() as tmpdirname:
        try:
            # This is a Topography
            filenames = data.to_dzi(
                "dzi",
                root_directory=tmpdirname,
                meta_format="json",
                quality=quality,
                cmap=cmap,
            )
        except AttributeError:
            # This is likely just a numpy array
            if physical_sizes is None or unit is None:
                raise ValueError(
                    "You need to provide `physical_sizes` and `unit` when visualizing "
                    "numpy arrays."
                )
            filenames = write_dzi(
                data,
                "dzi",
                physical_sizes,
                unit,
                root_directory=tmpdirname,
                meta_format="json",
                quality=quality,
                colorbar_title=colorbar_title,
                cmap=cmap,
            )
        for filename in filenames:
            # Strip tmp directory
            save(
                os.path.join(storage_prefix, filename[len(tmpdirname) + 1:]),
                filename,
            )

        # Height pyramid for the interactive viewer, in a single file
        if generate_pyramid:
            filename = os.path.join(tmpdirname, PYRAMID_FILENAME)
            # Decide by type rather than by catching AttributeError, which
            # would hide an error raised inside the topography's writer
            if hasattr(data, "to_zarr_pyramid"):
                # This is a Topography
                data.to_zarr_pyramid(filename)
            else:
                # A numpy array; the sizes and unit were checked above. The
                # colormap is a property of the JPG pyramid, not of the heights.
                # Imported here, as it needs the `pyramid` extra.
                from SurfaceTopography.IO.ZarrPyramid import write_zarr_pyramid

                write_zarr_pyramid(
                    data,
                    filename,
                    physical_sizes,
                    unit,
                    colorbar_title=colorbar_title,
                )
            save(os.path.join(storage_prefix, PYRAMID_FILENAME), filename)
