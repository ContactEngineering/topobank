"""Inspecting a measurement's data file: `topobank_file_processing`.

The code moved to the Django-free package `topobank_file_processing`, where it
is split into `schemas`, `readers`, `metadata`, `rendering`, `inspection`,
`storage` and `handler`.
What writes to and lists Django's file storage is in `topobank.manager.storage`.
This module keeps the names both had here. To replace one of them in a test,
patch it in the module that defines it.
"""

from topobank_file_processing.exceptions import IncompleteMetadataError  # noqa: F401
from topobank_file_processing.files import (  # noqa: F401
    INDEX_FILENAME,
    MAX_FILENAME_LENGTH,
    PYRAMID_FILENAME,
    RESULT_FILENAME,
    RUN_FILENAMES,
    SQUEEZED_DATAFILE_FORMAT,
)
from topobank_file_processing.handler import run  # noqa: F401
from topobank_file_processing.inspection import (  # noqa: F401
    Writer,
    inspect_datafile,
    missing_derived_files,
    run_step,
    write_derived,
)
from topobank_file_processing.kinds import (  # noqa: F401
    CANONICAL_DATAFILE_FORMAT,
    UnsupportedChannelError,
    adapter_of_data,
    get_adapter,
    infer_kind,
)
from topobank_file_processing.metadata import (  # noqa: F401
    bandwidth_fields,
    detrend_parameters,
    undefined_data_fraction,
)
from topobank_file_processing.readers import (  # noqa: F401
    get_topography_reader,
    instrument_info,
    read_topography,
)
from topobank_file_processing.rendering import (  # noqa: F401
    render_thumbnail,
    visualization_topography,
    write_deepzoom,
)
from topobank_file_processing.schemas import (  # noqa: F401
    DETREND_MODES,
    FILL_UNDEFINED_DATA_MODE_NOFILLING,
    INSPECTED_FIELDS,
    INSTRUMENT_TYPE_CONTACT_BASED,
    INSTRUMENT_TYPE_MICROSCOPE_BASED,
    INSTRUMENT_TYPE_UNDEFINED,
    RESULT_VERSION,
    DerivedIndex,
    InspectionParameters,
    InspectionResult,
    ProcessingRequest,
    RunReport,
    validate_report,
)
from topobank_file_processing.steps import (  # noqa: F401
    DEFAULT_STEPS,
    resolve_step,
    resolve_steps,
    step_version,
)

from topobank_file_processing.storage import FolderWriter  # noqa: F401

from .storage import DjangoStorage, delete_keys, list_keys  # noqa: F401


def StorageWriter(storage, prefix):
    """A writer of derived files into the folder `prefix` of the Django storage
    `storage`: what the class of this name was, before a run was given a
    storage (`DjangoStorage`) and built its keys itself (`FolderWriter`)."""
    return FolderWriter(DjangoStorage(storage), prefix)
