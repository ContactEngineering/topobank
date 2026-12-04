"""What an inspection is given and what it hands back.

`InspectionParameters` and `InspectionResult` survive JSON, so that the two
halves of processing a measurement, inspecting its file and recording what was
found, can run in different processes.
"""

import dataclasses
import datetime
from typing import Any, Dict, Optional, Tuple

from .steps import DEFAULT_STEPS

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
        }

    @classmethod
    def from_dict(cls, data):
        return cls(
            fields=dict(data.get("fields", {})),
            derived=dict(data.get("derived", {})),
            complete=bool(data.get("complete", False)),
            version=data.get("version"),
        )

    def written_files(self):
        """Every file the steps of this result wrote."""
        return [
            item
            for entry in self.derived.values()
            if isinstance(entry, dict)
            for item in entry.get("files") or []
        ]

    def written_keys(self):
        """Storage keys of every derived file this result references."""
        return [item["key"] for item in self.written_files()]
