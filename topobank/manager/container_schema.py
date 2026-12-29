"""
Pydantic schema for the surface-container metadata file.

A surface container is a ZIP archive bundling one or more digital surface twins
(surfaces), each holding any number of topography measurements, together with
their data files and a single metadata file.

There is exactly one source of truth for that metadata: ``index.json``. It is
written by :func:`topobank.manager.export_zip.export_container_zip` and read
back by :func:`topobank.manager.import_zip.import_container_zip`. Archives
produced by older versions of TopoBank stored the same structure as a YAML file
named ``meta.yml``; those are still accepted on import (see
:func:`topobank.manager.import_zip.load_container_metadata`).

Serialization rule
-------------------
``index.json`` is produced with ``model_dump(by_alias=True, exclude_none=True)``:
any field whose value is ``None`` is omitted entirely. In particular the
``orcid`` of an author, the ``squeezed-netcdf`` data file and the
``attachments`` of a surface or topography are only written when present.
"""

import math
from datetime import date
from typing import Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator

#: Canonical name of the metadata file inside a container archive.
CONTAINER_METADATA_FILENAME = "index.json"
#: Name of the legacy YAML metadata file written by older TopoBank versions.
LEGACY_METADATA_FILENAME = "meta.yml"

# Defaults applied when importing older or partial containers. These mirror the
# database defaults of the corresponding model fields, so a container that omits
# an optional attribute imports the same way it would have been created.
DEFAULT_FILL_UNDEFINED_DATA_MODE = "do-not-fill"
DEFAULT_DETREND_MODE = "center"
DEFAULT_MEASUREMENT_DATE = date(1970, 1, 1)


class CreatedBy(BaseModel):
    """Author of a surface or topography."""

    name: str
    orcid: Optional[str] = None


class PropertyMeta(BaseModel):
    """A single custom key/value property attached to a surface."""

    name: str
    # An export writes a number that is not finite (NaN, an infinity) as null
    value: Optional[Union[str, int, float]]
    unit: Optional[str] = None

    @property
    def has_value(self):
        """Whether there is a value to import: not null, NaN or an infinity
        (which older exports wrote as such). An import skips the property
        otherwise."""
        if self.value is None:
            return False
        return not isinstance(self.value, float) or math.isfinite(self.value)


class PublicationMeta(BaseModel):
    """Publication information, present only for published surfaces."""

    url: str
    license: str
    authors: str
    version: int
    date: str
    doi_url: str = ""
    doi_state: str = ""

    @field_validator("date", mode="before")
    @classmethod
    def _stringify(cls, value):
        # YAML may parse an ISO date into a ``datetime``/``date`` object.
        return value if value is None else str(value)


class InstrumentMeta(BaseModel):
    """Instrument used to acquire a measurement."""

    name: Optional[str] = None
    type: Optional[str] = None
    parameters: dict = Field(default_factory=dict)


class DatafileMeta(BaseModel):
    """References to the data files of a single measurement inside the archive."""

    model_config = ConfigDict(populate_by_name=True)

    #: Original data file as uploaded by the user.
    original: str
    #: Optional NetCDF 3 file with preprocessed ("squeezed") data.
    squeezed_netcdf: Optional[str] = Field(default=None, alias="squeezed-netcdf")


class AttachmentMeta(BaseModel):
    """A file attached to a surface or topography."""

    #: Name of the file in the attachments folder of the surface or topography.
    filename: str
    #: Path of the file inside the archive.
    file: str
    #: Free-text annotation supplied by whoever attached the file.
    note: Optional[str] = None


class TopographyMeta(BaseModel):
    """Metadata of a single topography measurement."""

    model_config = ConfigDict(populate_by_name=True)

    name: str
    datafile: DatafileMeta
    size: list[float]
    # The lateral unit is normally always set, but older archives occasionally
    # omit it; keep it optional so they still import (as the legacy code did).
    unit: Optional[str] = None
    data_source: int = 0
    has_undefined_data: Optional[bool] = None
    # Fraction of undefined data points, in [0, 1]. Exported for information;
    # like `has_undefined_data` it is recomputed on import, when the measurement
    # is inspected.
    undefined_data_fraction: Optional[float] = None
    fill_undefined_data_mode: str = DEFAULT_FILL_UNDEFINED_DATA_MODE
    detrend_mode: str = DEFAULT_DETREND_MODE
    is_periodic: bool = False
    created_by: Optional[CreatedBy] = None
    # Absent -> default; explicit null is kept (older measurements may lack a
    # date), matching the previous import behavior.
    measurement_date: Optional[date] = DEFAULT_MEASUREMENT_DATE
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    instrument: Optional[InstrumentMeta] = None
    # Whether the data is raw or post-processed (`Topography.DATA_HISTORY_CHOICES`);
    # absent where unknown, and in containers written before it existed.
    data_history: Optional[str] = None
    # How the data was processed, as its data file says
    # (`Topography.detected_data_history`, `Topography.data_processing_steps`);
    # absent where unknown. Determined anew when the data file is inspected.
    detected_data_history: Optional[str] = None
    data_processing_steps: Optional[list] = None
    # Only written when the height scale is editable, i.e. not already encoded
    # in the data file itself (see GH 718).
    height_scale: Optional[float] = None
    # Files attached to the measurement; absent in older archives and when the
    # measurement has none.
    attachments: Optional[list[AttachmentMeta]] = None


class SurfaceMeta(BaseModel):
    """Metadata of a single digital surface twin and its measurements."""

    name: str
    category: Optional[str] = None
    created_by: Optional[CreatedBy] = None
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    is_published: bool = False
    publication: Optional[PublicationMeta] = None
    properties: Optional[list[PropertyMeta]] = None
    topographies: list[TopographyMeta] = Field(default_factory=list)
    # Files attached to the surface; absent in older archives and when the
    # surface has none.
    attachments: Optional[list[AttachmentMeta]] = None


class ContainerMeta(BaseModel):
    """Top-level schema of a container's ``index.json`` (or legacy ``meta.yml``)."""

    versions: dict[str, str] = Field(default_factory=dict)
    surfaces: list[SurfaceMeta] = Field(default_factory=list)
    created_at: Optional[str] = None
    # Opaque, optional metadata that TopoBank carries through verbatim without
    # interpreting it. It lets plugins (e.g. the SDS API, which owns training
    # groups) attach extra container-level information; members referenced
    # therein are expected to be indices into ``surfaces``.
    extra: Optional[dict] = None

    @field_validator("created_at", mode="before")
    @classmethod
    def _stringify(cls, value):
        # YAML may parse the timestamp into a ``datetime`` object.
        return value if value is None else str(value)
