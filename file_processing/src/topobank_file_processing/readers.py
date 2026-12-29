"""Opening a measurement's data file and reading it with the user's parameters."""

from typing import Optional

from SurfaceTopography import open_topography
from SurfaceTopography import read_topography as read_file
from SurfaceTopography.IO import ReaderBase
from SurfaceTopography.Metadata import InstrumentParametersModel

from .schemas import (
    FILL_UNDEFINED_DATA_MODE_NOFILLING,
    SCAN_LINE_DETREND_MODES,
    InspectionParameters,
)

#
# Reading
#


def _is_blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def instrument_parameters_model(parameters):
    """The stored instrument parameters, validated.

    A parameter without a value counts as not set. The form of the measurement
    stores the unit of a field that was left empty, as
    `{"unit": "nm", "value": ""}`, which is no number and would fail the
    validation of a measurement that states its other parameter correctly.
    """
    given = {}
    for name, entry in (parameters or {}).items():
        if _is_blank(entry):
            continue
        if isinstance(entry, dict) and _is_blank(entry.get("value")):
            continue
        given[name] = entry
    return InstrumentParametersModel(**given)


def instrument_info(name, parameters):
    """The instrument information to read a measurement with.

    It overrides what the reader finds in the file.
    """
    return {
        "instrument": {
            "name": name,
            "parameters": instrument_parameters_model(parameters).model_dump(
                exclude_none=True
            ),
        }
    }


def get_topography_reader(filefield, format: Optional[str] = None) -> ReaderBase:
    """Returns SurfaceTopography.IO.ReaderBase object.

    Parameters
    ----------

    filefield: models.FileField instance or file-like object
        reference to file which should be opened by the reader
    format: str, optional
        specify in which format the file should be interpreted;
        if not given, the format is determined automatically

    Returns
    -------
        Instance of a `ReaderBase` subclass according to the format.
    """
    if not hasattr(filefield, "mode"):
        # Workaround such that the SurfaceTopography module recognizes this as a binary
        # stream
        filefield.mode = "rb"
    if hasattr(filefield, "file") and hasattr(filefield.file, "seek"):
        # make sure the file is rewound
        filefield.file.seek(0)
    reader = open_topography(filefield, format=format)
    return reader


def read_topography(
    reader: ReaderBase,
    params: InspectionParameters,
    apply_filters=True,
    with_instrument_info=True,
):
    """Read the measurement `params` describe from `reader`.

    The file's own metadata takes precedence; the measurement's values fill in
    what the file lacks.

    apply_filters: bool, optional
        If True (default), undefined data is filled in and the instance is
        detrended according to the saved parameters. A scan line detrend mode
        (`SCAN_LINE_DETREND_MODES`) aligns the scan lines first, then fills in
        undefined data and subtracts the mean height; a line scan, which has
        no scan lines to align, is detrended for tilt ("height") instead.
        (Default: True)
    with_instrument_info: bool, optional
        If True (default), the measurement's instrument information replaces the
        file's. False reads with the file's, for a measurement whose instrument
        fields still hold their defaults (see `Topography.has_instrument_info`).
    """
    if params.size_x is None:
        physical_sizes = None
    elif params.size_y is None:
        physical_sizes = (params.size_x,)
    else:
        physical_sizes = (params.size_x, params.size_y)

    # The file's own size, unit and height scale win; the measurement's values
    # are used only where the file lacks them (see also
    # TopographyCreateWizard.get_form_initial). A height scale of 0 means none
    # was set.
    topo = read_file(
        reader,
        prefer_file_metadata=True,
        channel_index=params.data_source,
        physical_sizes=physical_sizes,
        unit=params.unit,
        height_scale_factor=params.height_scale or None,
        periodic=params.is_periodic,
        info=(
            instrument_info(params.instrument_name, params.instrument_parameters)
            if with_instrument_info
            else {}
        ),
    )
    if apply_filters:
        detrend_mode = params.detrend_mode
        if detrend_mode in SCAN_LINE_DETREND_MODES:
            if topo.dim == 2:
                # Alignment comes first: it levels each line on its defined
                # points only, so that filling in undefined data interpolates
                # from aligned neighbours rather than carrying the offsets
                # between lines into the gaps. What is left of a trend after
                # it is the mean height.
                topo = topo.scan_line_align(
                    direction=detrend_mode.removeprefix("scan-line-"),
                    mode="median",
                    degree=1,
                )
                detrend_mode = "center"
            else:
                # The API refuses these modes for line scans; one that has it
                # nevertheless (e.g. not yet inspected when it was set, or
                # imported) is detrended for the tilt of its single line
                detrend_mode = "height"
        if (
            params.fill_undefined_data_mode != FILL_UNDEFINED_DATA_MODE_NOFILLING
            and topo.is_uniform
        ):
            topo = topo.interpolate_undefined_data(params.fill_undefined_data_mode)
        topo = topo.detrend(detrend_mode=detrend_mode)
    return topo


#
# What a read topography tells
#
