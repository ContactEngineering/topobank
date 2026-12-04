"""Opening a measurement's data file and reading it with the user's parameters."""

from typing import Optional

from SurfaceTopography import open_topography
from SurfaceTopography.IO import ReaderBase
from SurfaceTopography.Metadata import InstrumentParametersModel

from .schemas import FILL_UNDEFINED_DATA_MODE_NOFILLING, InspectionParameters

#
# Reading
#


def instrument_info(name, parameters):
    """The instrument information to read a measurement with.

    It overrides what the reader finds in the file.
    """
    return {
        "instrument": {
            "name": name,
            "parameters": InstrumentParametersModel(**parameters).model_dump(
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
        If True (default), the instance is detrended and corrected for
        missing artifacts according to the saved parameters.
        (Default: True)
    with_instrument_info: bool, optional
        If True (default), the measurement's instrument information replaces the
        file's. False reads with the file's, for a measurement whose instrument
        fields still hold their defaults (see `Topography.has_instrument_info`).
    """
    reader_kwargs = dict(channel_index=params.data_source, periodic=params.is_periodic)

    channel = reader.channels[
        reader.default_channel.index
        if params.data_source is None
        else params.data_source
    ]

    # Set size if physical size was not given in datafile
    # (see also  TopographyCreateWizard.get_form_initial)
    # Physical size is always a tuple or None.
    if channel.physical_sizes is None:
        if params.size_y is None:
            reader_kwargs["physical_sizes"] = (params.size_x,)
        else:
            reader_kwargs["physical_sizes"] = params.size_x, params.size_y

    if channel.height_scale_factor is None and params.height_scale:
        # Adjust height scale to value chosen by user
        reader_kwargs["height_scale_factor"] = params.height_scale

        # This is only possible and needed, if no height scale was given in the data file already.
        # So default is to use the factor from the file.

    # Set the unit, if not already given by file contents
    if channel.unit is None:
        reader_kwargs["unit"] = params.unit

    # Populate instrument information
    if with_instrument_info:
        reader_kwargs["info"] = instrument_info(
            params.instrument_name, params.instrument_parameters
        )

    # Eventually get topography from module "SurfaceTopography" using the given keywords
    topo = reader.topography(**reader_kwargs)
    if apply_filters:
        if (
            params.fill_undefined_data_mode != FILL_UNDEFINED_DATA_MODE_NOFILLING
            and topo.is_uniform
        ):
            topo = topo.interpolate_undefined_data(params.fill_undefined_data_mode)
        topo = topo.detrend(detrend_mode=params.detrend_mode)
    return topo


#
# What a read topography tells
#
