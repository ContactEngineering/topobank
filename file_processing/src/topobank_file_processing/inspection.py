"""Inspecting a measurement's data file, as a function of the file alone.

`inspect_datafile` is the compute half of processing a measurement: it reads the
raw file with the measurement's parameters, runs the deployment's processing
steps (`steps`: squeezed NetCDF file, and whatever else is configured: thumbnail,
height pyramid, a deployment's own), which write the derived files through a writer, and returns
what it found as an `InspectionResult`. It touches no database and no Django
model, so it can run wherever the file and the writer are reachable.
`handler.run` wraps it for a runtime: it fetches the file from a storage, hands
in a writer into the run's folder, and reports. topobank's
`Topography.apply_inspection` is the other half, which records a result.
"""

import contextlib
import logging
import posixpath
from typing import Any, Dict, List, Optional, Protocol

from .data_history import processing_fields
from .exceptions import IncompleteMetadataError
from .files import RUN_FILENAMES
from .kinds import UnsupportedChannelError, adapter_of_data, get_adapter, infer_kind
from .metadata import bandwidth_fields, detrend_parameters, undefined_data_fraction
from .readers import get_topography_reader
from .schemas import (
    INSTRUMENT_TYPE_CONTACT_BASED,
    INSTRUMENT_TYPE_MICROSCOPE_BASED,
    INSTRUMENT_TYPE_UNDEFINED,
    InspectionParameters,
    InspectionResult,
)
from .steps import resolve_step, resolve_steps, step_version
from .storage import clean_filename

_log = logging.getLogger(__name__)


class Writer(Protocol):
    """Where an inspection writes its derived files."""

    def save(self, name: str, path: str) -> Dict[str, Any]:
        """Store the local file `path` as `name`; returns `{"key", "size"}`."""

    def delete(self, keys=None) -> None:
        """Delete `keys` this writer stored, or everything it stored."""


class _RecordingWriter:
    """Passes writes on to `writer` and remembers their keys."""

    def __init__(self, writer):
        self.writer = writer
        self.keys = []

    def save(self, name, path):
        written = self.writer.save(name, path)
        self.keys.append(written["key"])
        return written


def run_step(step, data, adapter, params, writer):
    """Run the processing step `step` on the data object `data`.

    The step's files are stored through `writer` under their names in the
    derived folder. Returns the step's entry of `InspectionResult.derived`. A
    failure deletes whatever part of the step's files was written before it is
    raised.
    """
    options = dict(params.step_options.get(step.name) or {})
    files = []
    recording = _RecordingWriter(writer)

    def save(filename, path):
        filename = posixpath.normpath(str(filename).replace("\\", "/"))
        if filename.startswith(("/", "../")) or filename in (".", ".."):
            raise ValueError(f"Step '{step.name}' wrote a file outside its folder.")
        # As the storage key spells it: `result$.json` is stored as `result.json`
        if clean_filename(filename) in RUN_FILENAMES:
            raise ValueError(
                f"Step '{step.name}' wrote '{filename}', which is a file of the run."
            )
        if not step.owns(filename):
            raise ValueError(
                f"Step '{step.name}' wrote '{filename}', which is not one of its files."
            )
        files.append({"filename": filename, **recording.save(filename, path)})

    try:
        step.write(data, adapter, params, options, save)
    except BaseException:
        writer.delete(recording.keys)
        raise
    return {
        "version": step_version(step, options),
        "required": bool(getattr(step, "required", False)),
        "files": files,
    }


def write_derived(name, st_topo, params, writer, adapter=None):
    """Run the processing step `name` (see `steps.resolve_step`) alone on
    `st_topo`; returns its entry of `InspectionResult.derived`."""
    if adapter is None:
        adapter = (
            adapter_of_data(st_topo) if params.kind is None else get_adapter(params.kind)
        )
    return run_step(resolve_step(name), st_topo, adapter, params, writer)


def _get_unit(channel):
    if isinstance(channel.unit, tuple):
        lateral_unit, data_unit = channel.unit
        return data_unit
    return channel.unit


#
# The inspection
#


