"""The contract of processing a measurement: what a run is given and what it
hands back.

A run (`handler.run`) is given a `ProcessingRequest`, which holds the
`InspectionParameters`, and hands back a `RunReport`, which holds the
`InspectionResult`. It leaves a `DerivedIndex` in the folder it wrote. All of
them survive JSON, so that the two halves of processing a measurement,
inspecting its file and recording what was found, can run in different
processes. A `MeasurementRef` hands a reader without database access what it
needs to read a measurement as topobank does.
"""

import dataclasses
import datetime
import hashlib
import json
import posixpath
import re
from typing import Any, Dict, List, Optional, Tuple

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


#
# Parameters and result
#


@dataclasses.dataclass(frozen=True)
class InspectionParameters:
    """What an inspection needs to know about a measurement besides its file.

    The measurement's own values (as the database holds them when processing is
    dispatched) and the deployment's settings that shape the derived files.
    `Topography.inspection_parameters` builds them.
    """

    # The measurement
    name: str
    filename: str
    data_source: Optional[int]
    size_x: Optional[float]
    size_y: Optional[float]
    unit: Optional[str]
    height_scale: Optional[float]
    is_periodic: Optional[bool]
    fill_undefined_data_mode: str
    detrend_mode: str
    instrument_name: str
    instrument_parameters: Dict[str, Any]
    #: The kind recorded on the measurement (`topobank.manager.kinds`); None
    #: before its first inspection, which determines it
    kind: Optional[str] = None

    # The deployment
    thumbnail_format: str = "jpeg"
    visualization_detrend_mode: Optional[str] = None
    reject_incomplete_metadata: bool = False
    #: The processing steps to run, by name or import path (`steps.resolve_step`)
    steps: Tuple[str, ...] = DEFAULT_STEPS
    #: Options of the steps, by step name
    step_options: Dict[str, Dict[str, Any]] = dataclasses.field(default_factory=dict)

    @property
    def is_metadata_complete(self):
        """Whether there is everything needed to actually read the file."""
        return (
            self.size_x is not None
            and self.unit is not None
            and self.height_scale is not None
        )

    def to_dict(self):
        data = dataclasses.asdict(self)
        data["steps"] = list(self.steps)
        return data

    def digest(self):
        """A stable hash over all fields: two runs with the same digest were
        given the same measurement and the same settings. Values that compare
        equal hash equal: a size of `1` as one of `1.0`, a tuple as a list."""
        return hashlib.sha256(
            json.dumps(_canonical(self.to_dict()), sort_keys=True, default=str).encode()
        ).hexdigest()

    #: The fields the heights a reader returns depend on: what the squeezed
    #: datafile is written with (`data_digest`). The raw file is not among them:
    #: a measurement's data file is set when it is created and never replaced.
    DATA_FIELDS = (
        "kind",
        "data_source",
        "size_x",
        "size_y",
        "unit",
        "height_scale",
        "is_periodic",
        "fill_undefined_data_mode",
        "detrend_mode",
    )

    def data_digest(self):
        """A stable hash over the fields the heights depend on (`DATA_FIELDS`):
        files written with the same data digest hold the same heights, whatever
        the measurement is called and whichever images the deployment wants."""
        data = {name: getattr(self, name) for name in self.DATA_FIELDS}
        return hashlib.sha256(
            json.dumps(_canonical(data), sort_keys=True, default=str).encode()
        ).hexdigest()

    @classmethod
    def from_dict(cls, data):
        data = dict(data)
        if "steps" in data:
            data["steps"] = tuple(data["steps"])
        return cls(**data)


@dataclasses.dataclass
class InspectionResult:
    """What an inspection found, and the derived files it wrote.

    `fields` holds the measurement's fields the inspection determined, by name;
    a field it did not determine is absent, and the measurement keeps its value.

    `derived` holds, for each processing step that ran, by the step's name,
    `{"version", "required", "files"}` with the files it wrote (each
    `{"filename", "key", "size"}`, `filename` being its name in the derived
    folder), or `{"version", "required", "error"}` where the step failed and the
    measurement is left without its files.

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

    `data_digest` is `InspectionParameters.data_digest()` of the same: what the
    heights in the files depend on. A squeezed datafile is current only if it
    is that of the measurement when the result is recorded (see
    `Topography.squeezed_current`). None where unknown.

    `complete` tells whether the steps that ran are all the measurement has: true
    for an inspection, whose derived folder then holds exactly the files of
    `derived`; false when single steps were rerun, in which case the files of the
    other steps are kept. An inspection that found the metadata incomplete runs
    no step, and changes no derived file.
    """

    fields: Dict[str, Any] = dataclasses.field(default_factory=dict)
    derived: Dict[str, Any] = dataclasses.field(default_factory=dict)
    complete: bool = False
    version: int = RESULT_VERSION
    run_files: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    parameters_digest: Optional[str] = None
    data_digest: Optional[str] = None

    def to_dict(self):
        """The result in a form that survives JSON."""
        fields = dict(self.fields)
        date = fields.get("measurement_date")
        if isinstance(date, (datetime.date, datetime.datetime)):
            fields["measurement_date"] = date.isoformat()
        if "channel_names" in fields:
            fields["channel_names"] = [list(c) for c in fields["channel_names"]]
        return {
            "version": self.version,
            "fields": fields,
            "derived": self.derived,
            "complete": self.complete,
            "run_files": self.run_files,
            "parameters_digest": self.parameters_digest,
            "data_digest": self.data_digest,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            fields=dict(data.get("fields", {})),
            derived=dict(data.get("derived", {})),
            complete=bool(data.get("complete", False)),
            version=data.get("version"),
            run_files=list(data.get("run_files") or []),
            parameters_digest=data.get("parameters_digest"),
            data_digest=data.get("data_digest"),
        )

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


