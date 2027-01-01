"""Kinds of measurement, and the adapter that handles each.

A measurement adapter owns everything that depends on *what kind of measurement*
is being handled: which channels of a data file it can import, which fields an
inspection reads from such a channel, how the data is read, and how its derived
files are rendered (a thumbnail of a map is an image, of a line scan a plot; only a
map has deep zoom images).

Which derived files a deployment generates is a separate question, answered by the
processing steps (`steps`). A step asks the adapter of the
measurement whether it applies (`has_deepzoom`) and lets the adapter render
whatever depends on the kind.

The three built-in kinds are backed by ``SurfaceTopography`` and share
`SurfaceTopographyAdapter`. A kind for an entirely different modality subclasses
`MeasurementAdapter` and registers itself with `register_adapter`.

Like the rest of this package, this module imports neither Django nor any
model, so the processing can run outside the Django process (see
``TOPOBANK_PROCESSING_BACKEND``). Adapters therefore never see a model instance:
they work on reader channels, the in-memory data object and the
`InspectionParameters` of the measurement.

Ported from the measurement adapters of topobank's ``26_measurement_model``
branch, without that branch's JSON metadata documents: the fields stay columns of
`Topography`.
"""

import abc
import io
import logging

import numpy as np

_log = logging.getLogger(__name__)


#
# Exceptions
#


class MeasurementRegistryError(Exception):
    """Generic problem while handling measurement adapters."""


class AlreadyRegisteredError(MeasurementRegistryError):
    """A different adapter is already registered for the kind."""

    def __init__(self, name):
        self._name = name

    def __str__(self):
        return f"A measurement adapter for kind '{self._name}' is already registered."


class UnknownMeasurementKindError(MeasurementRegistryError):
    """No adapter is registered for the kind.

    What a measurement created by a plugin that is no longer installed runs into.
    """

    def __init__(self, name):
        self._name = name

    def __str__(self):
        return (
            f"No measurement adapter is registered for kind '{self._name}'. The "
            "package providing this kind of measurement may not be installed."
        )


class UnsupportedChannelError(MeasurementRegistryError):
    """No registered adapter can import the data channel."""


#
# Registry
#

_adapters = {}


def register_adapter(cls):
    """Register a measurement adapter (usable as a class decorator).

    The class is instantiated once; that singleton is what `get_adapter` returns.
    Its `Meta.name` is the kind, which is stored in `Topography.kind` and must
    therefore never be renamed once released.
    """
    kind = getattr(cls.Meta, "name", None)
    if not kind:
        raise MeasurementRegistryError(
            f"Measurement adapter '{cls.__name__}' does not declare a `Meta.name`."
        )
    if kind in _adapters:
        if type(_adapters[kind]) is cls:
            # The same class imported through two paths
            return cls
        raise AlreadyRegisteredError(kind)
    _adapters[kind] = cls()
    _log.debug("Registered measurement adapter '%s' (%s).", kind, cls.__name__)
    return cls


def unregister_adapter(kind):
    """Remove an adapter from the registry (for tests)."""
    _adapters.pop(kind, None)


def get_adapter(kind):
    """The adapter registered for `kind`."""
    try:
        return _adapters[kind]
    except KeyError:
        raise UnknownMeasurementKindError(kind)


def get_adapters():
    """All registered adapters, by kind."""
    return dict(_adapters)


def infer_kind(channel):
    """The kind of the first registered adapter that claims `channel`."""
    for kind, adapter in _adapters.items():
        if adapter.claims_channel(channel):
            return kind
    raise UnsupportedChannelError(
        f"None of the registered measurement adapters "
        f"({', '.join(_adapters) or 'none are registered'}) can import "
        f"channel '{getattr(channel, 'name', channel)}'."
    )


#
# Adapters
#