def inspect_datafile(
    source,
    params: InspectionParameters,
    writer: Writer,
    timer=None,
    label=None,
    result: Optional[InspectionResult] = None,
    reraise=(),
) -> InspectionResult:
    """
    Inspect the data file `source` of the measurement `params` describe.

    Reads the file's channels and metadata, and, if the metadata is complete,
    reads the topography and writes its squeezed datafile, thumbnail and deep
    zoom images through `writer`. The file's metadata takes precedence over the
    measurement's, except for what the user can only enter (and the instrument
    data, which is taken from the file only on the first inspection).

    A derived file that cannot be generated is logged and recorded as None; any
    other error is raised. What was found up to then is in `result`, where the
    caller passed one in, and the files written so far are still in storage:
    the caller deletes them through the writer.

    Parameters
    ----------
    source : file-like
        The raw data file.
    params : InspectionParameters
        The measurement's values and the deployment's settings.
    writer : Writer
        Where the derived files go.
    timer : callable, optional
        Context manager factory timing the named steps.
    label : str, optional
        How to name the measurement in log messages.
    result : InspectionResult, optional
        The result to fill in, which the caller keeps if inspecting fails.
        By default a new one, which is returned.
    reraise : tuple of exception classes, optional
        Errors of a processing step that are raised, where any other is
        recorded as the step's failure: those that are no fault of the file,
        such as the runtime telling the task that it is out of time (Celery's
        `SoftTimeLimitExceeded`).
    """
    if timer is None:

        def timer(name):
            return contextlib.nullcontext()

    label = label or repr(params.name)
    if result is None:
        result = InspectionResult()
    _inspect(source, params, writer, timer, label, result, tuple(reraise))
    return result