@dataclasses.dataclass(frozen=True)
class ProcessingRequest:
    """What a run needs: which data file to read, with which parameters, and
    the folder its files go to.

    `source` is the storage key of the data file and `target` the storage
    folder of the run, which no other run writes to. `task_id` and
    `measurement` identify the run and its measurement to whoever records the
    report; the run itself only hands them back.
    """

    source: str
    target: str
    parameters: InspectionParameters
    task_id: Optional[str] = None
    measurement: Optional[int] = None
    version: int = REQUEST_VERSION

    def __post_init__(self):
        if self.version != REQUEST_VERSION:
            raise ValueError(
                f"Cannot run a processing request of version {self.version}; "
                f"this is version {REQUEST_VERSION}."
            )
        if not isinstance(self.source, str) or not self.source:
            raise ValueError("A processing request names the key of its data file.")
        if not _is_folder(self.target):
            raise ValueError(
                f"'{self.target}' is not a storage folder a run can write to."
            )

    def to_dict(self):
        return {
            "version": self.version,
            "task_id": self.task_id,
            "measurement": self.measurement,
            "source": self.source,
            "target": self.target,
            "parameters": self.parameters.to_dict(),
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            source=data["source"],
            target=data["target"],
            parameters=InspectionParameters.from_dict(data["parameters"]),
            task_id=data.get("task_id"),
            measurement=data.get("measurement"),
            version=data.get("version"),
        )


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


@dataclasses.dataclass
class RunReport:
    """What a run hands back, and stores as `RESULT_FILENAME` in its folder.

    `result` holds what the inspection found and the files the run wrote.
    `error` is None, or `{"exception_class_path", "message", "traceback"}` of
    the error that failed the run: `result` then holds the fields found up to
    then, and no derived files. `exception` is that error itself, for a caller
    in the same process; it does not survive JSON.
    """

    target: str
    result: InspectionResult = dataclasses.field(default_factory=InspectionResult)
    error: Optional[Dict[str, Any]] = None
    task_id: Optional[str] = None
    measurement: Optional[int] = None
    version: int = REPORT_VERSION
    exception: Optional[BaseException] = dataclasses.field(
        default=None, repr=False, compare=False
    )

    @property
    def failed(self):
        return self.error is not None

    def to_dict(self):
        return {
            "version": self.version,
            "task_id": self.task_id,
            "measurement": self.measurement,
            "target": self.target,
            "result": self.result.to_dict(),
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            target=data.get("target"),
            result=InspectionResult.from_dict(data.get("result") or {}),
            error=data.get("error"),
            task_id=data.get("task_id"),
            measurement=data.get("measurement"),
            version=data.get("version"),
        )


@dataclasses.dataclass
class DerivedIndex:
    """The index of a derived folder, stored in it as `INDEX_FILENAME`.

    `files` lists the folder's files, each `{"filename", "key", "size",
    "step"}` with the name of the step that wrote it. `steps` holds, by step
    name, `{"version", "required"}` and, for a step that failed, its `"error"`.
    `parameters_digest` is the digest of the parameters the files were written
    with (`InspectionResult.parameters_digest`), and `written_at` when the run
    finished (UTC, ISO 8601).
    """

    files: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    steps: Dict[str, Dict[str, Any]] = dataclasses.field(default_factory=dict)
    parameters_digest: Optional[str] = None
    written_at: Optional[str] = None
    version: int = INDEX_VERSION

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

    def to_dict(self):
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data):
        if data.get("version") != INDEX_VERSION:
            raise ValueError(
                f"Cannot read a folder index of version {data.get('version')}; "
                f"this is version {INDEX_VERSION}."
            )
        return cls(
            files=list(data.get("files") or []),
            steps=dict(data.get("steps") or {}),
            parameters_digest=data.get("parameters_digest"),
            written_at=data.get("written_at"),
        )


