"""Opening a measurement's data file and reading it with the user's parameters."""

from typing import Optional

from SurfaceTopography import open_topography, read_measurement
from SurfaceTopography.IO import ReaderBase
from SurfaceTopography.Metadata import InstrumentParametersModel

from .schemas import InspectionParameters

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
    """Read the measurement `params` describe from `reader`, with
    SurfaceTopography's `read_measurement`.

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
    return read_measurement(
        reader,
        **params.reading_arguments(
            apply_filters=apply_filters, with_instrument_info=with_instrument_info
        ),
    )


#
# What a read topography tells
#