def _inspect(source, params, writer, timer, label, result, reraise=()):
    fields = result.fields

    def set_field(name, value):
        fields[name] = value

    # Check if this is the first time we are opening this file...
    populate_initial_metadata = params.data_source is None

    _log.info(f"Caching properties of topography {label}...")

    # Open topography file
    with timer("get_topography_reader"):
        reader = get_topography_reader(source)
        set_field("datafile_format", reader.format())

    # Update channel names
    channel_names = [(channel.name, _get_unit(channel)) for channel in reader.channels]
    set_field("channel_names", channel_names)

    # Idiot check
    if len(channel_names) == 0:
        raise RuntimeError(
            f"Datafile of measurement '{params.name}' could be opened, but it "
            "appears to contain no valid data."
        )

    # Check whether the user already selected a (valid) channel, if not set to
    # default channel. This is kept in a local variable until the file's
    # metadata has been checked (below), so that a rejected inspection leaves
    # the measurement's channel as it was.
    data_source = params.data_source
    if data_source is None or data_source < 0 or data_source >= len(channel_names):
        data_source = reader.default_channel.index

    # Select channel
    channel = reader.channels[data_source]

    # Reject files with incomplete metadata if this instance is configured to do
    # so. The file is of a supported format and could be read, but the metadata
    # required to process it (physical size, unit) is missing and would normally
    # have to be entered manually through the UI. A field is considered missing
    # only if neither the file nor the existing database entry provides it, so
    # container/zip imports (which populate this metadata from `index.json` before
    # inspection) are not affected.
    if params.reject_incomplete_metadata:
        size_missing = channel.physical_sizes is None and params.size_x is None
        unit_missing = channel.unit is None and params.unit is None
        if size_missing or unit_missing:
            missing = []
            if size_missing:
                missing.append("physical size")
            if unit_missing:
                missing.append("unit")
            raise IncompleteMetadataError(
                f"The file format '{fields['datafile_format']}' is supported, but the "
                f"file does not contain complete metadata. The following required "
                f"metadata could not be read from the file: {', '.join(missing)}. "
                f"This instance is configured to reject files with incomplete "
                f"metadata."
            )

    set_field("data_source", data_source)

    # The kind of measurement, whose adapter reads what depends on it. The
    # registered adapters decide which channels can be imported; a channel none
    # of them claims is reported as before, when only heights were.
    try:
        kind = infer_kind(channel)
    except UnsupportedChannelError:
        if isinstance(channel.unit, tuple):
            raise NotImplementedError(
                f"Data channel '{channel.name}' contains information that is not "
                "height."
            ) from None
        if channel.dim not in (1, 2):
            raise NotImplementedError(
                f"Cannot handle topographies of dimension {channel.dim}."
            ) from None
        raise
    adapter = get_adapter(kind)
    set_field("kind", kind)
    # What follows about units, height scale and the read heights applies to
    # the height measurements only
    heights = adapter.yields_surface_topography

    #
    # Look for necessary metadata. The file's values override the measurement's.
    # This may be necessary if the underlying reader changes (e.g. through bug
    # fixes). Resolution, size and periodicity depend on the kind.
    #
    fields.update(adapter.channel_fields(channel, params))

    # Unit
    if not heights:
        pass
    elif channel.unit is None:
        # Data file *does not* provide unit information; the user must provide it
        set_field("unit_editable", True)
    else:
        # Data file *does* provide unit information; the user cannot override it
        set_field("unit_editable", False)
        # Reset unit information here
        set_field("unit", channel.unit)

    # Height scale
    if not heights:
        pass
    elif channel.height_scale_factor is None:
        # Data file *does not* provide height scale information; the user must provide it
        set_field("height_scale_editable", True)
    else:
        # Data file *does* provide height scale information; the user cannot override it
        set_field("height_scale_editable", False)
        # Reset unit information here
        set_field("height_scale", channel.height_scale_factor)

    # How the data was processed before it was uploaded, as the file says.
    # Taken on every inspection: it is what the file holds, which the user
    # cannot edit, and a newer reader may find more of it. Whether the user's
    # own `data_history` follows it is for whoever records the result to
    # decide, as the measurement knows it.
    fields.update(processing_fields(channel))

    #
    # We now look for optional metadata. Only import it from the file on first read,
    # otherwise we may override what the user has painfully adjusted when refreshing
    # the cache.
    #

    if populate_initial_metadata:
        # Measurement time
        try:
            set_field("measurement_date", channel.info["acquisition_time"])
        except:  # noqa: E722
            pass

        # Instrument name
        try:
            set_field("instrument_name", channel.info["instrument"]["name"])
        except:  # noqa: E722
            pass

        # Instrument parameters
        try:
            instrument_parameters = channel.info["instrument"]["parameters"]
            set_field("instrument_parameters", instrument_parameters)
            if "tip_radius" in instrument_parameters:
                set_field("instrument_type", INSTRUMENT_TYPE_CONTACT_BASED)
            elif "resolution" in instrument_parameters:
                set_field("instrument_type", INSTRUMENT_TYPE_MICROSCOPE_BASED)
        except:  # noqa: E722
            set_field("instrument_type", INSTRUMENT_TYPE_UNDEFINED)

    # The measurement as it stands after what the file said
    current = params.model_copy(
        update={
            name: fields[name]
            for name in ("kind", "data_source", "size_x", "size_y", "unit",
                         "height_scale", "is_periodic", "instrument_name",
                         "instrument_parameters")
            if name in fields
        },
    )

    result.parameters_digest = current.digest()

    # Read the file if metadata information is complete
    if heights and not current.is_metadata_complete:
        return

    with timer("metadata is complete"):
        _log.info(f"Metadata of {label} is complete. Generating images.")
        with timer("_read"):
            # Through the adapter of the measurement's kind, which may read
            # its kind in its own way
            st_topo = adapter.read(reader, current)

        # How much of the original data file is undefined. Both values
        # describe the *measured* data, which is why they are taken from
        # the bottom of the pipeline rather than from `st_topo` itself:
        # with filling enabled the pipeline reports no undefined data by
        # definition, which would erase the very information the fill
        # mode was chosen in response to.
        if heights:
            fraction = undefined_data_fraction(st_topo)
            set_field("undefined_data_fraction", fraction)
            set_field(
                "has_undefined_data", None if fraction is None else fraction > 0
            )

            # What the detrending actually removed. `st_topo` is the
            # detrended topography, so this reads the fit it performed
            # rather than repeating it.
            set_field("detrend_parameters", detrend_parameters(st_topo))

            # Refresh other cached quantities
            with timer("refresh_bandwidth_cache"):
                fields.update(bandwidth_fields(st_topo))

        # The deployment's processing steps, each writing its derived files.
        # They share the data in the form the adapter evaluates it to once
        # (for heights: with the filters applied), and the data as read is
        # given up: of a large map, each of the two takes gigabytes.
        result.complete = True
        with timer("evaluate"):
            data = adapter.evaluated(st_topo)
        del st_topo
        for step in resolve_steps(current.steps):
            if not step.applies_to(adapter):
                continue
            with timer(f"step:{step.name}"):
                try:
                    result.derived[step.name] = run_step(
                        step, data, adapter, current, writer
                    )
                except reraise:
                    # E.g. the worker is out of time, which is no fault of the
                    # file
                    raise
                except Exception as exc:
                    log = _log.error if getattr(step, "required", False) else _log.warning
                    log(
                        "Processing step '%s' failed for topography %s: %s. "
                        "Leaving the measurement without its files.",
                        step.name,
                        label,
                        exc,
                        exc_info=True,
                    )
                    result.derived[step.name] = {
                        "version": step_version(
                            step, current.step_options.get(step.name)
                        ),
                        "required": bool(getattr(step, "required", False)),
                        "error": str(exc) or type(exc).__name__,
                    }


def missing_derived_files(result: InspectionResult) -> List[str]:
    """The required steps whose files an inspection should have written but did
    not."""
    return sorted(
        name
        for name, entry in result.derived.items()
        if isinstance(entry, dict) and entry.get("required") and "files" not in entry
    )