#: What a step may be called (as topobank records it)
_STEP_NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")

#: The longest version a processing step may be recorded with (see
#: `steps.step_version`)
MAX_STEP_VERSION_LENGTH = 64


def is_folder_filename(filename):
    """Whether `filename` names a file in a folder: a relative path without a
    backslash and without an empty, `.` or `..` segment."""
    return (
        isinstance(filename, str)
        and 0 < len(filename) <= MAX_FILENAME_LENGTH
        and "\\" not in filename
        and all(segment not in ("", ".", "..") for segment in filename.split("/"))
    )


def _is_file_entry(item, folder):
    return (
        isinstance(item, dict)
        and is_folder_filename(item.get("filename"))
        and isinstance(item.get("key"), str)
        and "\\" not in item["key"]
        and posixpath.normpath(item["key"]) == item["key"]
        and item["key"].startswith(f"{folder}/")
        and (
            item.get("size") is None
            or (isinstance(item["size"], int) and item["size"] >= 0)
        )
    )


def validate_report(report, request=None):
    """Refuse a report that is not one a run of this version writes.

    Checks its structure, and that every file it names lies in the run's
    folder: that of `request`, where given, which must then be the request the
    report answers. What the fields it found may hold is for whoever records
    them to check. Raises ValueError, also for a report of the wrong
    structure (a list where a dict belongs, say).
    """
    try:
        _validate_report(report, request)
    except (TypeError, AttributeError, KeyError) as exc:
        raise ValueError(
            f"A run report is malformed: {exc or type(exc).__name__}"
        ) from exc


def _validate_report(report, request):
    if report.version != REPORT_VERSION:
        raise ValueError(
            f"Cannot read a run report of version {report.version}; this is "
            f"version {REPORT_VERSION}."
        )
    if request is not None and (
        report.target != request.target
        or report.task_id != request.task_id
        or report.measurement != request.measurement
    ):
        raise ValueError("A run report does not answer the request it was read for.")
    if not _is_folder(report.target):
        raise ValueError(f"A run report names the folder {report.target!r}.")
    result = report.result
    if result.version != RESULT_VERSION:
        raise ValueError(
            f"Cannot read an inspection result of version {result.version}; this "
            f"is version {RESULT_VERSION}."
        )
    unknown = set(result.fields) - set(INSPECTED_FIELDS)
    if unknown:
        raise ValueError(
            f"An inspection result may not set {', '.join(sorted(unknown))}."
        )
    if not (
        result.parameters_digest is None or isinstance(result.parameters_digest, str)
    ):
        raise ValueError("An inspection result has a malformed parameters digest.")
    if not (result.data_digest is None or isinstance(result.data_digest, str)):
        raise ValueError("An inspection result has a malformed data digest.")
    if report.error is not None:
        if not (
            isinstance(report.error, dict)
            and isinstance(report.error.get("exception_class_path"), str)
            and isinstance(report.error.get("message"), str)
            and isinstance(report.error.get("traceback"), str)
        ):
            raise ValueError("A run report has a malformed error.")
        if result.derived or result.complete:
            raise ValueError("A run that failed hands back no derived files.")
    for name, entry in result.derived.items():
        if not (
            isinstance(name, str)
            and _STEP_NAME.fullmatch(name)
            and isinstance(entry, dict)
            and isinstance(entry.get("version"), str)
            and len(entry["version"]) <= MAX_STEP_VERSION_LENGTH
            and isinstance(entry.get("required", False), bool)
            and (
                isinstance(entry.get("files"), list)
                != isinstance(entry.get("error"), str)
            )
            and all(
                _is_file_entry(item, report.target)
                and item["filename"] not in RUN_FILENAMES
                for item in entry.get("files") or []
            )
        ):
            raise ValueError(f"A run report has a malformed entry for step {name!r}.")
    if not (
        isinstance(result.run_files, list)
        and all(
            _is_file_entry(item, report.target) and item["filename"] in RUN_FILENAMES
            for item in result.run_files
        )
    ):
        raise ValueError("A run report names malformed files of the run.")
    files = result.written_files()
    for what in ("filename", "key"):
        values = [item[what] for item in files]
        if len(set(values)) < len(values):
            raise ValueError(f"A run report names a {what} twice.")
    if RESULT_FILENAME not in [item["filename"] for item in result.run_files]:
        raise ValueError("A run report does not name itself.")
    if (INDEX_FILENAME in [item["filename"] for item in result.run_files]) != bool(
        result.derived
    ):
        raise ValueError("A folder has an index if, and only if, a step ran.")
