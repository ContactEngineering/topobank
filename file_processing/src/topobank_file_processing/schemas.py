"""The contract of processing a measurement: what a run is given and what it
hands back.

A run (`handler.run`) is given a `ProcessingRequest`, which holds the
`InspectionParameters`, and hands back a `RunReport`, which holds the
`InspectionResult`. It leaves a `DerivedIndex` in the folder it wrote. All of
them survive JSON, so that the two halves of processing a measurement,
inspecting its file and recording what was found, can run in different
processes. A `MeasurementRef` hands a reader without database access what it
needs to read a measurement as topobank does.

They are pydantic models: `model_dump(mode="json")` gives the JSON form,
`model_validate` (or `model_validate_json`) reads it back and refuses what
does not have the shape of the contract, a `pydantic.ValidationError`, which
is a ValueError. A request and a measurement reference are checked when they
are built. A run fills its report in as it goes, unchecked;
`validate_report` checks it as it would be read.
"""

import datetime
import hashlib
import json
import posixpath
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple

import pydantic

from .files import INDEX_FILENAME, MAX_FILENAME_LENGTH, RESULT_FILENAME, RUN_FILENAMES
from .steps import DEFAULT_STEPS

#: Version of the `ProcessingRequest` format
REQUEST_VERSION = 1

#: Version of the `RunReport` format
REPORT_VERSION = 1

#: Version of the `DerivedIndex` format
INDEX_VERSION = 1

#: Version of the `InspectionResult` format. A result is applied only by code that
#: writes the same version, since the two halves may run in different images.
RESULT_VERSION = 2

#: Detrend modes, ordered by how much they remove (`Topography.DETREND_MODE_CHOICES`)
DETREND_MODES = ("center", "height", "curvature")

#: Instrument types (`Topography.INSTRUMENT_TYPE_*`)
INSTRUMENT_TYPE_UNDEFINED = "undefined"
INSTRUMENT_TYPE_MICROSCOPE_BASED = "microscope-based"
INSTRUMENT_TYPE_CONTACT_BASED = "contact-based"

FILL_UNDEFINED_DATA_MODE_NOFILLING = "do-not-fill"

#: The fields of a measurement an inspection may determine
INSPECTED_FIELDS = (
    "kind",
    "datafile_format",
    "channel_names",
    "data_source",
    "resolution_x",
    "resolution_y",
    "size_editable",
    "size_x",
    "size_y",
    "unit_editable",
    "unit",
    "height_scale_editable",
    "height_scale",
    "is_periodic_editable",
    "is_periodic",
    "measurement_date",
    "instrument_name",
    "instrument_parameters",
    "instrument_type",
    "undefined_data_fraction",
    "has_undefined_data",
    "detrend_parameters",
    "bandwidth_lower",
    "bandwidth_upper",
    "short_reliability_cutoff",
    "detected_data_history",
    "data_processing_steps",
)