class MeasurementAdapter(abc.ABC):
    """Base class of all measurement adapters.

    Adapters hold no per-measurement state: the measurement is always passed in,
    as its `InspectionParameters` and the data object read with them.
    """

    class Meta:
        #: Registry key, stored in `Topography.kind`. Never rename.
        name = None
        #: Human-readable name
        display_name = None

    #: Whether deep zoom images can be rendered
    has_deepzoom = False
    #: Whether there is a canonical ("squeezed") representation of the data
    has_canonical_file = False
    #: Whether `read` returns a ``SurfaceTopography`` object
    yields_surface_topography = False
    #: Whether undefined data points can be filled in
    can_fill_undefined_data = False

    #: How many data points a measurement of this kind holds in memory, which
    #: the memory guard of analyses (``topobank.analysis.sizing``) predicts
    #: their memory from: the product of these columns of `Topography`, times
    #: `data_point_factor`. Declared rather than computed, so that the guard
    #: derives both its Python form (one measurement, `nb_data_points`) and
    #: its SQL form (the largest measurement of a dataset, and the learning of
    #: its coefficients from past runs) from one equation, and the two cannot
    #: disagree. None (the default): the kind is not sized, and the guard
    #: abstains for its measurements.
    data_point_fields = None
    #: See `data_point_fields`
    data_point_factor = 1

    def __str__(self):
        return self.Meta.display_name or self.Meta.name

    def nb_data_points(self, measurement):
        """How many data points `measurement` holds (see `data_point_fields`),
        read from its fields: None if the kind is not sized, or if a field is
        not known yet (the measurement has not been inspected)."""
        if not self.data_point_fields:
            return None
        points = self.data_point_factor
        for field in self.data_point_fields:
            value = getattr(measurement, field, None)
            if value is None:
                return None
            points *= value
        return points

    @classmethod
    @abc.abstractmethod
    def claims_channel(cls, channel) -> bool:
        """Whether this kind imports `channel`; never raises for one it does not."""

    def channel_fields(self, channel, params) -> dict:
        """The fields of the measurement that `channel` determines, by name.

        Called by the inspection once it has selected the channel. The default
        determines none.
        """
        return {}

    @abc.abstractmethod
    def read(self, reader, params, apply_filters=True, with_instrument_info=True):
        """The in-memory data object of the measurement `params` describe."""

    def evaluated(self, data):
        """
        The data object the processing steps are handed: `data` as read, in a
        form that costs nothing to use more than once.

        Called by the inspection once, after it has taken from `data` what
        only the data as read tells. The default hands the steps `data`
        itself.
        """
        return data

    def render_thumbnail(self, data, width=400, height=400, cmap=None, format="jpeg"):
        """The thumbnail of `data`, as an in-memory image file."""
        raise NotImplementedError(f"'{self}' measurements have no thumbnail.")

    def write_deepzoom(self, data, save) -> None:
        """Render the deep zoom images of `data`, handing each file to
        `save(filename, path)`."""
        raise NotImplementedError(f"'{self}' measurements have no deep zoom images.")

    def write_canonical_file(self, data, path) -> None:
        """Write the canonical representation of `data` to the local `path`."""
        raise NotImplementedError(f"'{self}' measurements have no canonical file.")


class SurfaceTopographyAdapter(MeasurementAdapter):
    """Common base of the height measurements, read through ``SurfaceTopography``."""

    has_canonical_file = True
    yields_surface_topography = True
    can_fill_undefined_data = True

    #: Dimension of the data, checked by `claims_channel`
    dim = None
    #: Whether the kind is uniform, nonuniform or (None) either
    is_uniform = None

    @staticmethod
    def channel_units(channel):
        """The ``(lateral_unit, data_unit)`` of a reader channel.

        A scalar unit means heights, with equal lateral and data units; a tuple
        means data other than heights (adhesion, current, ...).
        """
        if isinstance(channel.unit, tuple):
            return channel.unit
        return channel.unit, channel.unit

    @classmethod
    def claims_channel(cls, channel):
        lateral_unit, data_unit = cls.channel_units(channel)
        if lateral_unit != data_unit:
            # Not heights
            return False
        if channel.dim != cls.dim:
            return False
        return cls.is_uniform is None or bool(channel.is_uniform) == cls.is_uniform

    def channel_fields(self, channel, params):
        fields = {}
        # Resolution: `resolution_y` is None for a line scan
        nb_grid_pts = tuple(int(n) for n in channel.nb_grid_pts)
        fields["resolution_x"] = nb_grid_pts[0]
        fields["resolution_y"] = nb_grid_pts[1] if self.dim == 2 else None

        # Size: the file's wins; without one the user has to enter it
        if channel.physical_sizes is None:
            fields["size_editable"] = True
        else:
            fields["size_editable"] = False
            sizes = tuple(float(s) for s in channel.physical_sizes)
            fields["size_x"] = sizes[0]
            fields["size_y"] = sizes[1] if self.dim == 2 else None

        # Periodicity
        if not channel.is_uniform:
            # Nonuniform line scans do not support periodicity
            fields["is_periodic_editable"] = False
            fields["is_periodic"] = False
        elif params.is_periodic is None:
            fields["is_periodic_editable"] = True
            fields["is_periodic"] = channel.is_periodic
        return fields

    def read(self, reader, params, apply_filters=True, with_instrument_info=True):
        # Imported here: `processing` imports this module
        from .readers import read_topography

        return read_topography(
            reader,
            params,
            apply_filters=apply_filters,
            with_instrument_info=with_instrument_info,
        )

    def evaluated(self, data):
        # As read, `data` is a pipeline: the heights of the file, with the
        # filters to apply. Every use of its heights applies them anew, on a
        # copy the size of the data, while the heights of the file stay in
        # memory as well. Squeezed, it owns the filtered heights and nothing
        # else, for all steps.
        squeeze = getattr(data, "squeeze", None)
        return data if squeeze is None else squeeze()

    def write_canonical_file(self, data, path):
        data.to_netcdf(path)