def _canonical(value):
    """`value` with every number a float and every sequence a list."""
    if isinstance(value, dict):
        return {str(key): _canonical(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    return value


#: The validation context of what is read rather than built in Python
_READ = "topobank_file_processing.read"


class _Versioned(pydantic.BaseModel):
    """A contract class with a `version`: required in what is read
    (`model_validate`, `model_validate_json`), also in a result
    read as part of a report, so that JSON of no version is refused; the
    current one where the class is built in Python."""

    @classmethod
    def model_validate(cls, obj, *, context=None, **kwargs):
        return super().model_validate(obj, context=_reading(context), **kwargs)

    @classmethod
    def model_validate_json(cls, json_data, *, context=None, **kwargs):
        return super().model_validate_json(
            json_data, context=_reading(context), **kwargs
        )

    @pydantic.model_validator(mode="before")
    @classmethod
    def _says_its_version(cls, data, info):
        if (
            info.context
            and info.context.get(_READ)
            and isinstance(data, dict)
            and "version" not in data
        ):
            raise ValueError(f"A {cls.__name__} read has no version.")
        return data


def _reading(context):
    return {**(context or {}), _READ: True}


#
# The shapes of what a run hands back
#


#: The longest version a processing step may be recorded with (see
#: `steps.step_version`)
MAX_STEP_VERSION_LENGTH = 64


def _is_folder(folder):
    """Whether `folder` is a storage folder as a run is given one: relative,
    normalized, without a backslash."""
    return (
        isinstance(folder, str)
        and bool(folder)
        and "\\" not in folder
        and not folder.startswith("/")
        and posixpath.normpath(folder) == folder
        and folder not in (".", "..")
        and not folder.startswith("../")
    )


def is_folder_filename(filename):
    """Whether `filename` names a file in a folder: a relative path without a
    backslash and without an empty, `.` or `..` segment."""
    return (
        isinstance(filename, str)
        and 0 < len(filename) <= MAX_FILENAME_LENGTH
        and "\\" not in filename
        and all(segment not in ("", ".", "..") for segment in filename.split("/"))
    )


def _is_key(key):
    """Whether `key` is a storage key as the storage uses it: normalized, without
    a backslash."""
    return "\\" not in key and posixpath.normpath(key) == key


def _check(predicate, message):
    """A validator that refuses a value for which `predicate` is false."""

    def check(value):
        if not predicate(value):
            raise ValueError(message.format(value=value))
        return value

    return pydantic.AfterValidator(check)


#: What a step may be called (as topobank records it)
StepName = Annotated[str, pydantic.StringConstraints(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")]

#: A storage folder as a run is given one (`_is_folder`)
StorageFolder = Annotated[
    str, _check(_is_folder, "'{value}' is not a storage folder a run can write to.")
]

#: The name of a file in a folder (`is_folder_filename`)
FolderFilename = Annotated[
    str, _check(is_folder_filename, "'{value}' cannot name a file in a folder.")
]

#: The storage key of a file (`_is_key`)
StorageKey = Annotated[str, _check(_is_key, "'{value}' is not a storage key.")]


class _Shape(pydantic.BaseModel):
    """The shape of a JSON object the contract holds as a dict: checked, with
    the types as JSON has them, and handed on as the dict it is."""

    model_config = pydantic.ConfigDict(strict=True, extra="allow")


class FileEntry(_Shape):
    """A file a run wrote: its name in the folder, its storage key and its size
    in bytes (None for the report, which names itself)."""

    filename: FolderFilename
    key: StorageKey
    size: Optional[pydantic.NonNegativeInt] = None


class StepFileEntry(FileEntry):
    """A file a processing step wrote, which is none of the run's own."""

    @pydantic.model_validator(mode="after")
    def _not_of_the_run(self):
        if self.filename in RUN_FILENAMES:
            raise ValueError(f"A step names a file of the run, {self.filename}.")
        return self


class RunFileEntry(FileEntry):
    """A file of the run itself: its index or its report (`RUN_FILENAMES`)."""

    @pydantic.model_validator(mode="after")
    def _of_the_run(self):
        if self.filename not in RUN_FILENAMES:
            raise ValueError(f"{self.filename} is no file of the run.")
        return self


class IndexFileEntry(FileEntry):
    """A file of a derived folder, as its index lists it: with its step."""

    step: StepName


class StepRecord(_Shape):
    """A processing step that ran: the version it ran in, whether the
    measurement needs its files, and the error that failed it, if one did."""

    version: Annotated[str, pydantic.StringConstraints(max_length=MAX_STEP_VERSION_LENGTH)]
    required: bool = False
    error: Optional[str] = None


class StepEntry(StepRecord):
    """A processing step as an inspection result holds it: the files it wrote,
    or the error that failed it."""

    files: Optional[List[StepFileEntry]] = None

    @pydantic.model_validator(mode="after")
    def _files_or_error(self):
        if (self.files is None) == (self.error is None):
            raise ValueError("A step has either written files or failed.")
        return self


class ErrorInfo(_Shape):
    """The error that failed a run."""

    exception_class_path: str
    message: str
    traceback: str


def _shaped(shape, what):
    """A dict that has the shape of the model `shape` (`_Shape`); `what` says
    what is wrong with one that does not."""
    shape_adapter = pydantic.TypeAdapter(shape)

    def check(value):
        try:
            shape_adapter.validate_python(value)
        except pydantic.ValidationError as exc:
            details = "; ".join(
                f"{'.'.join(str(part) for part in error['loc']) or 'value'}: "
                f"{error['msg']}"
                for error in exc.errors()
            )
            raise ValueError(f"{what} ({details}).") from None
        return value

    return Annotated[Dict[str, Any], pydantic.AfterValidator(check)]


_StepEntryDict = _shaped(StepEntry, "An inspection result has a malformed entry of a step")
_RunFileDict = _shaped(RunFileEntry, "An inspection result names malformed files of the run")
_ErrorDict = _shaped(ErrorInfo, "A run report has a malformed error")
_IndexFileDict = _shaped(IndexFileEntry, "A folder index names a malformed file")
_IndexStepDict = _shaped(StepRecord, "A folder index has a malformed step")


#
# Parameters and result
#


class InspectionParameters(pydantic.BaseModel):
    """What an inspection needs to know about a measurement besides its file.

    The measurement's own values (as the database holds them when processing is
    dispatched) and the deployment's settings that shape the derived files.
    `Topography.inspection_parameters` builds them.
    """

    model_config = pydantic.ConfigDict(
        frozen=True, extra="forbid", ser_json_inf_nan="constants"
    )

    # The measurement
    name: str
    filename: str
    data_source: Optional[int]
    size_x: Optional[float]
    size_y: Optional[float]
    unit: Optional[str]
    height_scale: Optional[float]
    is_periodic: Optional[pydantic.StrictBool]
    fill_undefined_data_mode: str
    detrend_mode: str
    instrument_name: str
    instrument_parameters: Dict[str, Any]
    #: The kind recorded on the measurement (`topobank_file_processing.kinds`); None
    #: before its first inspection, which determines it
    kind: Optional[str] = None

    # The deployment
    thumbnail_format: str = "jpeg"
    visualization_detrend_mode: Optional[str] = None
    reject_incomplete_metadata: pydantic.StrictBool = False
    #: The processing steps to run, by name or import path (`steps.resolve_step`)
    steps: Tuple[str, ...] = DEFAULT_STEPS
    #: Options of the steps, by step name
    step_options: Dict[str, Dict[str, Any]] = pydantic.Field(default_factory=dict)

    @property
    def is_metadata_complete(self):
        """Whether there is everything needed to actually read the file."""
        return (
            self.size_x is not None
            and self.unit is not None
            and self.height_scale is not None
        )

    def reading_arguments(self, apply_filters=True, with_instrument_info=True):
        """The keyword arguments of SurfaceTopography's `read_measurement` that
        read the measurement as these parameters describe it.

        apply_filters: bool, optional
            If False, the measurement is neither filled nor detrended.
        with_instrument_info: bool, optional
            If False, the instrument information of the file is kept (see
            `MeasurementRef.with_instrument_info`).
        """
        if self.size_x is None:
            physical_sizes = None
        elif self.size_y is None:
            physical_sizes = (self.size_x,)
        else:
            physical_sizes = (self.size_x, self.size_y)
        fill = self.fill_undefined_data_mode
        return dict(
            channel_index=self.data_source,
            physical_sizes=physical_sizes,
            unit=self.unit,
            # A height scale of zero has always been read as not set
            height_scale_factor=self.height_scale or None,
            periodic=self.is_periodic,
            instrument=(
                {"name": self.instrument_name, "parameters": self.instrument_parameters}
                if with_instrument_info
                else None
            ),
            fill_undefined_data_mode=(
                None
                if not apply_filters or fill == FILL_UNDEFINED_DATA_MODE_NOFILLING
                else fill
            ),
            detrend_mode=self.detrend_mode if apply_filters else None,
        )

    def _digest(self, names):
        # A form of its own, not pydantic's: the digests are stored, and must
        # not change with how pydantic serializes
        data = {name: getattr(self, name) for name in names}
        return hashlib.sha256(
            json.dumps(_canonical(data), sort_keys=True, default=str).encode()
        ).hexdigest()

    def digest(self):
        """A stable hash over all fields: two runs with the same digest were
        given the same measurement and the same settings. Values that compare
        equal hash equal: a size of `1` as one of `1.0`, a tuple as a list."""
        return self._digest(type(self).model_fields)


class InspectionResult(_Versioned):
    """What an inspection found, and the derived files it wrote.

    `fields` holds the measurement's fields the inspection determined, by name
    (`INSPECTED_FIELDS`); a field it did not determine is absent, and the
    measurement keeps its value.

    `derived` holds, for each processing step that ran, by the step's name,
    `{"version", "required", "files"}` with the files it wrote (each
    `{"filename", "key", "size"}`, `filename` being its name in the derived
    folder), or `{"version", "required", "error"}` where the step failed and the
    measurement is left without its files (`StepEntry`).

    `run_files` holds the files the run wrote besides those of its steps, in
    the same form: the folder's index (`INDEX_FILENAME`) and the run's report
    (`RESULT_FILENAME`, without a size, as it names itself). Empty for an
    inspection outside of `handler.run`.

    `parameters_digest` is `InspectionParameters.digest()` of the measurement as
    it stood once the file had been read: the parameters given, with what the
    file determines in place of them. It is what the derived files were written
    with, and equals the digest of the measurement's parameters for as long as
    nothing they are computed from is changed. None if the inspection did not
    get that far.

    `data_version` is the version of the measurement's data the run was given
    (`ProcessingRequest.data_version`), handed back for the files it wrote:
    they are current while the measurement's data is of that version (see
    `Topography.derived_version`). None where unknown.

    `complete` tells whether the steps that ran are all the measurement has: true
    for an inspection, whose derived folder then holds exactly the files of
    `derived`; false when single steps were rerun, in which case the files of the
    other steps are kept. An inspection that found the metadata incomplete runs
    no step, and changes no derived file.

    The entries of `derived` and `run_files` are dicts, as JSON has them; an
    inspection fills them in as it goes, unchecked.
    """

    model_config = pydantic.ConfigDict(ser_json_inf_nan="constants")

    version: Literal[RESULT_VERSION] = RESULT_VERSION
    fields: Dict[str, Any] = pydantic.Field(default_factory=dict)
    derived: Dict[StepName, _StepEntryDict] = pydantic.Field(default_factory=dict)
    complete: pydantic.StrictBool = False
    run_files: List[_RunFileDict] = pydantic.Field(default_factory=list)
    parameters_digest: Optional[str] = None
    data_version: Optional[Annotated[pydantic.StrictInt, pydantic.Field(ge=0)]] = None

    @pydantic.field_validator("fields")
    @classmethod
    def _inspected_fields(cls, fields):
        unknown = set(fields) - set(INSPECTED_FIELDS)
        if unknown:
            raise ValueError(
                f"An inspection result may not set {', '.join(sorted(unknown))}."
            )
        return fields

    @pydantic.field_serializer("fields", when_used="json")
    def _dates_as_text(self, fields):
        date = fields.get("measurement_date")
        if isinstance(date, (datetime.date, datetime.datetime)):
            # As ISO 8601 writes it, not pydantic (which writes UTC as `Z`)
            fields = {**fields, "measurement_date": date.isoformat()}
        return fields

    @pydantic.model_validator(mode="after")
    def _files_named_once(self):
        files = self.written_files()
        for what in ("filename", "key"):
            values = [item[what] for item in files]
            if len(set(values)) < len(values):
                raise ValueError(f"An inspection result names a {what} twice.")
        if self.run_files:
            names = [item["filename"] for item in self.run_files]
            if RESULT_FILENAME not in names:
                raise ValueError("The files of a run include its report.")
            if (INDEX_FILENAME in names) != bool(self.derived):
                raise ValueError("A folder has an index if, and only if, a step ran.")
        return self

    def written_files(self):
        """Every file this result references: those its steps wrote, and the
        run's own (`run_files`)."""
        return [
            item
            for entry in self.derived.values()
            if isinstance(entry, dict)
            for item in entry.get("files") or []
        ] + [item for item in self.run_files if isinstance(item, dict)]

    def written_keys(self):
        """Storage keys of every derived file this result references."""
        return [item["key"] for item in self.written_files()]


#
# Request, report and index of a run
#


class ProcessingRequest(_Versioned):
    """What a run needs: which data file to read, with which parameters, and
    the folder its files go to.

    `source` is the storage key of the data file and `target` the storage
    folder of the run, which no other run writes to. `task_id` and
    `measurement` identify the run and its measurement to whoever records the
    report; the run itself only hands them back. So it does `data_version`,
    the version of the measurement's data the parameters are of, in the result
    (`InspectionResult.data_version`).
    """

    model_config = pydantic.ConfigDict(
        frozen=True, extra="forbid", ser_json_inf_nan="constants"
    )

    version: Literal[REQUEST_VERSION] = REQUEST_VERSION
    task_id: Optional[pydantic.StrictStr] = None
    measurement: Optional[pydantic.StrictInt] = None
    data_version: Optional[Annotated[pydantic.StrictInt, pydantic.Field(ge=0)]] = None
    source: Annotated[
        str, _check(bool, "A processing request names the key of its data file.")
    ]
    target: StorageFolder
    parameters: InspectionParameters


class MeasurementRef(pydantic.BaseModel):
    """A measurement as a reader without database access reads it: where its
    data file is and the parameters to read it with.

    `Topography.measurement_ref` builds it with the parameters the measurement
    has now; `read` then reads the raw data file the way `Topography.read` does
    without the squeezed datafile. It survives JSON (`model_dump(mode="json")`,
    `model_validate_json`); what is not a reference is refused when it is
    validated, and `model_json_schema()` is its contract for readers in other
    languages. A consumer that hands more along with it (a label of its own,
    say) extends it by subclassing.
    """

    model_config = pydantic.ConfigDict(frozen=True, extra="forbid")

    #: The label the reader identifies the measurement by; opaque to it
    id: str
    #: The location of the data file, as the reader opens it (a storage URI,
    #: say)
    ref: str
    #: The name of the measurement
    name: str
    #: The format of the data file; None to detect it
    datafile_format: Optional[str]
    #: Whether the instrument information of `parameters` replaces the file's;
    #: False for a measurement not processed yet (`Topography.has_instrument_info`)
    with_instrument_info: bool
    #: The values the user set: size, unit, height scale, detrending,
    #: undefined-data fill, periodicity, instrument
    parameters: InspectionParameters

    def reading_arguments(self):
        """The keyword arguments of SurfaceTopography's `read_measurement` that
        read this measurement (`InspectionParameters.reading_arguments`)."""
        return self.parameters.reading_arguments(
            with_instrument_info=self.with_instrument_info
        )

    def read(self, file):
        """Read the measurement from `file`, its data file opened for reading
        in binary mode."""
        # Not at the top: the readers import this module
        from .readers import get_topography_reader, read_topography

        return read_topography(
            get_topography_reader(file, format=self.datafile_format),
            self.parameters,
            with_instrument_info=self.with_instrument_info,
        )


class RunReport(_Versioned):
    """What a run hands back, and stores as `RESULT_FILENAME` in its folder.

    `result` holds what the inspection found and the files the run wrote, all
    within its folder `target`. `error` is None, or
    `{"exception_class_path", "message", "traceback"}` (`ErrorInfo`) of the
    error that failed the run: `result` then holds the fields found up to then,
    and no derived files. `exception` is that error itself, for a caller in the
    same process; it does not survive JSON, nor does it count when reports are
    compared.
    """

    model_config = pydantic.ConfigDict(ser_json_inf_nan="constants")

    version: Literal[REPORT_VERSION] = REPORT_VERSION
    task_id: Optional[pydantic.StrictStr] = None
    measurement: Optional[pydantic.StrictInt] = None
    target: StorageFolder
    result: Optional[InspectionResult] = pydantic.Field(
        default_factory=InspectionResult
    )
    error: Optional[_ErrorDict] = None

    _exception: Optional[BaseException] = pydantic.PrivateAttr(default=None)

    @property
    def exception(self):
        return self._exception

    @exception.setter
    def exception(self, exception):
        self._exception = exception

    @property
    def failed(self):
        return self.error is not None

    @pydantic.model_validator(mode="after")
    def _within_its_folder(self):
        result = self.result
        if result is None:
            return self
        if self.error is not None and (result.derived or result.complete):
            raise ValueError("A run that failed hands back no derived files.")
        for item in result.written_files():
            key = item.get("key")
            if not (isinstance(key, str) and key.startswith(f"{self.target}/")):
                raise ValueError(
                    f"A run report names the file {key!r}, which is not in its "
                    f"folder '{self.target}'."
                )
        return self

    def __eq__(self, other):
        if not isinstance(other, RunReport):
            return NotImplemented
        return self.model_dump() == other.model_dump()


class DerivedIndex(_Versioned):
    """The index of a derived folder, stored in it as `INDEX_FILENAME`.

    `files` lists the folder's files, each `{"filename", "key", "size",
    "step"}` with the name of the step that wrote it. `steps` holds, by step
    name, `{"version", "required"}` and, for a step that failed, its `"error"`.
    `parameters_digest` is the digest of the parameters the files were written
    with (`InspectionResult.parameters_digest`), and `written_at` when the run
    finished (UTC, ISO 8601).
    """

    files: List[_IndexFileDict] = pydantic.Field(default_factory=list)
    steps: Dict[StepName, _IndexStepDict] = pydantic.Field(default_factory=dict)
    parameters_digest: Optional[str] = None
    written_at: Optional[str] = None
    version: Literal[INDEX_VERSION] = INDEX_VERSION

    @classmethod
    def of(cls, result, written_at=None):
        """The index of the folder that holds the files of `result`."""
        if written_at is None:
            written_at = datetime.datetime.now(datetime.timezone.utc)
        return cls(
            files=[
                {**item, "step": name}
                for name, entry in result.derived.items()
                for item in entry.get("files") or []
            ],
            steps={
                name: {key: value for key, value in entry.items() if key != "files"}
                for name, entry in result.derived.items()
            },
            parameters_digest=result.parameters_digest,
            written_at=written_at.isoformat(),
        )


def validate_report(report, request=None):
    """Refuse a report that is not one a run of this version writes.

    Checks it as it would be read (`RunReport.model_validate`), whatever was
    changed after it was built: its structure, and that every file it names
    lies in the run's folder. Where `request` is given, the report must answer
    it. A complete report names itself among the files of its run. What the
    fields it found may hold is for whoever records them to check. Raises
    ValueError, also for a report of the wrong structure (a list where a dict
    belongs, say).
    """
    try:
        if request is not None and (
            report.target != request.target
            or report.task_id != request.task_id
            or report.measurement != request.measurement
        ):
            raise ValueError(
                "A run report does not answer the request it was read for."
            )
        checked = RunReport.model_validate(report.model_dump(warnings=False))
    except (TypeError, AttributeError, KeyError) as exc:
        raise ValueError(
            f"A run report is malformed: {exc or type(exc).__name__}"
        ) from exc
    if checked.result is None or RESULT_FILENAME not in [
        item["filename"] for item in checked.result.run_files
    ]:
        raise ValueError("A run report does not name itself.")