class LineScanAdapter(SurfaceTopographyAdapter):
    """Common base of the one-dimensional height measurements."""

    dim = 1

    def render_thumbnail(self, data, width=400, height=400, cmap=None, format="jpeg"):
        image_file = io.BytesIO()
        dpi = 100
        # Use the object-oriented API rather than `pyplot`. `pyplot` resolves
        # the interactive backend, which on macOS is `macosx`; instantiating
        # its canvas inside a forked Celery worker initializes AppKit on the
        # child side of a fork, which the ObjC runtime aborts with SIGABRT.
        # A bare `Figure` renders through Agg and keeps no global state, so
        # it also removes the need to close the figure (see issue 898).
        # matplotlib only where a thumbnail is drawn: importing it is most of
        # what loading this module would otherwise cost (SD-1230)
        from matplotlib.figure import Figure

        fig = Figure(figsize=[width / dpi, height / dpi])
        ax = fig.subplots()
        x, y = data.positions_and_heights()
        ax.plot(x, y, "-")
        ax.set_axis_off()
        fig.savefig(image_file, bbox_inches="tight", dpi=dpi, format=format)
        return image_file


#: Number of values of a map that `_shrink` averages at a time
_SHRINK_BLOCK_SIZE = 2**18


def _shrink(heights, width, height):
    """
    Average a map over blocks of points, along each axis the largest that
    leave at least `width` and `height` points, so that an image of that size
    is rendered from a map of about its size rather than from all points.

    The averages are taken window by window: the memory needed on top of
    `heights` is that of about `_SHRINK_BLOCK_SIZE` values, and of one block
    where a single block is larger than that. Undefined points are left out
    of the averages, and a block without a defined point is undefined. Points
    beyond the last full block (fewer than a block's side along each axis)
    are left out.

    Parameters
    ----------
    heights : np.ndarray, np.ma.MaskedArray or HeightsView
        The map, first axis along `width`. Indexed with slices only.
    width, height : int
        Size of the image.

    Returns
    -------
    shrunk : np.ndarray or np.ma.MaskedArray
        The averages; the heights themselves if the map has fewer than twice
        the points of the image along both axes.
    """
    nx, ny = heights.shape
    fx, fy = max(1, nx // max(1, width)), max(1, ny // max(1, height))
    if fx == 1 and fy == 1:
        return heights[:, :]
    mx, my = nx // fx, ny // fy
    sums = np.empty((mx, my))
    # Numbers of defined points, from the first window on that has undefined
    # ones (a window of `heights_view` is masked only where it has to be)
    counts = None
    # Whole blocks per window: as many rows of blocks as fit, and of a single
    # row that does not fit as many blocks as do
    step_x = max(1, _SHRINK_BLOCK_SIZE // (fx * fy * my))
    step_y = my if step_x > 1 else max(1, _SHRINK_BLOCK_SIZE // (fx * fy))
    for x0 in range(0, mx, step_x):
        x1 = min(mx, x0 + step_x)
        for y0 in range(0, my, step_y):
            y1 = min(my, y0 + step_y)
            window = heights[x0 * fx:x1 * fx, y0 * fy:y1 * fy]
            shape = (x1 - x0, fx, y1 - y0, fy)
            if np.ma.is_masked(window):
                if counts is None:
                    counts = np.full((mx, my), fx * fy, dtype=np.int64)
                defined = ~np.ma.getmaskarray(window)
                counts[x0:x1, y0:y1] = defined.reshape(shape).sum(axis=(1, 3))
                window = np.where(defined, np.ma.getdata(window), 0)
            else:
                window = np.ma.getdata(window)
            sums[x0:x1, y0:y1] = window.reshape(shape).sum(axis=(1, 3), dtype=float)
    if counts is not None:
        empty = counts == 0
        return np.ma.masked_array(sums / np.where(empty, 1, counts), mask=empty)
    return sums / (fx * fy)


def _heights_by_window(data):
    """The heights of the map `data`, as an array that is evaluated where it
    is sliced if SurfaceTopography has one (`heights_view`): the detrended
    heights of a map that is shrunk are then evaluated window by window, not
    as a whole."""
    heights_view = getattr(data, "heights_view", None)
    return data.heights() if heights_view is None else heights_view()


@register_adapter
class TopographyMapAdapter(SurfaceTopographyAdapter):
    """A two-dimensional map of heights."""

    class Meta:
        name = "topography-map"
        display_name = "Topography map"

    dim = 2
    has_deepzoom = True
    data_point_fields = ("resolution_x", "resolution_y")

    def render_thumbnail(self, data, width=400, height=400, cmap=None, format="jpeg"):
        image_file = io.BytesIO()

        # Thumbnail size, keeping the aspect ratio
        sx, sy = data.physical_sizes
        width2 = int(sx * height / sy)
        height2 = int(sy * width / sx)
        if width2 <= width:
            width = width2
        else:
            height = height2

        # Heights rescaled to [0, 1], of a map shrunk to about the size of the
        # thumbnail first: the colors take 32 bytes per point
        heights = _shrink(_heights_by_window(data), width, height)
        mx, mn = heights.max(), heights.min()
        span = mx - mn
        if span is np.ma.masked:
            # No defined point: all of it in the color of undefined data
            pass
        elif span <= 64 * np.finfo(float).eps * max(abs(mx), abs(mn)):
            # A flat map: normalizing would hand NaNs to the colormap, or
            # stretch the rounding errors of the averages over all colors
            heights = heights * 0
        else:
            heights = (heights - mn) / span
        import matplotlib
        import PIL.Image

        # `matplotlib.colormaps` is the pyplot-free lookup; `None` selects the
        # default, as `pyplot.get_cmap` did.
        if cmap is None:
            cmap = matplotlib.colormaps[matplotlib.rcParams["image.cmap"]]
        elif isinstance(cmap, str):
            cmap = matplotlib.colormaps[cmap]
        colors = (cmap(heights.T) * 255).astype(np.uint8)
        # Without the alpha channel
        PIL.Image.fromarray(colors[:, :, :3]).resize((width, height)).save(
            image_file, format=format
        )
        return image_file

    def write_deepzoom(self, data, save):
        from .rendering import write_deepzoom

        # The JPEG images only: the heights are the pyramid step's
        write_deepzoom(data, save, generate_pyramid=False)


@register_adapter
class UniformLineScanAdapter(LineScanAdapter):
    """A line scan on an evenly spaced grid."""

    class Meta:
        name = "uniform-line-scan"
        display_name = "Uniform line scan"

    is_uniform = True
    data_point_fields = ("resolution_x",)


@register_adapter
class NonuniformLineScanAdapter(LineScanAdapter):
    """A line scan whose sample positions are arbitrary."""

    class Meta:
        name = "nonuniform-line-scan"
        display_name = "Nonuniform line scan"

    is_uniform = False
    # Nonuniform data cannot be interpolated
    can_fill_undefined_data = False
    # The positions are held as well as the heights
    data_point_fields = ("resolution_x",)
    data_point_factor = 2


def adapter_of_data(data):
    """The adapter of the built-in kind a ``SurfaceTopography`` object is.

    For data read without a recorded kind, e.g. a measurement inspected before
    kinds were recorded.
    """
    if data.dim == 2:
        return get_adapter(TopographyMapAdapter.Meta.name)
    if data.dim == 1:
        return get_adapter(
            UniformLineScanAdapter.Meta.name
            if data.is_uniform
            else NonuniformLineScanAdapter.Meta.name
        )
    raise UnsupportedChannelError(
        f"Don't know how to handle data of dimension {data.dim}."
    )
