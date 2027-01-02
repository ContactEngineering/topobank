"""
Basic models for the web app for handling topography data.
"""

import itertools
import json
import logging
import posixpath
from collections import defaultdict
from copy import deepcopy
from typing import Any, List
from uuid import UUID, uuid4

import django.dispatch
import django_tagulous.models as tm
import numpy as np
import pydantic
from botocore.exceptions import ClientError
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.indexes import GinIndex
from django.contrib.postgres.search import SearchVector, SearchVectorField
from django.core.exceptions import (
    ImproperlyConfigured,
    PermissionDenied,
    ValidationError,
)
from django.core.files import File
from django.core.files.storage import default_storage
from django.core.validators import MinValueValidator
from django.db import models, transaction
from django.db.models import Case, F, Q, Value, When
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from SurfaceTopography.Container.SurfaceContainer import SurfaceContainer
from SurfaceTopography.IO import ReaderBase
from SurfaceTopography.Support.UnitConversion import length_units
from topobank_file_processing.data_history import (
    normalize_data_history,
    normalize_processing_steps,
)
from topobank_file_processing.files import (
    RUN_FILENAMES,
    SQUEEZED_DATAFILE_FORMAT,
    SQUEEZED_FILENAME,
    THUMBNAIL_STEM,
)
from topobank_file_processing.handler import run
from topobank_file_processing.inspection import missing_derived_files, run_step
from topobank_file_processing.kinds import (
    UnknownMeasurementKindError,
    adapter_of_data,
    get_adapter,
)
from topobank_file_processing.metadata import bandwidth_fields
from topobank_file_processing.readers import (
    get_topography_reader,
    instrument_info,
    instrument_parameters_model,
    read_topography,
)
from topobank_file_processing.rendering import visualization_topography
from topobank_file_processing.schemas import (
    DETREND_MODES,
    FILL_UNDEFINED_DATA_MODE_NOFILLING,
    INSPECTED_FIELDS,
    INSTRUMENT_TYPE_CONTACT_BASED,
    INSTRUMENT_TYPE_MICROSCOPE_BASED,
    INSTRUMENT_TYPE_UNDEFINED,
    SCAN_LINE_DETREND_MODES,
    InspectionParameters,
    InspectionResult,
    MeasurementRef,
    ProcessingRequest,
    RunReport,
    validate_report,
)
from topobank_file_processing.steps import (
    BUILTIN_STEPS,
    SqueezedStep,
    resolve_steps,
    step_version,
)
from topobank_file_processing.storage import FolderWriter

from ..authorization import get_permission_model
from ..authorization.mixins import PermissionMixin
from ..authorization.models import (
    AuthorizedManager,
    SurfaceTopographyManager,
    ViewEditFull,
)
from ..exceptions import TaskBackendError
from ..files.missing import missing_file_guard, report_missing_file
from ..files.models import Manifest, ManifestSet
from ..settings import defaults
from ..taskapp.models import TaskRun, TaskStateModel
from ..taskapp.utils import in_celery_worker_process, run_task
from ..utils.timer import Timer
from .storage import DjangoStorage, delete_keys, list_keys

_log = logging.getLogger(__name__)

# Errors raised when a stored file has been deleted: the manifest row is gone,
# or the bytes are (FileSystemStorage raises FileNotFoundError, S3 a ClientError).
_MISSING_FILE_ERRORS = (Manifest.DoesNotExist, FileNotFoundError, ClientError)


def _is_missing_file_error(exc) -> bool:
    if isinstance(exc, ClientError):
        code = str(exc.response.get("Error", {}).get("Code", ""))
        return code in ("404", "NoSuchKey", "NotFound")
    return isinstance(exc, _MISSING_FILE_ERRORS)


pre_refresh_cache = django.dispatch.Signal()
# Sent with `surface` when one of its measurements is soft-deleted or restored
# on its own (not together with the dataset): what the dataset's analyses are
# computed from has changed.
measurements_changed = django.dispatch.Signal()


class RestoreError(Exception):
    """A deleted dataset or measurement cannot be restored."""


def permanent_deletion_time(deleted_at):
    """When an item deleted at `deleted_at` is removed for good by the
    custodian (after ``TOPOBANK_DELETE_DELAY``), or None if it is not deleted."""
    if deleted_at is None:
        return None
    return deleted_at + settings.TOPOBANK_DELETE_DELAY


def _restore_results(results, deleted_at):
    """Undelete the workflow results among `results` that were deleted together
    with their container, i.e. carry its exact `deleted_at`.

    Topobank itself never marks results as deleted: deleting a dataset or
    measurement leaves its results unmarked, hidden with their subject. The
    marks come from applications built on topobank that delete containers of
    results along with them (see topobank#1394); this undoes those."""
    from ..analysis.models import WorkflowResult

    pks = list(
        results.filter(deleted_at=deleted_at).values_list("pk", flat=True).distinct()
    )
    if pks:
        WorkflowResult.objects.filter(pk__in=pks).update(
            deleted_at=None, deleted_by=None
        )


MAX_LENGTH_DATAFILE_FORMAT = (
    15  # some more characters than currently needed, we may have sub formats in future
)


def _visualization_detrend_mode():
    return getattr(
        settings,
        "TOPOBANK_VISUALIZATION_DETREND_MODE",
        defaults.TOPOBANK_VISUALIZATION_DETREND_MODE,
    )


def processing_storage_prefix():
    """The folder under which inspections write derived files, one folder per
    measurement and run (see `Topography.processing_folder`)."""
    prefix = getattr(
        settings,
        "TOPOBANK_PROCESSING_STORAGE_PREFIX",
        defaults.TOPOBANK_PROCESSING_STORAGE_PREFIX,
    ).strip("/")
    if not prefix or not _confined_key(f"{prefix}/x", prefix):
        raise ImproperlyConfigured(
            "TOPOBANK_PROCESSING_STORAGE_PREFIX must be a folder name such as "
            "'derived'."
        )
    return prefix


def _confined_key(key, prefix):
    """Whether `key` is a storage key under the folder `prefix`.

    The storage normalizes a key before it uses it (django-storages turns `\\`
    into `/` after `normpath`), so a key is trusted only as it would be used:
    no backslash, no leading slash, and no empty, `.` or `..` segment, and then
    under `prefix`.
    """
    return (
        isinstance(key, str)
        and "\\" not in key
        and not key.startswith("/")
        and posixpath.normpath(key) == key
        and key.startswith(f"{prefix}/")
    )


def _run_id(task_id):
    """`task_id` as the id of a run, or a ValueError if it is none."""
    try:
        return str(UUID(str(task_id)))
    except ValueError:
        raise ValueError(f"'{task_id}' is not the id of a run.") from None


def error_reason(exc):
    """Why `exc` was raised, in one line: for a `pydantic.ValidationError`
    each error with where it was found, without the input."""
    if isinstance(exc, pydantic.ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'value'}: "
            f"{error['msg']}"
            for error in exc.errors()
        )
    return str(exc) or type(exc).__name__


class _RunIdentity(pydantic.BaseModel):
    """The run a report answers, read on its own: checked where the run is
    looked up (`_run_id`, `Topography.record_report`)."""

    model_config = pydantic.ConfigDict(extra="ignore")

    task_id: Any = None
    measurement: Any = None


def _decode_report(report):
    """`report` (a `RunReport`, or its dict) as a `RunReport`, and why it
    cannot be read, or None.

    A dict that is no report still names its run, if it does: decoded as only
    the identity of that run (`_RunIdentity`), so that recording it fails the
    run.
    """
    if not isinstance(report, dict):
        return report, None
    identity = _RunIdentity.model_validate(report)
    try:
        return RunReport.model_validate(report), None
    except ValueError as exc:
        return identity, error_reason(exc)


def _validate_inspection_result(result, prefix):
    """Refuse a result this code did not write or that points outside `prefix`.

    A result may come back from another process, so it is checked before any of
    it reaches the database: a field outside what an inspection determines, or a
    file outside the inspections' storage prefix, could otherwise overwrite any
    field or make a manifest of (and later delete) any stored object.

    Its version, the fields it may set and the shape of its files are checked as
    the contract has them, by validating it anew (`InspectionResult`): it may
    have been changed since it was built. What only the database knows is
    checked here: that its step versions fit their records, and that its files
    lie under `prefix`. Returns the result as validated, which is what is
    recorded.
    """
    result = InspectionResult.model_validate(result.model_dump(warnings=False))
    for name, entry in result.derived.items():
        if len(entry["version"]) > ProcessingStepRecord.VERSION_LENGTH:
            raise ValueError(
                f"An inspection result has a malformed entry for step {name!r}."
            )
    for key in result.written_keys():
        if not _confined_key(key, prefix):
            raise ValueError(
                f"An inspection result references '{key}', which is not under "
                f"'{prefix}/'."
            )
    return result


def _inspected_value(field, value):
    """`value` of `field` as an inspection result holds it, as Python."""
    if field.name == "detected_data_history":
        # A history this version does not know is not known
        return normalize_data_history(value)
    if field.name == "data_processing_steps":
        # What a file says, in the shape that is stored and shown
        return normalize_processing_steps(value)
    if isinstance(field, models.DateField) and isinstance(value, str):
        # A date the file gives with a time of day, as it came through JSON
        value = parse_datetime(value) or value
    return field.to_python(value)


def _same_value(field, a, b):
    """Whether two values of `field` are the same once stored: a JSON value
    comes back from the database with lists for tuples."""
    if isinstance(field, models.JSONField):
        return json.dumps(a, sort_keys=True, default=str) == json.dumps(
            b, sort_keys=True, default=str
        )
    return a == b


def _snapshot(value):
    """`value`, copied if it is a JSON value that can be edited in place."""
    return deepcopy(value) if isinstance(value, (dict, list)) else value


def _validate_inspected_values(result):
    """Refuse values an inspection could not have found.

    For a result from another process: each value must be one its field accepts.
    The measurement's channel must be one of the channels found. Checked where
    such a result comes in (`Topography.record_report`); what an
    inspection in this process found is recorded as the reader reported it.
    """
    for name, value in result.fields.items():
        if name not in INSPECTED_FIELDS:
            raise ValueError(f"An inspection result may not set {name}.")
        field = Topography._meta.get_field(name)
        try:
            value = _inspected_value(field, value)
            if value is None:
                # Not found (the height of a line scan, say)
                if not field.null:
                    raise ValidationError("This field cannot be null.")
                continue
            if isinstance(field, models.JSONField) and value in ({}, []):
                # No instrument parameters, say: empty, not missing
                continue
            if name == "kind":
                get_adapter(value)
            elif name == "unit":
                # Any length unit a reader may report, not only those offered
                # for entry (as `refresh_cache` would store it)
                if value not in length_units:
                    raise ValidationError(f"'{value}' is no length unit.")
            else:
                # Choices and blank
                field.validate(value, None)
            field.run_validators(value)
        except ValidationError as exc:
            raise ValueError(
                f"An inspection result has an invalid {name}: {exc.messages}"
            ) from exc
        except UnknownMeasurementKindError as exc:
            raise ValueError(f"An inspection result has an invalid kind: {exc}") from exc
        except TypeError as exc:
            # A value of a type the field cannot take (a number for a date, say)
            raise ValueError(f"An inspection result has an invalid {name}: {exc}") from exc
    data_source = result.fields.get("data_source")
    channels = result.fields.get("channel_names")
    if channels is not None and not isinstance(channels, (list, tuple)):
        raise ValueError("An inspection result has channel names that are no list.")
    if data_source is not None and channels is None:
        raise ValueError("An inspection result reads a channel without naming them.")
    if data_source is not None:
        if not 0 <= int(data_source) < len(channels):
            raise ValueError(
                f"An inspection result reads channel {data_source} of a file with "
                f"{len(channels)} channels."
            )


def _unreferenced(model, pks):
    """The rows `pks` of `model` that no other row references (the files a
    folder holds aside). A manifest in a folder that is referenced, such as a
    measurement's derived folder, counts as referenced."""
    queryset = model.objects.filter(pk__in=pks)
    for rel in model._meta.related_objects:
        if rel.related_model is Manifest and rel.field.name == "folder":
            continue
        queryset = queryset.filter(**{f"{rel.name}__isnull": True})
    if model is Manifest:
        queryset = queryset.filter(
            Q(folder__isnull=True)
            | Q(folder__in=_unreferenced(ManifestSet, queryset.values("folder_id")))
        )
    return queryset


def _processing_folder(owner, run):
    """The folder of run `run` of the measurement `owner` (its id, or "new")."""
    return f"{processing_storage_prefix()}/{owner}/{run}"


def _queue_clean_up_run(work_left):
    """Queue `Topography.clean_up_run` for `work_left` as a Celery task.

    The default `clean_up` of `Topography.record_report`. Cleans up right
    here instead if the task cannot be queued, rather than leave the files.
    """
    from .tasks import clean_up_processing_run

    try:
        clean_up_processing_run.delay(work_left)
    except Exception:
        _log.exception(
            "Could not queue the clean-up after run %s of topography %s; "
            "cleaning up now.",
            work_left["task_id"],
            work_left["topography"],
        )
        Topography.clean_up_run(work_left)


def _delete_all(objs):
    """Delete manifests or folders, logging rather than raising a failure."""
    for obj in objs:
        try:
            obj.delete()
        except Exception as exc:  # deleting is cleanup; never fail on it
            _log.warning("Could not delete derived file %s: %s", obj, exc)


class ThumbnailGenerationException(Exception):
    """Failure while generating thumbnails for a topography."""

    def __init__(self, topo, message):
        self._topo = topo
        self._message = message

    def __str__(self):
        return self._message


class SqueezedDatafileGenerationException(ThumbnailGenerationException):
    """Failure while generating squeezed data files for a topography."""

    pass


class PyramidGenerationException(ThumbnailGenerationException):
    """Failure while generating the height pyramid for a topography."""

    pass


class TopobankLazySurfaceContainer(SurfaceContainer):
    """Wraps a `Surface` with lazy loading of topography data"""

    def __init__(self, surface, **kwargs):
        self._surface = surface
        self._topographies = self._surface.topography_set.all()
        self._kwargs = kwargs

    def __len__(self):
        return len(self._topographies)

    def __getitem__(self, item):
        return self._topographies[item].read(**self._kwargs)


class SubjectMixin:
    """Extra methods common to all instances which can be subject to an analysis."""

    # This is needed for objects to be able to serve as subjects
    #     for analysis, because some template code uses this.
    # Probably this could be made faster by caching the result.
    # Not sure whether this should be done at compile time.
    @classmethod
    def get_content_type(cls):
        """Returns ContentType for own class."""
        return ContentType.objects.get_for_model(cls)

    @classmethod
    def get_subject_type(cls):
        """Returns a human readable name for this subject type."""
        return cls._meta.model_name

    def is_shared(self, user) -> bool:
        """Returns True, if this subject is shared with a given user.

        Always returns True if user is the creator of the related surface.

        :param user: User to test
        :return: True or False
        """
        raise NotImplementedError()

    def get_related_surfaces(self):
        """Returns a list of related surfaces. This can be either the parent
        surface (for a topography), the child surfaces (for a tag), or the
        surface itself (for a surface).

        Returns
        -------
        surfaces : list of Surface
            The surfaces that are related to this object.
        """
        raise NotImplementedError()


class Tag(tm.TagTreeModel, SubjectMixin):
    """This is the common tag model for surfaces and topographies."""

    _user = None

    # TODO: Make this work with permission mixin
    def authorize_user(
        self,
        user=None,
        access_level: ViewEditFull = "view",
        permissions=None,
    ):
        if access_level != "view":
            raise PermissionDenied(
                f"Cannot elevate permission to '{access_level}' because tags are not "
                "editable."
            )
        if user is not None:
            if permissions is not None:
                raise RuntimeError(
                    "Can authorize with either user name or permission set, not both."
                )
            self._user = user
        elif permissions is not None:
            users = permissions.get_users()
            if len(users) == 0:
                raise RuntimeError(
                    "Trying to authorize with permission set that has no users."
                )
            elif len(users) > 1:
                raise PermissionError(
                    "Trying to authorize with permission set with more than one user."
                )
            self._user, _ = users[0]
        else:
            raise RuntimeError("Need user name or permission set to authorize.")

    def is_shared(self, user) -> bool:
        return True  # Tags are generally shared, but the surfaces may not

    def get_authorized_user(self):
        return self._user

    def get_related_surfaces(self):
        """Return all surfaces with exactly this tag"""
        if self._user is None:
            raise PermissionError(
                "Cannot return surfaces belonging to a tag because "
                "no user was specified. Use `authorize_user` "
                "to restrict user permissions."
            )
        return Surface.objects.for_user(self._user).filter(tags=self.id)

    def get_children(self) -> List[str]:
        def make_child(tag_name):
            tag_suffix = tag_name[len(self.name) + 1:]
            name, rest = (tag_suffix + "/").split("/", maxsplit=1)
            return f"{self.name}/{name}"

        if self._user is None:
            raise PermissionError(
                "Cannot return children of a tag because "
                "no user was specified. Use `authorize_user` "
                "to restrict user permissions."
            )
        all_tags = set(
            itertools.chain.from_iterable(
                Surface.objects.for_user(self._user)
                .filter(tags__name__startswith=f"{self.name}/")
                .values_list("tags__name")
            )
        )
        return list(
            set(make_child(tag) for tag in all_tags if tag.startswith(f"{self.name}/"))
        )

    def get_descendant_surfaces(self):
        """Return all surfaces with exactly this tag or a descendant tag"""
        if self._user is None:
            raise PermissionError(
                "Cannot return surfaces belonging to a tag because "
                "no user was specified. Use `authorize_user` "
                "to restrict user permissions."
            )
        # Descendants are found by name, not by `path`: the path is built from
        # slugs, and slugs are not unique at the top level ("C++", "C#" and "C"
        # all have the path "c"), so it would also match the descendants of
        # another tag.
        return (
            Surface.objects.for_user(self._user)
            .filter(Q(tags=self) | Q(tags__name__startswith=f"{self.name}/"))
            .distinct()
        )

    def get_properties(self, kind=None):
        """
        Collects unique properties for a given tag based on the kind of property.

        Parameters
        ----------
        self : Tag
            The tag to collect unique properties for.
        kind : str, optional
            The kind of property to collect. Can be 'categorical', 'numerical', or None.
            If None, collects all properties. Default is None.

        Raises
        ------
        ValueError
            If the kind is not None, 'categorical', or 'numerical'.

        Returns
        -------
        property_values : dict
            Keys are property names and values are lists of property values for
            each surface related to the tag.
        property_infos : dict
            Keys are property names and values are either a list of categories for
            categorical properties or a dictionary with min and max values for
            numerical properties.
        """
        if kind not in [None, "categorical", "numerical"]:
            raise ValueError(f"Invalid value for kind: {kind}")

        nb_surfaces = len(self.get_descendant_surfaces())

        # Initialize a dictionary to collect all properties. The default value for
        # each property is a list of np.nan of length equal to the number of
        # surfaces.
        property_values = defaultdict(lambda: [np.nan] * nb_surfaces)
        categorical_properties = set()

        # Iterate over all surfaces related to the tag
        for i, surface in enumerate(self.get_descendant_surfaces()):
            # For each surface, iterate over all its properties
            for p in surface.properties.all():
                # If the property is categorical, add its name to the set of
                # categorical properties and set its value for the current surface
                if p.is_categorical:
                    categorical_properties.add(str(p.name))
                    if kind is None or kind == "categorical":
                        property_values[str(p.name)][i] = p.value
                # If the property is not categorical, set its value for the
                # current surface (np.nan if the value is None)
                elif kind is None or kind == "numerical":
                    property_values[str(p.name)][i] = (
                        np.nan if p.value is None else p.value
                    )

        # Initialize a dictionary to store additional information about each property
        property_infos = {}

        # For each property, if it's categorical, store its categories (excluding
        # np.nan). If it's numerical, store its min and max values.
        for key, values in property_values.items():
            if key in categorical_properties:
                property_infos[key] = {"categories": list(set(values) - set([np.nan]))}
            else:
                property_infos[key] = {
                    "min_value": np.nanmin(values),
                    "max_value": np.nanmax(values),
                }

        return property_values, property_infos


def flatten_for_search(s):
    """Prepare a name for full-text search.

    Replaces the separators '.' and '/' (common in file names and hierarchical
    tag names) with spaces so that the tokenizer splits them into words.
    """
    if s is None:
        return ""
    return s.replace(".", " ").replace("/", " ")


class Surface(PermissionMixin, models.Model, SubjectMixin):
    """
    A physical surface of a specimen.

    There can be many topographies (measurements) for one surface.
    """

    CATEGORY_CHOICES = [
        ("exp", "Experimental data"),
        ("sim", "Simulated data"),
        ("dum", "Dummy data"),
    ]

    LICENSE_CHOICES = [
        (k, settings.CC_LICENSE_INFOS[k]["option_name"])
        for k in ["cc0-1.0", "ccby-4.0", "ccbysa-4.0"]
    ]

    class Meta:
        ordering = ["name"]
        indexes = [
            # Index on name for ordering in list views
            models.Index(fields=['name'], name='surface_name_idx'),
            # Composite index for filtering and ordering
            # Used in: list queries with deleted_at filter
            models.Index(fields=['deleted_at', 'name'], name='surface_list_idx'),
            # Partial index for active (non-deleted) surfaces
            # Most common query: only show surfaces where deleted_at IS NULL
            # More efficient than full index since it excludes soft-deleted rows
            models.Index(
                fields=['name'],
                name='surface_active_name_idx',
                condition=Q(deleted_at__isnull=True)
            ),
            # Full-text search over the precomputed search document
            GinIndex(fields=['search_vector'], name='surface_search_idx'),
        ]

    #
    # Manager
    # Automatically filter out deleted surfaces in the default manager.
    #
    objects = SurfaceTopographyManager()
    #
    # We need to have a separate manager for all_objects, because the default manager is used for related fields,
    # and we don't want to include deleted objects there. The all_objects manager can be used for admin views and
    # for the lazy deletion mechanism.
    #
    all_objects = AuthorizedManager()

    #
    # Permissions
    #
    permissions = models.ForeignKey(
        getattr(settings, 'TOPOBANK_PERMISSION_MODEL', 'authorization.PermissionSet'),
        on_delete=models.CASCADE, null=True
    )

    #
    # Ownership
    #

    # `created_by` is only NULL if user is deleted after dataset has been created.
    # Custodian should NOT remove datasets with NULL created_by
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    # User who soft-deleted this dataset. NULL when it is not deleted, when the
    # deletion was a system operation, or for datasets deleted before this field
    # existed. Only meaningful while `deleted_at` is set.
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
        blank=True, related_name="+"
    )

    # `owned_by` is always an organization. The field is only NULL if
    # organization is deleted after dataset has been created.
    # Custodian should remove all datasets with NULL organization.
    owned_by = models.ForeignKey(
        getattr(settings, 'TOPOBANK_ORGANIZATION_MODEL', 'organizations.Organization'),
        on_delete=models.SET_NULL, null=True
    )

    #
    # Dataset metadata
    #
    name = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    category = models.CharField(
        max_length=3, choices=CATEGORY_CHOICES, null=True, blank=False
    )
    tags = tm.TagField(to=Tag)

    #
    # Full-text search: precomputed search document (see
    # `update_search_vector`), kept up to date by signal handlers in
    # `signals.py` and queried through a GIN index.
    #
    search_vector = SearchVectorField(null=True, editable=False)

    #
    # Time stamps
    #
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)
    # If deletion date is set, the datasets will be deleted after TOPOBANK_DELETE_DELAY
    deleted_at = models.DateTimeField(null=True)

    #
    # Version of the data
    #

    # The version of the dataset's data: incremented, in the same transaction,
    # wherever the data version of one of its measurements is (see
    # `Topography.data_version`) and where a measurement is added, removed or
    # restored (see `bump_data_version`). An analysis records the version it
    # was computed for and is out of date once that is not this one.
    # The default in the database is for the previous version of the code, which
    # inserts datasets without this column while a deployment is under way.
    data_version = models.PositiveIntegerField(
        db_default=1, default=1, editable=False
    )

    # When `data_version` was incremented last; null if never. The custodian
    # deletes an outdated analysis once its subject's data changed longer ago
    # than `TOPOBANK_ANALYSIS_DELETE_DELAY`.
    data_changed_at = models.DateTimeField(null=True, blank=True, editable=False)

    #
    # Attachments
    #
    attachments = models.ForeignKey(ManifestSet, on_delete=models.SET_NULL, null=True)

    # Columns a `save()` without `update_fields` leaves alone on an existing
    # row: incremented in the database only (see `bump_data_version`), so that
    # an instance loaded before cannot write a stale version back
    _OWNED_ELSEWHERE = frozenset(("data_version", "data_changed_at"))

    def __str__(self):
        s = f"Dataset '{self.name}'"
        if self.is_published:
            s += f" (version {self.publication.version})"
        return s

    @property
    def label(self):
        s = self.name
        if self.is_published:
            s += f" (version {self.publication.version})"
        return s

    def get_related_surfaces(self):
        return [self]

    def num_topographies(self):
        return self.topography_set.count()

    @staticmethod
    def lock_for_deletion(queryset):
        """Lock the datasets in `queryset`, in order of id, in the surrounding
        transaction, before they are deleted together with their measurements
        (see `Topography.lock_for_deletion`)."""
        list(
            Surface.all_objects.select_for_update()
            .filter(pk__in=queryset.values("pk"))
            .order_by("pk")
            .values_list("pk", flat=True)
        )

    @staticmethod
    def bump_data_version(*surface_ids):
        """Increment the data version of the datasets `surface_ids` (None is
        skipped), which outdates the analyses computed for the version before.

        Called where a measurement's data version is incremented, and where a
        measurement is added to a dataset, removed from it (deleted or marked
        for deletion) or restored: in the transaction that makes the change.
        Incremented in the database, so that concurrent changes each count.
        """
        ids = {pk for pk in surface_ids if pk is not None}
        if ids:
            Surface.all_objects.filter(pk__in=ids).update(
                data_version=F("data_version") + 1, data_changed_at=timezone.now()
            )

    def next_measurement_position(self):
        """The position of a measurement appended to this dataset."""
        last = Topography.all_objects.filter(surface=self).aggregate(
            last=models.Max("position")
        )["last"]
        return 0 if last is None else last + 1

    def set_measurement_order(self, measurements):
        """Store the order of the measurements of this dataset.

        The order decides how the measurements are listed, exported and plotted.
        Callers are responsible for checking that the user may edit the
        dataset.

        Parameters
        ----------
        measurements : list of Topography or int
            Every measurement of this dataset that is not deleted (instances
            or ids), each exactly once, in the new order.

        Raises
        ------
        ValueError
            If `measurements` are not exactly the measurements of this dataset.
        """
        ids = [getattr(m, "pk", m) for m in measurements]
        with transaction.atomic():
            # Reorders of the same dataset happen one after the other
            Surface.all_objects.select_for_update().filter(pk=self.pk).first()
            # Every measurement of the dataset in its current order, those
            # marked for deletion included
            places = list(
                Topography.all_objects.filter(surface=self)
                .order_by("position", "pk")
                .values_list("pk", "deleted_at")
            )
            current = [pk for pk, deleted_at in places if deleted_at is None]
            # Compared as sets, so that an unsaved measurement (no id) is
            # refused like any other wrong entry
            if len(ids) != len(set(ids)) or set(ids) != set(current):
                raise ValueError(
                    "The new order must list every measurement of the dataset "
                    "exactly once."
                )
            if ids:
                # The measurements marked for deletion keep their places among
                # the others, so that a restored one returns to where it was:
                # the new order fills the places of those not deleted, and
                # every measurement is numbered anew in that sequence (which
                # also separates ties)
                reordered = iter(ids)
                sequence = [
                    pk if deleted_at is not None else next(reordered)
                    for pk, deleted_at in places
                ]
                Topography.all_objects.filter(pk__in=sequence).update(
                    position=Case(
                        *[When(pk=pk, then=Value(i)) for i, pk in enumerate(sequence)],
                        output_field=models.PositiveIntegerField(),
                    )
                )
                Surface.measurements_modified(self.pk)

    def save(self, *args, **kwargs):
        created = self.pk is None
        update_fields = kwargs.get("update_fields", None)
        if update_fields is None and not created and not kwargs.get("force_insert"):
            # A full save of an existing row writes every column but those of
            # `_OWNED_ELSEWHERE`; an insert still writes everything
            deferred = self.get_deferred_fields()
            kwargs["update_fields"] = update_fields = [
                field.name
                for field in self._meta.concrete_fields
                if not field.primary_key
                and field.name not in self._OWNED_ELSEWHERE
                and field.attname not in deferred
            ]
        if created:
            if self.permissions is None:
                # Create a new permission set for this dataset
                _log.debug(
                    f"NEW DATASET: Creating an empty permission set for dataset {self}."
                )
                self.permissions = get_permission_model().objects.create()
            # Grant permissions to created_by
            self.permissions.grant_for_user(self.created_by, "full")
        if self.attachments is None:
            # Create a new folder for attachments
            _log.debug(
                "ATTACHMENTS MISSING: Creating an empty folder for attachments to "
                f"{self}."
            )
            self.attachments = ManifestSet.objects.create(
                permissions=self.permissions, read_only=False
            )
            if update_fields is not None and "attachments" not in update_fields:
                # Any iterable is accepted for `update_fields`
                kwargs["update_fields"] = [*update_fields, "attachments"]
        super().save(*args, **kwargs)

    @transaction.atomic
    def lazy_delete(self, deleted_by=None):
        """Mark this dataset and its measurements for deletion.

        `deleted_by` is the user performing the deletion, recorded on both this
        dataset and the measurements this call cascades to. Pass None for system
        operations.

        Deleting a dataset that is already deleted keeps the original time of
        deletion, which `restore` uses to find the measurements deleted with it.
        The dataset row is locked, so concurrent deletions and restores of the
        dataset or its measurements take effect one after the other.
        """
        locked = (
            Surface.all_objects.select_for_update()
            .only("deleted_at", "deleted_by")
            .get(pk=self.pk)
        )
        if locked.deleted_at is None:
            self.deleted_at = timezone.now()
            self.deleted_by = deleted_by
            self.save(update_fields=["deleted_at", "deleted_by"])
        else:
            self.deleted_at = locked.deleted_at
            self.deleted_by = locked.deleted_by
        self.topography_set.filter(deleted_at__isnull=True).update(
            deleted_at=self.deleted_at, deleted_by=self.deleted_by
        )

    @property
    def permanently_deleted_at(self):
        """When this dataset is removed for good, or None if it is not deleted."""
        return permanent_deletion_time(self.deleted_at)

    @transaction.atomic
    def restore(self):
        """Undo `lazy_delete`: restore this dataset, the measurements deleted
        together with it, and the workflow results deleted with either.

        Items are matched by the exact time of deletion, so that a measurement
        deleted on its own before the dataset stays deleted. Raises
        `RestoreError` if the dataset is not deleted.
        """
        from ..analysis.models import WorkflowResult

        # Lock the row and read the time of deletion from it, so that a
        # concurrent deletion or restore cannot interleave with this one
        locked = Surface.all_objects.select_for_update().get(pk=self.pk)
        self.deleted_at = locked.deleted_at
        self.deleted_by = locked.deleted_by
        if self.deleted_at is None:
            raise RestoreError(f"Digital surface twin {self.id} is not deleted.")
        deleted_at = self.deleted_at
        Topography.all_objects.filter(surface=self, deleted_at=deleted_at).update(
            deleted_at=None, deleted_by=None
        )
        _restore_results(
            WorkflowResult.objects.filter(
                Q(subject_surface=self)
                | Q(surfaces=self)
                | Q(subject_topography__surface=self)
            ),
            deleted_at,
        )
        self.deleted_at = None
        self.deleted_by = None
        # The data version stays: the data of a deleted dataset cannot change,
        # so that the analyses restored with it are as current as before
        self.save(update_fields=["deleted_at", "deleted_by"])
        # ...but its measurements are back, as if each had been restored
        Surface.measurements_modified(self.pk)
        # The search document includes the measurements, which were hidden.
        # Built from the row as locked, not from this instance, whose name or
        # description may predate an edit.
        locked.update_search_vector()

    def build_search_document(self):
        """Assemble the plain-text document used for full-text search.

        Combines the dataset's own name, description, creator and tags with
        those of its measurements. Separators in file and hierarchical tag
        names are flattened so the tokenizer splits them into words.
        """
        parts = [
            flatten_for_search(self.name),
            self.description or "",
            self.created_by.name if self.created_by is not None else "",
        ]
        parts += [flatten_for_search(tag.name) for tag in self.tags.all()]
        for topography in self.topography_set.select_related("created_by").prefetch_related("tags").all():
            parts += [
                flatten_for_search(topography.name),
                topography.description or "",
                (
                    topography.created_by.name
                    if topography.created_by is not None
                    else ""
                ),
            ]
            parts += [
                flatten_for_search(tag.name) for tag in topography.tags.all()
            ]
        return " ".join(part for part in parts if part)

    @staticmethod
    def measurements_modified(*surface_ids):
        """Record that measurements of these datasets were added, edited,
        moved, reordered or removed: that modifies the dataset, whose
        `updated_at` lists order by and show.

        A queryset update, like `update_search_vector`: no `save`, no signals,
        and no harm if a dataset is gone.
        """
        ids = [pk for pk in surface_ids if pk is not None]
        if ids:
            Surface.all_objects.filter(pk__in=ids).update(updated_at=timezone.now())

    def update_search_vector(self):
        """Recompute and store the full-text search vector for this dataset.

        This is the single place where the search document is written. It uses
        a queryset update to avoid recursive `save` calls and signals.
        """
        if self.pk is None:
            return
        Surface.all_objects.filter(pk=self.pk).update(
            search_vector=SearchVector(
                Value(self.build_search_document()), config="english"
            )
        )

    def to_dict(self):
        """Create dictionary for export of metadata to json or yaml.

        Does not include topographies. They can be added like this:

         surface_dict = surface.to_dict()
         surface_dict['topographies'] = [t.to_dict() for t in surface.topography_set.order_by('name')]

        The publication URL will be based on the official contact.engineering URL.

        Returns:
            dict
        """
        created_by = {"name": self.created_by.name}
        orcid = getattr(self.created_by, 'orcid_id', None)
        if orcid is not None:
            created_by["orcid"] = orcid
        d = {
            "name": self.name,
            "category": self.category,
            "created_by": created_by,
            "description": self.description,
            "tags": [t.name for t in self.tags.order_by("name")],
            "is_published": self.is_published,
        }
        if self.is_published:
            d["publication"] = {
                "url": self.publication.get_full_url(),
                "license": self.publication.get_license_display(),
                "authors": self.publication.get_authors_string(),
                "version": self.publication.version,
                "date": str(self.publication.datetime.date()),
                "doi_url": self.publication.doi_url or "",
                "doi_state": self.publication.doi_state or "",
            }
        if self.properties.count() > 0:
            d["properties"] = [p.to_dict() for p in self.properties.all()]
        return d

    def is_shared(self, user) -> bool:
        """
        Returns True if this surface is shared with a given user.

        Always returns True if the user is the creator of the surface.
        """
        return self.get_permission(user) is not None

    def grant_permission(self, principal, allow: ViewEditFull = "view"):
        # This is an additional guard: Published datasets have empty permission sets
        if self.is_published:
            raise PermissionDenied(
                "Permissions of a published dataset cannot be changed."
            )

        super().grant_permission(principal, allow)

    def revoke_permission(self, principal):
        # This is an additional guard: Published datasets have empty permission sets
        if self.is_published:
            raise PermissionDenied(
                "Permissions of a published dataset cannot be changed."
            )

        super().revoke_permission(principal)

    def deepcopy(self):
        """Creates a copy of this surface with all topographies and meta data.

        The database entries for this surface and all related
        topographies are copied, therefore all meta data.
        All files will be copied.

        References to instruments will not be copied.

        The automated analyses will be triggered for this new surface.

        Returns
        -------
        The copy of the surface.

        """
        # Copy of the surface entry
        # (see https://docs.djangoproject.com/en/2.2/topics/db/queries/#copying-model-instances)

        surface = Surface.objects.get(pk=self.pk)
        surface.pk = None
        surface.permissions = None  # Will be autogenerated on save
        surface.task_id = None  # We need to indicate that no tasks have run
        surface.tags = self.tags.get_tag_list()
        surface.save()  # This will create a new PermissionSet
        surface.attachments = self.attachments.deepcopy(permissions=surface.permissions)
        surface.save(update_fields=["attachments"])

        for topography in self.topography_set.all():
            topography.deepcopy(surface)
            # we pass the surface here because there is a constraint that (surface_id +
            # topography name) must be unique, i.e. a surface should never have two
            # topographies of the same name, so we can't set the new surface as the
            # second step
        for property in self.properties.all():
            property.deepcopy(surface)

        _log.info("Created deepcopy of surface %s -> surface %s", self.pk, surface.pk)
        return surface

    @property
    def is_published(self):
        """Returns True, if a publication for this surface exists."""
        return hasattr(
            self, "publication"
        )  # checks whether the related object surface.publication exists

    def lazy_read(self, **kwargs):
        """
        Returns a `SurfaceTopography.Container.SurfaceContainer`
        representation of this dataset. Reading of actual data is deferred
        to the point where it is actually needed.
        """
        return TopobankLazySurfaceContainer(self, **kwargs)


class _MovedWhileLocking(Exception):
    """The measurement moved to another dataset while `_lock_with_dataset`
    was locking it."""


class Topography(PermissionMixin, TaskStateModel, SubjectMixin):
    """
    A single topography measurement of a surface of a specimen.
    """

    celery_queue = settings.TOPOBANK_MANAGER_QUEUE

    LENGTH_UNIT_CHOICES = [
        ("km", "kilometers"),
        ("m", "meters"),
        ("mm", "millimeters"),
        ("µm", "micrometers"),
        ("nm", "nanometers"),
        ("Å", "angstrom"),
        ("pm", "picometers"),  # This is the default unit for VK files so we need it
    ]

    HAS_UNDEFINED_DATA_DESCRIPTION = {
        None: "contact.engineering could not (yet) determine if this topography has undefined data points.",
        True: "The dataset has undefined/missing data points.",
        False: "No undefined/missing data found.",
    }

    FILL_UNDEFINED_DATA_MODE_NOFILLING = FILL_UNDEFINED_DATA_MODE_NOFILLING
    FILL_UNDEFINED_DATA_MODE_HARMONIC = "harmonic"

    FILL_UNDEFINED_DATA_MODE_CHOICES = [
        (FILL_UNDEFINED_DATA_MODE_NOFILLING, "Do not fill undefined data points"),
        (
            FILL_UNDEFINED_DATA_MODE_HARMONIC,
            "Interpolate undefined data points with harmonic functions",
        ),
    ]

    # Detrend modes for maps only: the scan line modes align the scan lines of
    # a map (`topobank_file_processing.readers.read_topography`), and a line
    # scan has a single one. A line scan read with one is detrended for tilt.
    MAP_ONLY_DETREND_MODES = SCAN_LINE_DETREND_MODES

    # In the order of `DETREND_MODES`
    DETREND_MODE_CHOICES = list(
        zip(
            DETREND_MODES,
            [
                "No detrending, but subtract mean height",
                "Remove tilt",
                "Remove curvature and tilt",
                "Align scan lines along x (remove offset and tilt of each line)",
                "Align scan lines along y (remove offset and tilt of each line)",
            ],
            strict=True,
        )
    )

    INSTRUMENT_TYPE_UNDEFINED = INSTRUMENT_TYPE_UNDEFINED
    INSTRUMENT_TYPE_MICROSCOPE_BASED = INSTRUMENT_TYPE_MICROSCOPE_BASED
    INSTRUMENT_TYPE_CONTACT_BASED = INSTRUMENT_TYPE_CONTACT_BASED

    INSTRUMENT_TYPE_CHOICES = [
        (
            INSTRUMENT_TYPE_UNDEFINED,
            "Instrument of unknown type - all data considered as reliable",
        ),
        (
            INSTRUMENT_TYPE_MICROSCOPE_BASED,
            "Microscope-based instrument with known resolution",
        ),
        (
            INSTRUMENT_TYPE_CONTACT_BASED,
            "Contact-based instrument with known tip radius",
        ),
    ]

    # What has been done to the data before it was uploaded (GH 998). This is
    # information for the reader of the data: it does not enter how the data is
    # read or analyzed.
    DATA_HISTORY_RAW = "raw"
    DATA_HISTORY_INSTRUMENT_PROCESSED = "instrument-processed"
    DATA_HISTORY_MANUALLY_PROCESSED = "manually-processed"

    DATA_HISTORY_CHOICES = [
        (DATA_HISTORY_RAW, "Raw measurement"),
        (
            DATA_HISTORY_INSTRUMENT_PROCESSED,
            "Automatically post-processed by my instrument",
        ),
        (DATA_HISTORY_MANUALLY_PROCESSED, "Manually post-processed"),
    ]

    class Meta(TaskStateModel.Meta):
        # The measurements of a dataset in the order its users gave them
        # (`position`), which is how they are listed, exported and plotted
        ordering = ["surface_id", "position", "pk"]
        unique_together = (("surface", "name"),)
        verbose_name = "measurement"
        verbose_name_plural = "measurements"
        indexes = [
            # Index on surface foreign key for JOIN optimization
            # Used in: surface.topography_set.all() and filtering by surface__deleted_at
            models.Index(fields=['surface'], name='topography_surface_idx'),
            # Listing the measurements of a dataset in their order
            models.Index(
                fields=['surface', 'position'], name='topography_position_idx'
            ),
            # Composite index for filtering and ordering
            # Used in: list queries with deleted_at filter
            models.Index(fields=['deleted_at', 'name'], name='topography_list_idx'),
            # Partial index for active (non-deleted) topographies
            # Most common query: only show topographies where deleted_at IS NULL
            # More efficient than full index since it excludes soft-deleted rows
            models.Index(
                fields=['name'],
                name='topography_active_name_idx',
                condition=Q(deleted_at__isnull=True)
            ),
        ]

    #
    # Manager
    #
    # Automatically filter out deleted topographies in the default manager.
    #
    objects = SurfaceTopographyManager()
    #
    # We need to have a separate manager for all_objects, because the default manager is used for related fields,
    # and we don't want to include deleted objects there. The all_objects manager can be used for admin views and
    # for the lazy deletion mechanism.
    #
    all_objects = AuthorizedManager()
    #
    # Model hierarchy and permissions
    #
    permissions = models.ForeignKey(
        getattr(settings, 'TOPOBANK_PERMISSION_MODEL', 'authorization.PermissionSet'),
        on_delete=models.CASCADE, null=True
    )
    surface = models.ForeignKey(Surface, on_delete=models.CASCADE)
    #
    # Position of this measurement in its dataset, which users can change
    # (`Surface.set_measurement_order`). A new measurement goes to the end.
    # Ties (e.g. of concurrent uploads) are broken by the primary key.
    #
    position = models.PositiveIntegerField(editable=False)

    #
    # Descriptive fields
    #
    name = models.TextField()  # This must be identical to the file name on upload
    #
    # User who created this topography
    #
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL
    )
    #
    # User who last updated this topography (no reverse lookup needed)
    #
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    #
    # User who soft-deleted this measurement, either directly or via a cascade
    # from its dataset. NULL for system operations and for measurements deleted
    # before this field existed. Only meaningful while `deleted_at` is set.
    #
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name="+"
    )
    #
    # Organization owning this topography. (Cleanup only happens if the surface is deleted)
    #
    owned_by = models.ForeignKey(
        getattr(settings, "TOPOBANK_ORGANIZATION_MODEL", "organizations.Organization"),
        null=True,
        on_delete=models.SET_NULL,
    )
    measurement_date = models.DateField(null=True, blank=True)
    description = models.TextField(blank=True)
    tags = tm.TagField(to=Tag)
    attachments = models.ForeignKey(ManifestSet, on_delete=models.SET_NULL, null=True)

    #
    # Time stamps
    #
    created_at = models.DateTimeField(auto_now_add=True, null=True)
    updated_at = models.DateTimeField(auto_now=True, null=True)
    # If deletion date is set, the datasets will be deleted after TOPOBANK_DELETE_DELAY
    deleted_at = models.DateTimeField(null=True)

    #
    # Fields related to raw data
    #
    datafile = models.ForeignKey(
        Manifest,
        null=True,
        on_delete=models.SET_NULL,
        related_name="topography_datafiles",
    )
    datafile_format = models.CharField(
        max_length=MAX_LENGTH_DATAFILE_FORMAT, null=True, default=None, blank=True
    )
    channel_names = models.JSONField(default=list)
    data_source = models.IntegerField(null=True)  # Channel index
    # Django documentation discourages the use of null=True on a CharField. We use it
    # here nevertheless, because we need this values as argument to a function where
    # None has a special meaning (autodetection of format). If we used an empty string
    # as proposed in the docs, we would need extra logic everywhere the field
    # 'datafile_format' is used.

    #
    # Fields with physical meta data
    #
    size_editable = models.BooleanField(default=False, editable=False)
    size_x = models.FloatField(null=True, validators=[MinValueValidator(0.0)])
    size_y = models.FloatField(
        null=True, validators=[MinValueValidator(0.0)]
    )  # null for line scans

    unit_editable = models.BooleanField(default=False, editable=False)
    unit = models.TextField(choices=LENGTH_UNIT_CHOICES, null=True)

    height_scale_editable = models.BooleanField(default=False, editable=False)
    height_scale = models.FloatField(default=1)

    has_undefined_data = models.BooleanField(
        null=True, default=None
    )  # default is undefined
    # Fraction (not percentage) of the data points of the measured data that are
    # undefined, in [0, 1]. Null until the measurement has been inspected.
    undefined_data_fraction = models.FloatField(
        null=True, default=None, editable=False
    )
    fill_undefined_data_mode = models.TextField(
        choices=FILL_UNDEFINED_DATA_MODE_CHOICES,
        default=FILL_UNDEFINED_DATA_MODE_NOFILLING,
    )

    detrend_mode = models.TextField(choices=DETREND_MODE_CHOICES, default="center")
    # The trend that was subtracted, as `slope_x`/`slope_y` (dimensionless) and
    # `radius_x`/`radius_y` (in `unit`); see `utils.detrend_parameters`. Null until
    # the measurement has been inspected, empty when the mode fits no trend.
    detrend_parameters = models.JSONField(null=True, default=None, editable=False)

    resolution_x = models.IntegerField(
        null=True, editable=False, validators=[MinValueValidator(0)]
    )  # null for line scans
    resolution_y = models.IntegerField(
        null=True, editable=False, validators=[MinValueValidator(0)]
    )  # null for line scans

    bandwidth_lower = models.FloatField(
        null=True, default=None, editable=False
    )  # in meters
    bandwidth_upper = models.FloatField(
        null=True, default=None, editable=False
    )  # in meters
    short_reliability_cutoff = models.FloatField(
        null=True, default=None, editable=False
    )

    is_periodic_editable = models.BooleanField(default=True, editable=False)
    is_periodic = models.BooleanField(default=False)

    #
    # Fields about instrument and its parameters
    #
    instrument_name = models.CharField(max_length=200, blank=True)
    instrument_type = models.TextField(
        choices=INSTRUMENT_TYPE_CHOICES, default=INSTRUMENT_TYPE_UNDEFINED
    )
    instrument_parameters = models.JSONField(default=dict)

    # Whether the data is a raw measurement or has been post-processed, by the
    # instrument or by hand (`DATA_HISTORY_CHOICES`); null where unknown
    data_history = models.CharField(
        max_length=32,
        choices=DATA_HISTORY_CHOICES,
        null=True,
        blank=True,
        default=None,
    )

    # How the data was processed, as its data file says (GH 998): what the
    # file says of its history (`DATA_HISTORY_CHOICES`), and the processing
    # steps it lists, each `{"name", "applied_by", "software", "parameters"}`
    # (`topobank_file_processing.data_history`). Determined anew by every
    # inspection; null where the file says nothing about it. An empty list of
    # steps is a file that says no step was applied. `data_history` takes the
    # detected history where the user has not chosen one (see
    # `_record_inspection`). Like `data_history`, information for the reader:
    # neither enters how the data is read or analyzed. (The steps TopoBank
    # itself runs on the file are `processing_steps`, `ProcessingStepRecord`.)
    detected_data_history = models.CharField(
        max_length=32,
        choices=DATA_HISTORY_CHOICES,
        null=True,
        blank=True,
        default=None,
        editable=False,
    )
    data_processing_steps = models.JSONField(
        null=True, blank=True, default=None, editable=False
    )

    #
    # Derived files
    #

    # The kind of measurement (`topobank_file_processing.kinds`), which the inspection
    # determines; null until the data file has been inspected
    kind = models.TextField(null=True, blank=True, editable=False)

    # The version of the measurement's data: incremented where a user changes
    # what the data is computed from (`save`), and where a run finds that the
    # data changed (`_record_inspection`): the inspection read other values
    # than before, or the squeezed datafile `read` serves is another one.
    # Processing a measurement again whose data is unchanged, e.g. for the
    # files of a new processing step, leaves it alone. What is computed from the
    # data (derived files, analyses) records the version it was computed for,
    # and is out of date once that is not this one. Its dataset's version
    # (`Surface.data_version`) is incremented with it.
    data_version = models.PositiveIntegerField(default=1, editable=False)

    # When `data_version` was incremented last; null if never (see
    # `Surface.data_changed_at`)
    data_changed_at = models.DateTimeField(null=True, blank=True, editable=False)

    # The version of the data the derived files (`derived`: squeezed datafile,
    # thumbnail, deep zoom images, ...) were computed for, as the run that wrote
    # them reports it (`InspectionResult.data_version`); 0 where unknown. They
    # are current while it is `data_version` (see `derived_files_are_current`);
    # the step versions do not enter: they tell `reprocess_outdated` which files
    # to renew.
    derived_version = models.PositiveIntegerField(default=0, editable=False)

    # The files the processing steps (`topobank_file_processing.steps`) derived from the
    # data file, all in one folder under names fixed by the steps: `squeezed.nc`,
    # `thumbnail.<format>`, `dzi.json` and `dzi_files/...`, and what else the
    # deployment's steps write. Replaced as a whole by each processing.
    derived = models.ForeignKey(
        ManifestSet,
        null=True,
        on_delete=models.SET_NULL,
        related_name="topography_derived",
    )

    # Changes in these fields trigger a refresh of the topography cache and of all analyses
    _significant_fields = {
        "size_x",
        "size_y",
        "unit",
        "is_periodic",
        "height_scale",
        "fill_undefined_data_mode",
        "detrend_mode",
        "data_source",
        "instrument_type",
    }  # + 'instrument_parameters'

    # Derived files that `refresh_cache` replaces
    _DERIVED_FIELDS = ("derived",)

    # The fields an inspection determines that a user may edit as well. Recording
    # an inspection writes these only where it changed them (see `apply_inspection`)
    _EDITABLE_INSPECTED_FIELDS = frozenset(
        (
            "data_source",
            "size_x",
            "size_y",
            "unit",
            "height_scale",
            "is_periodic",
            "measurement_date",
            "instrument_name",
            "instrument_parameters",
            "instrument_type",
        )
    )

    # The fields an inspection determines that describe the data without
    # entering what is computed from it: finding other values of them is no
    # change of the data (see `_record`)
    _DESCRIPTIVE_INSPECTED_FIELDS = frozenset(
        ("detected_data_history", "data_processing_steps")
    )

    # The fields an inspection computes from the data as its parameters give
    # it: they change with an edit of those, which is a new version of the data
    # by itself, so that finding other values of them is no further change
    # (see `_record`). Data read otherwise shows in the fields read, in the
    # fraction of undefined points, which is that of the raw data whatever the
    # parameters, or in the squeezed datafile. `has_undefined_data` follows from
    # that fraction.
    _COMPUTED_INSPECTED_FIELDS = frozenset(
        (
            "bandwidth_lower",
            "bandwidth_upper",
            "short_reliability_cutoff",
            "has_undefined_data",
            "detrend_parameters",
        )
    )

    # Fields owned by the task machinery, which `refresh_cache` never writes
    _TASK_FIELDS = frozenset(TaskStateModel.TASK_FIELDS)

    # Columns a `save()` without `update_fields` leaves alone on an existing
    # row: the task columns, which `run_task` and the worker write, and the
    # derived-file references, which `refresh_cache` writes. Both are written
    # with explicit `update_fields` by their owners, so an instance loaded
    # before a dispatch or a refresh cannot write a stale claim or a reference
    # to a deleted file back over them. So are `data_version` and
    # `data_changed_at`, which `save` writes only to increment the version,
    # `derived_version`, which only processing writes, and `position`, which
    # only `Surface.set_measurement_order` and `save` change. The other cache columns are not
    # protected: a stale full save may still revert what a refresh computed.
    _OWNED_ELSEWHERE = (
        _TASK_FIELDS
        | frozenset(_DERIVED_FIELDS)
        | {"data_version", "data_changed_at", "derived_version", "position"}
    )

    # The columns `_attach_derived` sets: the derived-file references, and the
    # version of the data the files they reference were computed for
    _DERIVED_COLUMNS = (
        *(f"{name}_id" for name in _DERIVED_FIELDS),
        "derived_version",
    )

    #
    # Methods
    #
    def task_save_fields(self):
        # `refresh_cache` saves the fields it changed itself
        return TaskStateModel.TASK_RESULT_FIELDS

    @classmethod
    def sweep_unrecorded_results(cls):
        # Where runs report by storing `result.json` (see `backends`)
        from .backends import sweep_unrecorded_results

        return sweep_unrecorded_results()

    def task_backend(self):
        # `TOPOBANK_PROCESSING_BACKEND` runs the processing elsewhere
        from .backends import configured_backend

        return configured_backend()

    def save(self, *args, **kwargs):
        """Save the measurement, and process it again if that is called for.

        A save without `update_fields` of an existing measurement writes every
        column but those of `_OWNED_ELSEWHERE` (the task columns and the
        derived-file references), which belong to the task machinery and
        `refresh_cache`: an instance loaded before a dispatch or a refresh
        would otherwise write their stale values back.
        A value set on the instance for one of them is dropped by such a save;
        to write one on purpose, name it in `update_fields`. Deferred fields are
        not written either, as Django does not write them.
        """
        update_fields = kwargs.get("update_fields", None)
        if update_fields is not None:
            # Django accepts any iterable; this method appends to a list
            kwargs["update_fields"] = update_fields = list(update_fields)
        # A new row has no primary key yet, or is inserted with one chosen by
        # the caller (`objects.create(pk=...)` forces the insert)
        created = self.pk is None or bool(kwargs.get("force_insert"))
        deferred = self.get_deferred_fields()
        if update_fields is None and not created:
            # A full save of an existing row writes every column but those of
            # `_OWNED_ELSEWHERE`; an insert still writes everything
            kwargs["update_fields"] = update_fields = [
                field.name
                for field in self._meta.concrete_fields
                if not field.primary_key
                and field.name not in self._OWNED_ELSEWHERE
                and field.attname not in deferred
            ]
        if created:
            if self.permissions is None:
                _log.debug(
                    f"NEW TOPOGRAPHY: Attaching topography to surface permissions {self}."
                )
                if self.surface.permissions is not None:
                    self.permissions = self.surface.permissions
                else:
                    raise RuntimeError(
                        "Cannot create topography because surface has no permissions."
                    )
        if self.attachments is None:
            _log.debug(
                "ATTACHMENTS MISSING: Creating an empty folder for attachments to "
                f"{self}."
            )
            self.attachments = ManifestSet.objects.create(
                permissions=self.permissions, read_only=False
            )
            if update_fields is not None and 'attachments' not in update_fields:
                update_fields.append('attachments')
        if self.datafile is None:
            _log.debug(
                f"DATAFILE MISSING: Creating datafile manifest for Topography: {self}")
            self.datafile = Manifest.objects.create(
                permissions=self.permissions,
                filename=self.name,
                kind="raw",
                created_by=self.created_by
            )
            if update_fields is not None and 'datafile' not in update_fields:
                update_fields.append('datafile')

        # Compared with the row and saved in one transaction
        with transaction.atomic():
            # Reset to no refresh
            refresh_dependent_data = False
            # The datasets whose data version this save increments: the one a new
            # measurement is added to, both of one that moves, and the one of one
            # whose data changes
            changed_surfaces = [self.surface_id] if created else []
            # The dataset the row belongs to after this save
            saved_surface_id = self.surface_id
            # ...and the one it belongs to before
            previous_surface_id = None

            # Strategies to detect changes in significant fields:
            # https://stackoverflow.com/questions/1355150/when-saving-how-can-you-check-if-a-field-has-changed
            # Django accepts the foreign key under its field or column name
            writes_surface = update_fields is None or not {
                "surface",
                "surface_id",
            }.isdisjoint(update_fields)
            if not created:
                # The row is read under lock, with its dataset and the one it may
                # move to locked first (see `_lock_with_dataset`): a concurrent
                # move or edit cannot change it between this read and the save.
                # A save that does not write the foreign key locks the row's
                # dataset only: a stale `self.surface_id` is no dataset it changes.
                self._lock_with_dataset(self.surface_id if writes_surface else None)
            try:
                # Do not check for None in self.id as this breaks should we switch to UUIDs
                old_obj = Topography.all_objects.get(pk=self.pk)
            except self.DoesNotExist:
                pass  # Do nothing, we have just created a new topography
            else:
                if _log.isEnabledFor(logging.DEBUG) and update_fields is not None:
                    # Values of the columns this save leaves alone that differ
                    # from the row's: stale, or set on the instance and dropped
                    dropped = [
                        name
                        for name in sorted(self._OWNED_ELSEWHERE)
                        if name not in update_fields
                        and self._meta.get_field(name).attname not in deferred
                        and getattr(self, self._meta.get_field(name).attname)
                        != getattr(old_obj, self._meta.get_field(name).attname)
                    ]
                    if dropped:
                        _log.debug(
                            f"Saving topography {self.id} leaves {', '.join(dropped)} "
                            "as the row has them; the instance's values are not written."
                        )

                # Check which fields actually changed
                changed_fields = [
                    name
                    for name in self._significant_fields
                    if (update_fields is None or name in update_fields)
                    and getattr(self, name) != getattr(old_obj, name)
                ]

                # `instrument_parameters` is special as it can contain non-significant
                # entries
                if update_fields is None or "instrument_parameters" in update_fields:
                    # A parameter without a value is not set, so emptying a field
                    # that held no value is no change
                    if instrument_parameters_model(
                        self.instrument_parameters
                    ) != instrument_parameters_model(old_obj.instrument_parameters):
                        changed_fields += ["instrument_parameters"]

                # We need to refresh if any of the significant fields changed during this save
                refresh_dependent_data = any(changed_fields)

                previous_surface_id = old_obj.surface_id
                if not writes_surface:
                    # A partial save keeps the row's dataset, which may differ from
                    # a stale `self.surface_id`
                    saved_surface_id = old_obj.surface_id
                if writes_surface and self.surface_id != old_obj.surface_id:
                    # Moved to another dataset: one has lost a measurement, the
                    # other gained one
                    changed_surfaces += [old_obj.surface_id, self.surface_id]
                    # ...and it goes to the end of the destination
                    self.position = Surface.next_measurement_position(self.surface)
                    if "position" not in update_fields:
                        update_fields.append("position")

                if refresh_dependent_data:
                    _log.debug(
                        f"The following significant fields of topography {self.id} changed: "
                    )
                    for name in changed_fields:
                        _log.debug(
                            f"{name}: was '{getattr(old_obj, name)}', is now '{getattr(self, name)}'"
                        )

            if refresh_dependent_data:
                # What the data is computed from changed: the data is of a new
                # version, which outdates what was computed from the old one (the
                # analyses of the measurement and of its dataset): `read` takes the
                # raw file until a run has written the derived files anew.
                # Incremented in the database, so that concurrent edits each count.
                self.data_version = F("data_version") + 1
                self.data_changed_at = timezone.now()
                if update_fields is not None:
                    for name in ("data_version", "data_changed_at"):
                        if name not in update_fields:
                            update_fields.append(name)
                changed_surfaces.append(saved_surface_id)

            if created and self.position is None:
                # A new measurement goes to the end of its dataset: the place is
                # taken under the dataset's lock, which reorders and other
                # inserts hold too, and kept through the insert
                Surface.all_objects.select_for_update().filter(
                    pk=self.surface_id
                ).first()
                self.position = Surface.next_measurement_position(self.surface)

            # The dataset's version changes with the measurement's
            super().save(*args, **kwargs)
            Surface.bump_data_version(*changed_surfaces)

            # A measurement that is added, edited, moved, marked for deletion or
            # restored modifies its dataset (and the one it left). Not the saves
            # of the task machinery, which write only what is
            # `_OWNED_ELSEWHERE`, nor processing, which does not save through
            # this method: neither is anybody's change.
            if created:
                Surface.measurements_modified(saved_surface_id)
            elif not set(update_fields) <= self._OWNED_ELSEWHERE:
                Surface.measurements_modified(saved_surface_id, previous_surface_id)
        if refresh_dependent_data:
            self.refresh_from_db(fields=["data_version"])

        # Check if we need to run the update task. This comes after the save, so
        # that a run which has not started yet reads the new values: a run still
        # queued needs no second dispatch. A run already under way started from
        # the old values, so it is superseded rather than left to finish with
        # stale results. (`refresh_cache` does not save through this method: what
        # it read from the file is that processing, and dispatches nothing.)
        if refresh_dependent_data:
            if not run_task(self) and self.task_state == TaskStateModel.STARTED:
                run_task(self, force=True)

    @staticmethod
    def lock_for_deletion(queryset):
        """Lock the datasets of the measurements in `queryset`, in order of
        id, in the surrounding transaction, before they are deleted together:
        deleting each locks its dataset first (see `_lock_with_dataset`), and
        taking them in a batch's own order could deadlock with a move holding
        one dataset and waiting for another.

        A measurement may move while the locks are taken. Its datasets are
        read again under the locks; should one lie outside them, the attempt
        is rolled back to a savepoint, which releases its locks, and taken
        again for the datasets the measurements are in now."""
        while True:
            ids = set(queryset.values_list("surface_id", flat=True))
            try:
                with transaction.atomic():
                    list(
                        Surface.all_objects.select_for_update()
                        .filter(pk__in=ids)
                        .order_by("pk")
                        .values_list("pk", flat=True)
                    )
                    now = set(queryset.values_list("surface_id", flat=True))
                    if not now <= ids:
                        # A measurement moved to a dataset not locked here
                        raise _MovedWhileLocking
            except _MovedWhileLocking:
                continue
            return

    def _lock_with_dataset(self, *also):
        """Lock the dataset this measurement belongs to as the row has it, and
        the datasets `also`, in order of id, then this measurement's row, in
        the surrounding transaction. Datasets are locked before measurements
        everywhere (`Surface.lazy_delete`, `restore`, and the task machinery
        through `_lock_row`), so that these locks cannot deadlock. Should the
        measurement move before its row is locked, the attempt is rolled back
        to a savepoint, which releases its locks, and the locks are taken again
        for the new dataset.

        Returns the dataset as locked, or None if the measurement is gone.
        """
        rows = Topography.all_objects.filter(pk=self.pk)
        while True:
            surface_id = rows.values_list("surface_id", flat=True).first()
            if surface_id is None:
                return None
            ids = {surface_id, *(pk for pk in also if pk is not None)}
            # Each attempt in a savepoint of its own: one that finds the
            # measurement moved releases its locks before the next is made,
            # which would otherwise wait for the new dataset while holding the
            # measurement's row that a reorder of that dataset waits for
            attempt = transaction.savepoint()
            surfaces = {
                surface.pk: surface
                for surface in Surface.all_objects.select_for_update()
                .filter(pk__in=ids)
                .order_by("pk")
            }
            locked_id = (
                rows.select_for_update().values_list("surface_id", flat=True).first()
            )
            if locked_id is None:
                transaction.savepoint_commit(attempt)
                return None
            if locked_id == surface_id:
                transaction.savepoint_commit(attempt)
                return surfaces[surface_id]
            transaction.savepoint_rollback(attempt)

    def _lock_row(self, *fields):
        # The dataset is locked before the measurement (see
        # `_lock_with_dataset`), also where the task machinery locks the row:
        # what it records may increment the dataset's version
        # (`_record_inspection`, `_attach_written`) or save the measurement
        # (`_save_task_result`), which locks the dataset as well
        if self._lock_with_dataset() is None:
            return None
        return super()._lock_row(*fields)

    @transaction.atomic
    def lazy_delete(self, deleted_by=None):
        """Mark this measurement for deletion.

        `deleted_by` is the user performing the deletion. Pass None for system
        operations.

        Deleting a measurement that is already deleted keeps the original time
        of deletion and user, which `restore` uses to find what was deleted
        with it. The dataset row is locked first, then this one, in the order
        `restore` and `Surface.lazy_delete` take them, so that concurrent
        deletions and restores take effect one after the other.
        """
        # The dataset the measurement is in now, which may differ from the one
        # cached on this instance
        surface = self._lock_with_dataset()
        locked = Topography.all_objects.only("deleted_at", "deleted_by").get(
            pk=self.pk
        )
        self.surface = surface
        if locked.deleted_at is not None:
            self.deleted_at = locked.deleted_at
            self.deleted_by = locked.deleted_by
            return
        self.deleted_at = timezone.now()
        self.deleted_by = deleted_by
        self.save(update_fields=["deleted_at", "deleted_by"])
        # The dataset has lost a measurement: a new version of its data (see
        # `outdate_surface_analyses`), in this transaction
        measurements_changed.send(sender=Topography, surface=surface)
        # From the dataset as locked, not the one cached on this instance
        surface.update_search_vector()

    @property
    def permanently_deleted_at(self):
        """When this measurement is removed for good, or None if it is not
        deleted."""
        return permanent_deletion_time(self.deleted_at)

    @transaction.atomic
    def restore(self):
        """Undo `lazy_delete`: restore this measurement and the workflow results
        deleted with it.

        Raises `RestoreError` if the measurement is not deleted, or if its
        dataset is: the measurement is then restored with the dataset.
        """
        from ..analysis.models import WorkflowResult

        # Lock the dataset the measurement is in now first: `Surface.lazy_delete`
        # holds the same lock, so the dataset cannot be deleted between the
        # check below and the restore. Then reread this measurement's state
        # under its lock.
        surface = self._lock_with_dataset()
        locked = Topography.all_objects.only("deleted_at", "deleted_by").get(
            pk=self.pk
        )
        self.surface = surface
        self.deleted_at = locked.deleted_at
        self.deleted_by = locked.deleted_by
        if self.deleted_at is None:
            raise RestoreError(f"Measurement {self.id} is not deleted.")
        if surface.deleted_at is not None:
            raise RestoreError(
                f"Measurement {self.id} belongs to digital surface twin "
                f"{surface.id}, which is deleted. Restore the digital surface "
                "twin instead."
            )
        _restore_results(
            WorkflowResult.objects.filter(subject_topography=self), self.deleted_at
        )
        self.deleted_at = None
        self.deleted_by = None
        self.save(update_fields=["deleted_at", "deleted_by"])
        measurements_changed.send(sender=Topography, surface=surface)
        surface.update_search_vector()

    def save_datafile(self, fobj):
        self.datafile = Manifest.objects.create(
            permissions=self.permissions,
            filename=self.name,
            kind="raw",
            file=File(fobj),
        )

    def remove_files(self):
        """Remove files associated with a topography instance before removal of the topography."""

        def delete(name, exc=Manifest.DoesNotExist):
            try:
                x = getattr(self, name)
            except exc:
                pass
            else:
                if x:
                    x.delete()

        delete("datafile")
        derived = self._derived("derived")
        if derived is not None:
            derived.delete()

    def derived_file(self, filename):
        """The file `filename` in the derived folder (see `derived`), or None.

        The files are named by the processing steps that write them, e.g.
        `SQUEEZED_FILENAME` (`topobank_file_processing.files`)."""
        if self.derived_id is None:
            return None
        return Manifest.objects.filter(
            folder_id=self.derived_id, filename=filename
        ).first()

    def thumbnail_file(self):
        """The thumbnail (`thumbnail.<format>`) in the derived folder, or None."""
        if self.derived_id is None:
            return None
        return (
            Manifest.objects.filter(
                folder_id=self.derived_id, filename__startswith=f"{THUMBNAIL_STEM}."
            )
            .order_by("filename")
            .first()
        )

    def __str__(self):
        return "Measurement '{0}'".format(self.name)

    @property
    def label(self):
        """Return a string which can be used in the UI."""
        return self.name

    def get_related_surfaces(self):
        """Returns sequence of related surfaces.

        :return: True or False
        """
        return [self.surface]

    def is_shared(self, user) -> bool:
        """Returns True, if this topography is shared with a given user."""
        return self.permissions.get_for_user(user) is not None

    @property
    def instrument_info(self):
        # Build dictionary with instrument information from database... this may override data provided by the
        # topography reader
        return instrument_info(self.instrument_name, self.instrument_parameters)

    @property
    def has_instrument_info(self):
        """Whether the database holds instrument information to read the file with.

        The instrument fields keep their defaults until the first processing
        copies them from the file (`refresh_cache`) or a user enters them. Read
        with those defaults, a file loses its own instrument block (the tip
        radius, say, and with it the reliability cutoff), so an unprocessed
        measurement is read with what the file says instead.
        """
        return (
            self.data_source is not None
            or bool(self.instrument_name)
            or bool(self.instrument_parameters)
            or self.instrument_type != self.INSTRUMENT_TYPE_UNDEFINED
        )

    def _reader_info(self):
        """The `info` to read the file with: the database's, once it has any."""
        return self.instrument_info if self.has_instrument_info else None

    def _read(self, reader: ReaderBase, apply_filters: bool = True):
        """
        Read this measurement from `reader` (see `read_topography`).

        apply_filters: bool, optional
            If True (default), the instance is detrended and corrected for
            missing artifacts according to the saved parameters.
            (Default: True)
        """
        if not in_celery_worker_process() and self.size_y is not None:
            _log.warning(
                "You are requesting to load a (2D) topography and you are not within in a Celery worker "
                "process. This operation is potentially slow and may require a lot of memory - do not use "
                "`Topography.read` within the main Django server!"
            )

        # An unprocessed measurement keeps the file's instrument information
        return read_topography(
            reader,
            self.inspection_parameters(),
            apply_filters=apply_filters,
            with_instrument_info=self.has_instrument_info,
        )

    def read(
        self,
        allow_squeezed: bool = True,
        apply_filters: bool = True,
        return_reader: bool = False,
    ):
        """Return a SurfaceTopography.Topography/UniformLineScan/NonuniformLineScan instance.

        This instance is guaranteed to

        - have a 'unit' property
        - have a size: .physical_sizes
        - have been scaled and detrended with the saved parameters

        It has not necessarily a pipeline with all these steps
        and a 'detrend_mode` attribute.

        This is only always the case
        if allow_squeezed=False. In this case the returned instance
        was regenerated from the original file with additional steps
        applied.

        If allow_squeezed=True, the returned topography may be read
        from a cached file which scaling and detrending already applied.

        Parameters
        ----------
        allow_squeezed: bool, optional
            If True (default), the instance is allowed to be generated
            from a squeezed datafile which is not the original datafile.
            This is often faster than the original file format.
            (Default: True)
        apply_filters: bool, optional
            If True (default), the instance is detrended and corrected for
            missing artifacts according to the saved parameters.
            (Default: True)
        return_reader: bool
            If True, return a tuple containing the topography and the reader.
            (Default: False)
        """
        #
        # Try to get topography from cache if possible
        #
        toporeader = None
        topo = None
        # The folder may lack the squeezed datafile (its step failed): reading it
        # then falls back to the raw file, without a query here to find out
        if (
            allow_squeezed
            and apply_filters
            and self.derived_files_are_current()
            and self.derived_id is not None
        ):
            if not in_celery_worker_process() and self.size_y is not None:
                _log.warning(
                    "You are requesting to load a (2D) topography and you are not within in a Celery worker "
                    "process. This operation is potentially slow and may require a lot of memory - do not use "
                    "`Topography.read` within the main Django server!"
                )

            # Okay, we can use the squeezed datafile, it's already there.
            topo, toporeader = self._read_squeezed()
            # In the squeezed format, these things are already applied/included:
            # unit, scaling, detrending, physical sizes
            # so don't need to provide them to the .topography() method
            if topo is not None:
                _log.info(
                    f"Using squeezed datafile instead of original datafile for topography id {self.id}."
                )

        # The upload may not have been confirmed yet
        if topo is None:
            if self.datafile.confirm_upload():
                # Read raw file if squeezed file is unavailable
                with missing_file_guard(self.datafile):
                    toporeader = get_topography_reader(
                        self.datafile.file, format=self.datafile_format
                    )
                    topo = self._read(toporeader, apply_filters=apply_filters)
            else:
                raise RuntimeError(
                    f"Topography {self.id} does not appear to have a data file."
                )

        if return_reader:
            return topo, toporeader
        else:
            return topo

    def _read_squeezed(self):
        """Read the squeezed datafile in the derived folder this instance
        references, which it holds to be current; `(None, None)` if it has
        disappeared.

        Reprocessing replaces the derived folder and deletes the old one once
        the new reference is committed. A reader that loaded this measurement
        before can find its file gone: it then follows the folder the row
        references now once, if its squeezed datafile is current too, and
        otherwise falls back to the original datafile.
        """
        # Read through a local, so that a save of this instance never writes
        # back a reference it merely read through
        folder_id = self.derived_id
        followed = False
        while folder_id is not None:
            manifest = None
            try:
                manifest = Manifest.objects.get(
                    folder_id=folder_id, filename=SQUEEZED_FILENAME
                )
                toporeader = get_topography_reader(
                    manifest.file, format=SQUEEZED_DATAFILE_FORMAT
                )
                return (
                    toporeader.topography(info=self._reader_info() or {}),
                    toporeader,
                )
            except _MISSING_FILE_ERRORS as exc:
                if not _is_missing_file_error(exc):
                    raise
                reference, data_version, derived_version = (
                    Topography.all_objects.filter(pk=self.pk)
                    .values_list("derived_id", "data_version", "derived_version")
                    .first()
                ) or (None, None, None)
                current = derived_version == data_version
                _log.info(
                    "Squeezed datafile in derived folder %s of topography %s "
                    "disappeared while reading (%s); current derived folder is %s.",
                    folder_id,
                    self.id,
                    exc,
                    reference,
                )
                if reference == folder_id and manifest is not None:
                    # Nothing replaced the file: it was lost, not superseded.
                    # The original datafile is read instead, but the admins
                    # are told.
                    report_missing_file(
                        manifest,
                        manifest.file.name if manifest.file else manifest.filename,
                    )
                if followed or not current or reference == folder_id:
                    return None, None
                folder_id = reference
                followed = True
        return None, None

    lazy_read = read  # For compatibility with datasets that implement `lazy_read`

    def to_dict(self):
        """Create dictionary for export of metadata to json or yaml"""
        # FIXME!! This code should be moved to a separate serializer class
        result = {
            "name": self.name,
            "datafile": {
                "original": self.datafile.filename,
                "squeezed-netcdf": (
                    SQUEEZED_FILENAME
                    if self.squeezed_datafile_is_current()
                    else None
                ),
            },
            "data_source": self.data_source,
            "has_undefined_data": self.has_undefined_data,
            "undefined_data_fraction": self.undefined_data_fraction,
            "fill_undefined_data_mode": self.fill_undefined_data_mode,
            "detrend_mode": self.detrend_mode,
            "is_periodic": self.is_periodic,
            "created_by": {"name": self.created_by.name,
                           "orcid": getattr(self.created_by, 'orcid_id', None)},
            "measurement_date": self.measurement_date,
            "description": self.description,
            "unit": self.unit,
            "size": (
                [self.size_x] if self.size_y is None else [self.size_x, self.size_y]
            ),
            "tags": [t.name for t in self.tags.order_by("name")],
            "instrument": {
                "name": self.instrument_name,
                "type": self.instrument_type,
                "parameters": self.instrument_parameters,
            },
            "data_history": self.data_history,
            "detected_data_history": self.detected_data_history,
            "data_processing_steps": self.data_processing_steps,
        }
        if self.height_scale_editable:
            result["height_scale"] = self.height_scale
            # see GH 718

        return result

    def deepcopy(self, to_surface):
        """Creates a copy of this topography with all data files copied.

        Parameters
        ----------
        to_surface: Surface
            target surface

        Returns
        -------
        The copied topography.
        The reference to an instrument is not copied, it is always None.

        """
        copy = Topography.objects.get(pk=self.pk)
        copy.pk = None  # This will lead to the creation of a new instance on save
        copy.task_id = None  # We need to indicate that no tasks have run
        # ...and must not inherit an in-flight state, which would block the claim
        copy.task_state = Topography.NOTRUN
        copy.surface = to_surface
        # Appended to the dataset it is copied to (see `save`); copying a whole
        # dataset copies its measurements in order, which keeps their order
        copy.position = None

        # Set permissions
        copy.permissions = to_surface.permissions

        # Copy datafile
        copy.datafile = self.datafile.deepcopy(to_surface.permissions)

        # Copy attachments
        copy.attachments = self.attachments.deepcopy(to_surface.permissions)

        # Set file names of derived data to None, otherwise they will be deleted and become unavailable to the
        # original topography
        copy.derived = None
        # Data of its own, which nothing has been computed for yet
        copy.data_version = 1
        copy.data_changed_at = None
        copy.derived_version = 0
        copy.kind = None

        # Copy tags
        copy.tags = self.tags.get_tag_list()

        # The copy needs a row before its task can be claimed and dispatched
        copy.save()

        # Recreate cache to recreate derived files
        _log.info(
            f"Creating cached properties of new {copy.get_subject_type()} {copy.id}..."
        )
        run_task(copy)

        return copy

    def _visualization_topography(self, st_topo):
        """
        Return the topography as its thumbnail and deep zoom images show it.

        The images are a visualization, not data. A tilt of the sample across the
        scan easily dwarfs its roughness and then renders as a plain color
        gradient, so a deployment can remove tilt (or curvature) from the images
        through ``TOPOBANK_VISUALIZATION_DETREND_MODE`` even when the
        measurement's own ``detrend_mode`` keeps it. A measurement that is
        already detrended at least that far is shown as it is. Analyses and the
        squeezed datafile are unaffected.

        Parameters
        ----------
        st_topo : SurfaceTopography.Topography or line scan
            The measurement as read with its own filters applied.

        Returns
        -------
        st_topo : SurfaceTopography.Topography or line scan
            The topography to render.
        """
        return visualization_topography(
            st_topo, self.detrend_mode, _visualization_detrend_mode()
        )

    def _make_thumbnail(self, st_topo=None):
        """Renews thumbnail.

        Returns
        -------
        None
        """
        # Only if the deployment runs the step
        if self._configured_step("thumbnail", builtin=False) is None:
            return None, None
        if st_topo is None:
            st_topo = self.read()
        return self._write_derived("thumbnail", st_topo)

    def _make_pyramid(self, st_topo=None):
        # Only if the deployment runs the step
        if self._configured_step("pyramid", builtin=False) is None:
            return None, None
        if st_topo is None:
            st_topo = self.read()
        return self._write_derived("pyramid", st_topo)

    def _make_squeezed(self, st_topo=None):
        if st_topo is None:
            st_topo = self.read(allow_squeezed=False)
        return self._write_derived("squeezed", st_topo)

    def _adapter_of(self, st_topo):
        """The adapter of this measurement, or of the kind `st_topo` is, where the
        measurement has no (known) kind recorded."""
        try:
            return get_adapter(self.kind)
        except UnknownMeasurementKindError:
            return adapter_of_data(st_topo)

    def _write_derived(self, name, st_topo):
        """Run the processing step `name` alone, as an inspection runs it, into a
        folder of its own. Returns the writer and the step's entry of
        `InspectionResult.derived` for `_attach_written`, or `(None, None)` if
        the step does not apply to this kind of measurement or the deployment
        has no step of that name; a failure leaves nothing behind."""
        adapter = self._adapter_of(st_topo)
        step = self._configured_step(name, builtin=False)
        if step is None or not step.applies_to(adapter):
            return None, None
        writer = FolderWriter(
            DjangoStorage(default_storage), self.processing_folder(uuid4().hex)
        )
        try:
            entry = run_step(
                step,
                st_topo,
                adapter,
                self.inspection_parameters(filename=self.datafile.filename),
                writer,
            )
        except BaseException:
            writer.delete()
            raise
        return writer, entry

    def _attach_written(self, name, writer, entry, data_version=None):
        """Swap in the files the step `name` wrote (`_write_derived`), keeping the
        other steps' files, and save (a measurement without a row yet excepted).
        The files they replace are deleted once that commits. Should the save
        fail, the files written are deleted and the measurement keeps its
        previous ones.

        The other steps' files are taken from the derived folder the row
        references now, under a lock on the row, not from the one this instance
        was loaded with: another instance may have replaced that folder since,
        and its files are deleted. A measurement that was deleted meanwhile, or
        dispatched again while a run was rerunning the step, keeps what it has
        and the files written are deleted.

        `data_version` is the version of the data the files were computed for,
        if known (see `_derived_version_after`).

        Returns whether the files were swapped in: False where they were
        deleted because the measurement is gone or was dispatched again.
        """
        derived_ids = list(self._DERIVED_COLUMNS)
        previous = {
            attname: getattr(self, attname)
            for attname in (*derived_ids, "data_version", "data_changed_at")
        }
        row = None
        superseded = False
        try:
            with transaction.atomic():
                if self.pk is not None:
                    row = self._lock_row(*derived_ids, "data_version", "surface_id")
                    superseded = row is None or not self.is_current_task_run(row)
                if not superseded:
                    result = InspectionResult(
                        derived={name: entry}, data_version=data_version
                    )
                    # Another squeezed datafile is other data, as for a full
                    # run (see `_record_inspection`): of another version of its
                    # step, written or failed, or written after it had failed.
                    # Read before `_record_steps` records the step anew.
                    replaced, written, failed_before = self._squeezed_replaced(result)
                    changed_data = replaced or (written and failed_before)
                    retired = self._attach_derived(result, row)
                    if self.pk is not None:
                        fields = [*self._DERIVED_FIELDS, "derived_version"]
                        if changed_data:
                            # The other derived files stay of the version
                            # before, so `derived_version` lags and `read`
                            # takes the raw file until a full run
                            self.data_version = row["data_version"] + 1
                            self.data_changed_at = timezone.now()
                            fields += ["data_version", "data_changed_at"]
                        models.Model.save(self, update_fields=fields)
                        if changed_data:
                            Surface.bump_data_version(row["surface_id"])
                        self._record_steps(result)
        except BaseException:
            # The manifests it was attached as are gone with the rollback
            for attname, value in previous.items():
                setattr(self, attname, value)
            if writer is not None:
                writer.delete()
            raise
        if superseded:
            _log.warning(
                "Topography %s was %s while its %s was being renewed; discarding "
                "the files written.",
                self.id,
                "deleted" if row is None else "dispatched again",
                name,
            )
            if row is not None:
                # What the row references now, which this rerun did not touch
                for attname in derived_ids:
                    setattr(self, attname, row[attname])
            if writer is not None:
                writer.delete()
            return False
        transaction.on_commit(lambda: _delete_all(retired))
        return True

    def _derived(self, name):
        """The derived manifest or folder in field `name`, or None.

        None as well when it has been deleted since this instance was loaded, as
        a concurrent refresh does once it has replaced it.
        """
        try:
            return getattr(self, name)
        except self._meta.get_field(name).related_model.DoesNotExist:
            return None

    def _clear_derived(self, name, exc=None):
        """Drop the files of the processing step `name` after running it failed.

        Recorded as the step's failure: the measurement's other derived files are
        kept, and the step's old files deleted once that commits (see
        `_attach_written`).
        """
        step = self._configured_step(name)
        if step is None:
            return
        options = self.inspection_parameters().step_options.get(step.name)
        entry = {
            "version": step_version(step, options),
            "required": bool(getattr(step, "required", False)),
            "error": str(exc) if exc is not None else "failed",
        }
        self._attach_written(name, None, entry)

    def _rerun_step(self, name, st_topo, none_on_error, error_class, description):
        # Read here (by `_make_<name>`), the data is of this measurement's
        # parameters as they are now: `read` takes the squeezed datafile only
        # where it is current. Data handed in by the caller is of unknown
        # provenance, and the files written from it are not taken to be current.
        data_version = self._persisted_data_version() if st_topo is None else None
        try:
            writer, entry = getattr(self, f"_make_{name}")(st_topo=st_topo)
        except SoftTimeLimitExceeded:
            # The worker is out of time, which is no fault of the step
            raise
        except Exception as exc:
            if none_on_error:
                self._clear_derived(name, exc)
                _log.error(
                    "Problems while generating %s for topography %s: %s. "
                    "Saving <None> instead.",
                    description,
                    self.id,
                    exc,
                    exc_info=True,
                )
                return False
            raise error_class(self, str(exc)) from exc
        if entry is None:
            # Not for this kind of measurement
            return False
        # A failure to save is no failure to generate: the previous file stays
        return self._attach_written(name, writer, entry, data_version=data_version)

    def make_thumbnail(self, none_on_error=True, st_topo=None):
        """Renew the thumbnail.

        Parameters
        ----------
        none_on_error: bool
            If True (default), drops the thumbnail if there are any errors.
            If False, exceptions have to be caught outside.

        Raises
        ------
        ThumbnailGenerationException
        """
        self._rerun_step(
            "thumbnail", st_topo, none_on_error, ThumbnailGenerationException,
            "thumbnail",
        )

    def make_pyramid(self, st_topo=None):
        """Write the height pyramid alone, keeping the other derived files.

        The heights are read as `read` reads them: from the squeezed datafile
        where that is current, so that a measurement whose data file is gone
        gets its pyramid too. A failure raises and leaves the measurement as
        it was.

        Returns
        -------
        bool
            Whether a pyramid was written and is the measurement's now: not for
            a kind of measurement the step does not apply to, in a deployment
            that does not run it, or where the measurement was deleted or
            dispatched for processing meanwhile.

        Raises
        ------
        PyramidGenerationException
        """
        if self._task_run is not None:
            # Within a run of this measurement, which guards its own writes. The
            # run has the measurement started, so this comes before the check of
            # the state below.
            return self._rerun_step(
                "pyramid", st_topo, False, PyramidGenerationException, "height pyramid"
            )
        if self.task_state in (self.PENDING, self.STARTED):
            # Being processed by another: that writes the pyramid, for the data
            # as it is then
            return False
        # Outside a run nothing tells whether the measurement was dispatched
        # meanwhile. Stand in for one with the dispatch this instance was loaded
        # with: files written from what it held are not swapped in over those
        # of a later processing (`is_current_task_run`).
        self._task_run = TaskRun(str(self.task_id), self.task_start_time)
        try:
            return self._rerun_step(
                "pyramid", st_topo, False, PyramidGenerationException, "height pyramid"
            )
        finally:
            self._task_run = None

    def make_squeezed(self, none_on_error=True, st_topo=None):
        """Renew the squeezed datafile; the result is saved (see
        `_attach_written`)."""
        self._rerun_step(
            "squeezed", st_topo, none_on_error, SqueezedDatafileGenerationException,
            "squeezed datafile",
        )

    def refresh_bandwidth_cache(self, st_topo=None):
        """Renew bandwidth cache.

        Cache bandwidth for bandwidth plot in database. Data is stored in units of meter.
        """
        if st_topo is None:
            st_topo = self.read()
        for name, value in bandwidth_fields(st_topo).items():
            setattr(self, name, value)

    @property
    def is_metadata_complete(self):
        """Check whether we have all metadata to actually read the file"""
        return (
            self.size_x is not None
            and self.unit is not None
            and self.height_scale is not None
        )

    def inspection_parameters(self, filename=""):
        """What `inspect_datafile` needs to know about this measurement.

        `filename` is the data file's name, which the squeezed datafile is named
        after; reading the measurement does not need it.
        """
        return InspectionParameters(
            name=self.name,
            filename=filename,
            data_source=self.data_source,
            size_x=self.size_x,
            size_y=self.size_y,
            unit=self.unit,
            height_scale=self.height_scale,
            is_periodic=self.is_periodic,
            fill_undefined_data_mode=self.fill_undefined_data_mode,
            detrend_mode=self.detrend_mode,
            instrument_name=self.instrument_name,
            instrument_parameters=self.instrument_parameters,
            thumbnail_format=getattr(
                settings,
                "TOPOBANK_THUMBNAIL_FORMAT",
                defaults.TOPOBANK_THUMBNAIL_FORMAT,
            ),
            visualization_detrend_mode=_visualization_detrend_mode(),
            reject_incomplete_metadata=getattr(
                settings, "TOPOBANK_REJECT_INCOMPLETE_METADATA", False
            ),
            kind=self.kind,
            steps=tuple(
                getattr(
                    settings,
                    "TOPOBANK_PROCESSING_STEPS",
                    defaults.TOPOBANK_PROCESSING_STEPS,
                )
            ),
            step_options=dict(
                getattr(
                    settings,
                    "TOPOBANK_PROCESSING_STEP_OPTIONS",
                    defaults.TOPOBANK_PROCESSING_STEP_OPTIONS,
                )
            ),
        )

    def measurement_ref(self, id=None, ref=None):
        """A reference to this measurement for a reader without database access.

        A workflow runner outside of Django reads measurements from locations it
        is handed. With this reference it reads the raw data file the way
        `read` does without the squeezed datafile: with the parameters the user
        set (size, unit, height scale, detrending, undefined-data fill,
        periodicity, instrument). It never waits for processing::

            ref = topography.measurement_ref(ref=location)
            data = ref.model_dump(mode="json")
            ...
            # In the runner, with `topobank_file_processing`
            topography = MeasurementRef.model_validate(data).read(file)

        The parameters are those the measurement has now; a runner reads the
        same heights as topobank for as long as they are not edited.

        Parameters
        ----------
        id : str, optional
            The label the runner identifies the measurement by; it treats it as
            opaque. (Default: the id of this measurement)
        ref : str, optional
            The location of the data file, as the runner opens it (a storage URI,
            say). (Default: the URL of the data file, `Manifest.url`)

        Returns
        -------
        topobank_file_processing.schemas.MeasurementRef
            `id`, `ref`, `name` (of the measurement), `datafile_format` (None
            to detect the format), `with_instrument_info` and `parameters` (the
            `InspectionParameters`). Validated when built, and again by a runner
            that validates what it is handed.

        Raises
        ------
        ValueError
            The measurement has no data file yet.
        """
        # An upload that has arrived but was not confirmed yet is confirmed,
        # as `read` does (which looks in storage only then)
        if self.datafile is None or not self.datafile.confirm_upload():
            raise ValueError(f"Measurement {self.pk} has no data file.")
        return MeasurementRef(
            id=str(self.pk if id is None else id),
            ref=self.datafile.url if ref is None else ref,
            name=self.name,
            datafile_format=self.datafile_format,
            # An unprocessed measurement is read with the file's instrument
            # information (see `has_instrument_info`)
            with_instrument_info=self.has_instrument_info,
            parameters=self.inspection_parameters(filename=self.datafile.filename),
        )

    def refresh_cache(self, timer=None):
        """
        Inspect datafile and renew cached properties, in particular database entries on
        resolution, size etc. and the squeezed NetCDF representation of the data.

        The two halves of processing, run here in turn:
        `topobank_file_processing.handler.run` reads the file and writes the
        derived files into a fresh storage folder, and `apply_inspection`
        records what it found.
        """
        if timer is None:
            timer = Timer("refresh_cache")

        # Send signal
        _log.debug(f"Sending `pre_refresh_cache` signal from {self}...")
        pre_refresh_cache.send(sender=Topography, instance=self)

        with timer("confirm_upload"):
            # First check if we have a datafile, confirming its upload if it has
            # arrived. This is its processing, so the confirmation must not
            # start another one.
            if not self.datafile.confirm_upload(processed_by=self.pk):
                raise RuntimeError(
                    f"Topography {self.id} does not appear to have a data file. Cannot "
                    f"refresh cached data."
                )

        # Within a run, under the run's folder, so that what the run leaves
        # behind is found by its task id; in a folder of its own for each
        # attempt, as a redelivered message runs again under the same task id
        task_id = None if self._task_run is None else self._task_run.task_id
        if task_id is None:
            folder = self.processing_folder(uuid4().hex)
        else:
            folder = f"{self.processing_folder(task_id)}/{uuid4().hex}"
        storage = DjangoStorage(default_storage)
        # The run reads the file and writes the derived files, the folder's
        # index and its report. What failed it is in the report, with what it
        # found up to then, and its files are deleted. Hence the call is not in
        # the `try` below, which deals with the report: `run` raises only if
        # the report cannot be stored, after deleting its files itself, and
        # then there is neither a file to delete nor a result to record. The
        # error fails the task as it is.
        report = run(
            self.processing_request(folder, task_id=task_id),
            storage,
            timer=timer,
            # The worker is out of time, which is no fault of the file
            reraise=(SoftTimeLimitExceeded,),
        )
        result = report.result
        if report.failed:
            try:
                # Records what the run found, without its files, and raises
                # the error that failed it; a data file missing in storage is
                # reported to the admins
                with missing_file_guard(self.datafile):
                    self._record_report(report, folder)
            finally:
                # The run deleted the files of its steps; its report is
                # referenced by nothing
                storage.delete(result.written_keys())
        try:
            derived = {
                attname: getattr(self, attname) for attname in self._DERIVED_COLUMNS
            }
            try:
                with transaction.atomic():
                    saved = self._record_report(report, folder)
            except BaseException:
                # Back to the derived files the database still has
                for attname, pk in derived.items():
                    setattr(self, attname, pk)
                raise
            if saved and not result.derived:
                # No step ran (the metadata is incomplete), so there is no
                # folder to hold the run's report
                storage.delete(result.written_keys())
        except Exception:
            # If recording failed, the files the run wrote are referenced by
            # nothing and must go. What it found is still recorded, without
            # them.
            storage.delete(result.written_keys())
            self._record_partial(result, folder)
            raise

    def processing_request(self, folder, task_id=None):
        """The request to process this measurement's data file, writing into
        the storage folder `folder` (see `processing_folder`): what
        `topobank_file_processing.handler.run` is given, here or elsewhere."""
        return ProcessingRequest(
            task_id=None if task_id is None else str(task_id),
            measurement=self.pk,
            source=self.datafile.file.name,
            target=folder,
            parameters=self.inspection_parameters(filename=self.datafile.filename),
            data_version=self._persisted_data_version(),
        )

    # The columns the data is computed from: those whose change is a new
    # version of the data (see `save`)
    _DATA_FIELDS = (*sorted(_significant_fields), "instrument_parameters")

    def _persisted_data_version(self):
        """The version of the data this instance's parameters are of: that of
        the row, if the row has the parameters this instance has; else None
        (unknown), e.g. for an instance edited but not saved, or loaded before
        another one saved an edit. Read in one query, so that the version and
        the parameters it is compared with belong together. A measurement
        without a row yet is of its first version."""
        if self.pk is None:
            return self.data_version
        row = (
            type(self)
            .all_objects.filter(pk=self.pk)
            .values("data_version", *self._DATA_FIELDS)
            .first()
        )
        if row is None or not all(
            _same_value(self._meta.get_field(name), row[name], getattr(self, name))
            for name in self._DATA_FIELDS
        ):
            return None
        return row["data_version"]

    def _record_report(self, report, prefix, retired=None, checked=False):
        """Record the run `report` describes, whose files are in the run folder
        `prefix`: the one recording path of every run, in this process
        (`refresh_cache`) or elsewhere (`record_report`).

        A run that failed has what it found recorded, without files (see
        `_record_partial`), and its error raised: the error itself, for a run
        in this process (`RunReport.exception`), else a `TaskBackendError`
        with the run's message and traceback. A run that succeeded is recorded
        in a savepoint (`apply_inspection`), its replaced files added to
        `retired` if given; returns whether it was. The values of a `checked`
        report, from another process, are checked first (a ValueError).
        """
        result = report.result
        if report.failed:
            self._record_partial(result, prefix, checked=checked)
            if report.exception is not None:
                raise report.exception
            raise TaskBackendError(
                report.error.get("message") or "The processing failed.",
                report.error.get("traceback"),
            )
        if result is None:
            raise ValueError("A run that did not fail hands back its result.")
        if checked:
            _validate_inspected_values(result)
        with transaction.atomic():
            return self.apply_inspection(result, prefix=prefix, retired=retired)

    def _record_partial(self, result, prefix, checked=False):
        """Record the fields a run that failed found (`record_failed_inspection`),
        in a savepoint, without masking the run's error: a failure of this
        itself (a value refused, a transaction the error has broken) is only
        logged. Values of a `checked` result, from another process, are
        checked first."""
        if result is None:
            return
        try:
            # Checked as it is built: fields an inspection may not set are
            # refused, and only logged
            found = InspectionResult(fields=result.fields, version=result.version)
            if checked:
                _validate_inspected_values(found)
            with transaction.atomic():
                self.record_failed_inspection(found, prefix=prefix)
        except Exception as exc:
            # The run's error is what matters, not this one
            _log.warning(
                "Not recording what the failed run of topography %s found: %s",
                self.id,
                exc,
            )

    def _own_run_folder(self, prefix):
        """Refuse a `prefix` that is not a run folder of this measurement.

        A result that comes back from another process names the folder its
        files were written to; one that names another measurement's folder, or
        a folder above them all, could have this measurement adopt (and later
        delete) files that are not its own.
        """
        if not _confined_key(prefix, self.processing_folder("").rstrip("/")):
            raise ValueError(
                f"'{prefix}' is not a processing folder of topography {self.id}."
            )

    def apply_inspection(self, result, *, prefix, retired=None):
        """Record an inspection's `result` and swap in the derived files it wrote.

        Writes the fields the result determines, of those a user may edit as well
        only the ones it changed, so that edits made while the file was being
        processed survive; recording them never dispatches the processing again.
        Nothing is written once the run in progress on this instance (see
        `TaskStateModel.run_task` and `complete_task`) has been superseded by a
        newer dispatch, and the files the result references are deleted instead.
        Otherwise the derived files it replaces are deleted once the transaction
        commits, or, given a list `retired`, added to it for the caller to delete.

        The result is checked before anything is written: its version, the fields
        it may set, and that its files lie under `prefix`, a run folder of this
        measurement (see `processing_folder`) in which they were written. Files
        of the result are deleted only from there. Returns whether the result
        was recorded.
        """
        self._own_run_folder(prefix)
        result = _validate_inspection_result(result, prefix)
        return self._record(result, prefix, retired)

    def record_failed_inspection(self, result, *, prefix):
        """Record what a failed inspection found, keeping the derived files.

        The files `result` wrote under `prefix` are deleted (see `_discard`) and
        the previous derived files are kept. Within a run the other fields the
        inspection found are still recorded; outside a run nothing is written.
        `result` and `prefix` are checked as `apply_inspection` checks them.
        Returns whether anything was recorded.
        """
        self._own_run_folder(prefix)
        result = _validate_inspection_result(result, prefix)
        self._discard(result.written_keys(), prefix)
        if self._task_run is None:
            return False
        return self._record(
            InspectionResult(fields=result.fields), prefix, failed=True
        )

    def _record(self, result, prefix, retired=None, failed=False):
        """Set the fields of a checked `result` and record it (see
        `apply_inspection`); of a `failed` inspection, what it found."""
        changed = []
        # Whether the inspection found something else than the one before. A
        # value found for the first time says nothing: a measurement inspected
        # before the field existed gets it without its data having changed.
        altered = False
        # Whether it found other values of what the data is computed from,
        # including ones found for the first time: a new version of the data
        data_altered = False
        # The values the instance had before, which a recording that fails
        # restores: compared with them, what the run found is found again
        # when it is recorded without its files (`_record_partial`)
        before = {}
        for name, value in result.fields.items():
            field = self._meta.get_field(name)
            loaded = _snapshot(getattr(self, field.attname))
            before[field.attname] = getattr(self, field.attname)
            setattr(self, field.attname, _inspected_value(field, value))
            found = getattr(self, field.attname)
            if name not in self._EDITABLE_INSPECTED_FIELDS or found != loaded:
                changed.append(name)
            if (
                loaded is not None
                and name not in self._DESCRIPTIVE_INSPECTED_FIELDS
                and name not in self._COMPUTED_INSPECTED_FIELDS
                and not _same_value(field, found, loaded)
            ):
                altered = True
            if name in self._DATA_FIELDS and not _same_value(field, found, loaded):
                data_altered = True

        previous = {
            attname: getattr(self, attname)
            for attname in (*self._DERIVED_COLUMNS, "data_version", "data_changed_at")
        }
        try:
            return self._record_inspection(
                result,
                prefix,
                changed,
                retired,
                altered=altered,
                failed=failed,
                data_altered=data_altered,
            )
        except BaseException:
            # Back to the derived files the database still has: the ones this
            # result was attached as are gone with the rollback; and to the
            # values the inspection found
            for attname, pk in previous.items():
                setattr(self, attname, pk)
            for attname, value in before.items():
                setattr(self, attname, value)
            raise

    def _squeezed_replaced(self, result):
        """What `result` means for the squeezed datafile, as three flags:
        whether it is of another version of the squeezed step than the one
        recorded, whether it holds the file, and whether the step is recorded
        as having failed before.

        `read` serves the data from that file, and a new version of the step may
        write other values: the data changes once the file of the new version
        is there. A step that failed with the new version wrote no file, and its
        record replaces the one of the version before (`_record_steps`), so
        that the change must be noted for the run that writes the file, however
        often the step fails before.
        """
        entry = result.derived.get(SqueezedStep.name)
        if not entry or self.pk is None:
            return False, False, False
        recorded = (
            self.processing_steps.filter(name=SqueezedStep.name)
            .values_list("version", "succeeded")
            .first()
        )
        if recorded is None:
            return False, "files" in entry, False
        version, succeeded = recorded
        return version != entry["version"], "files" in entry, not succeeded

    def _record_inspection(
        self,
        result,
        prefix,
        changed,
        retired_to=None,
        altered=False,
        failed=False,
        data_altered=False,
    ):
        """Record `result` under the row lock (see `apply_inspection`).

        Increments the data version (`data_version`, and with it the dataset's)
        where the run finds that the data changed: where the inspection found
        something else than the one before (`altered`; `data_altered` where the
        derived files were not computed from it), and, for a run that did not
        fail, where the squeezed datafile `read` serves is another one: of
        another version of its step (written, or failed to be, which leaves
        `read` the raw file), or written after the step had failed. Derived
        files this run wrote for the version before are of the new one. A
        user's edit incremented the version already (`save`). The run that
        writes a measurement's first derived files increments the dataset's
        version only.
        """
        if self.pk is None:
            # A measurement inspected before it was ever saved: nothing can have
            # changed concurrently and nothing references the old files.
            self._adopt_detected_data_history(self.data_history)
            with transaction.atomic():
                retired = self._attach_derived(result, row=None)
                self._save_inspection()
                self._record_steps(result)
            transaction.on_commit(lambda: _delete_all(retired))
            return True

        # A save sets the `auto_now` fields, as it always has
        fields = (
            changed
            + ([*self._DERIVED_FIELDS, "derived_version"] if result.derived else [])
            + [f.name for f in self._meta.concrete_fields if getattr(f, "auto_now", False)]
        )
        with transaction.atomic():
            row = self._lock_row(
                "data_version", "data_history", "surface_id", *self._DERIVED_COLUMNS
            )
            if row is None:
                _log.warning(
                    "refresh_cache: topography %s was deleted while it was being "
                    "processed; discarding the results.",
                    self.id,
                )
                self._discard(result.written_keys(), prefix)
                return False
            if not self.is_current_task_run(row):
                _log.warning(
                    "refresh_cache: topography %s was dispatched again while run "
                    "%s was processing it; discarding the results of this run.",
                    self.id,
                    self.task_id,
                )
                self._discard(result.written_keys(), prefix, row)
                return False
            if self._adopt_detected_data_history(row["data_history"]):
                fields.append("data_history")
            retired = self._attach_derived(result, row)
            # Whether the data changed: values found that are not those found
            # before; values of what the data is computed from that the
            # derived files kept were not computed from (a failed run, or one
            # that found the metadata incomplete), including ones found for the
            # first time; and another squeezed datafile
            changed_data = altered or (
                data_altered and (failed or not result.derived)
            )
            if not failed:
                replaced, written, failed_before = self._squeezed_replaced(result)
                changed_data = changed_data or replaced or (written and failed_before)
            if changed_data:
                # The data is of a new version. Derived files this run wrote
                # for the version before were computed from what it found, and
                # so are of the new one; those of another run (kept by a failed
                # run, one that found the metadata incomplete, or one that ran
                # single steps, see `_attach_written`) are not.
                carried = (
                    not failed
                    and result.complete
                    and bool(result.derived)
                    and self.derived_version == row["data_version"]
                )
                self.data_version = row["data_version"] + 1
                self.data_changed_at = timezone.now()
                fields += ["data_version", "data_changed_at"]
                if carried:
                    self.derived_version = self.data_version
                Surface.bump_data_version(row["surface_id"])
            elif not failed and result.derived and row["derived_id"] is None:
                # The first derived files: the measurement is processed, and
                # what its dataset's analyses computed before may have done
                # without it
                Surface.bump_data_version(row["surface_id"])
            missing = missing_derived_files(result)
            if missing:
                # A measurement with complete metadata is expected to have these;
                # a missing one is a silent data-quality failure that would
                # otherwise be masked by task_state=SUCCESS. We only log
                # (generation stays non-fatal) so monitoring can catch it.
                _log.error(
                    "refresh_cache: topography %s has complete metadata but "
                    "is missing derived files: %s",
                    self.id,
                    ", ".join(missing),
                )
            self._save_inspection(update_fields=fields)
            self._record_steps(result)
            if retired_to is not None:
                # The caller deletes them (see `record_report`)
                retired_to.extend(retired)
            else:
                transaction.on_commit(lambda: _delete_all(retired))
        return True

    def _adopt_detected_data_history(self, current):
        """Take the data history the data file says (`detected_data_history`)
        as the measurement's, where it has none: `current`, as the row holds it
        now, so that a choice the user made while the file was processed
        stands. A history the user has chosen is never replaced. Returns
        whether it was taken."""
        if current is not None or self.detected_data_history is None:
            return False
        self.data_history = self.detected_data_history
        return True

    def _discard(self, keys, prefix, row=None):
        """Delete the files `keys` in the run folder `prefix` that this
        measurement does not reference; keys elsewhere are left alone.

        A result that was applied before, and is now delivered again, references
        files that are still in use. Only this measurement's own derived files can
        reference them: they lie in the folder of the run that wrote them, and a
        copy of a measurement gets derived files of its own. `row` holds the
        derived-file fields as the caller has locked them; without it they are
        read. The files are deleted once the transaction commits.
        """
        keys = {key for key in keys if _confined_key(key, prefix)}
        if not keys:
            return
        if row is None and self.pk is not None:
            row = (
                type(self)
                .all_objects.filter(pk=self.pk)
                .values(*(f"{name}_id" for name in self._DERIVED_FIELDS))
                .first()
            )
        if row is not None and row["derived_id"] is not None:
            keys -= set(
                Manifest.objects.filter(
                    folder_id=row["derived_id"], file__in=keys
                ).values_list("file", flat=True)
            )
        transaction.on_commit(lambda: delete_keys(default_storage, sorted(keys)))

    def record_report(self, report, clean_up=None):
        """End the run that `report` (a `RunReport`, or its dict) describes,
        carried out by the processing backend: the run `report.task_id` of
        this measurement, its files in a folder of their own for each attempt
        within `processing_folder(task_id)`.

        The report is checked first (that its dict can be decoded,
        `validate_report`, its folder within the run's, its values): a report
        that is none fails the run, and the ValueError is raised. A run that failed is recorded as failed, with
        what it found but without its files. A report for a run that is no
        longer in progress (superseded by a newer dispatch, failed as lost, or
        ended already) is discarded, and so are the files of one that cannot be
        recorded.

        Recording does not touch storage: the files are confined to the run's
        folder, and one that was never stored is found when it is read.
        Cleaning up afterwards -- deleting the derived files the report
        replaces, and whatever else the run stored -- may take a while: it is
        described by a JSON-safe dict handed, once the transaction commits, to
        `clean_up`, which runs `Topography.clean_up_run` with it. By default
        that is queued as a Celery task (`tasks.clean_up_processing_run`).

        The result and the new data version where the run found the data
        changed (see `_record_inspection`) are recorded together, in a
        savepoint: a statement of it that the database refuses records nothing
        of the result, and fails the run. Returns whether the end of the run
        was recorded here.
        See `TOPOBANK_PROCESSING_BACKEND` and `topobank.manager.backends`.
        """
        report, unreadable = _decode_report(report)
        task_id = _run_id(report.task_id)
        if report.measurement != self.pk:
            raise ValueError(
                f"The report of measurement {report.measurement!r} is not one of "
                f"topography {self.id}."
            )

        def check():
            if unreadable is not None:
                raise ValueError(f"The report cannot be read: {unreadable}")
            validate_report(report)
            if not _confined_key(report.target, self.processing_folder(task_id)):
                raise ValueError(
                    f"The report names the folder '{report.target}', which is not "
                    f"one of run {task_id}."
                )

        return self._end_backend_run(task_id, report, clean_up, check=check)

    def _end_backend_run(self, task_id, report, clean_up=None, check=None):
        """End the run `task_id` with `report` (see `record_report`), after
        `check`, which raises a ValueError for a report that is none."""
        prefix = self.processing_folder(task_id)
        # Whether `apply_inspection` recorded the result
        settled = []

        def work():
            if check is not None:
                check()
            # The report comes from another process: its values are checked
            # (`checked`). Each recording runs in a savepoint, so that a
            # statement the database refuses leaves the transaction usable for
            # recording the failure.
            settled.append(
                self._record_report(report, prefix, retired=retired, checked=True)
            )

        # The files the result replaces, deleted once the end of the run is
        # recorded (see `clean_up_run`)
        retired = []
        # Raised by `complete_task`, which records a run's failure before it
        # raises: the failure is committed, and the error raised once it is
        failed = None
        with transaction.atomic():
            try:
                ended = self.complete_task(task_id, work)
            except Exception as exc:
                failed = exc
                ended = False
            finally:
                if not any(settled):
                    retired = []
                work_left = {
                    "topography": self.pk,
                    "task_id": task_id,
                    "manifests": [o.pk for o in retired if isinstance(o, Manifest)],
                    "folders": [o.pk for o in retired if isinstance(o, ManifestSet)],
                }
                transaction.on_commit(
                    lambda: (clean_up or _queue_clean_up_run)(work_left)
                )
        if failed is not None:
            raise failed
        return ended

    @staticmethod
    def clean_up_run(work_left):
        """Clean up after a run that `record_report` ended.

        Deletes the derived manifests and folders the run's result replaced, and
        whatever the run stored that its measurement does not reference (see
        `discard_run`). Only derived files are deleted, and only those nothing
        references any more (a measurement, an analysis, a dataset). Safe to run
        again.
        """
        task_id = _run_id(work_left["task_id"])
        not_derived = [kind for kind, _ in Manifest.FILE_KIND_CHOICES if kind != "der"]
        _delete_all(
            _unreferenced(Manifest, work_left["manifests"]).filter(kind="der")
        )
        _delete_all(
            _unreferenced(ManifestSet, work_left["folders"]).exclude(
                files__kind__in=not_derived
            )
        )
        topography = Topography.all_objects.filter(pk=work_left["topography"]).first()
        if topography is not None:
            # Whatever the run stored that its measurement does not reference
            # now, whether or not the result names it
            topography.discard_run(task_id)
        else:
            # Nothing references the files of a measurement that is gone
            folder = _processing_folder(work_left["topography"], task_id)
            delete_keys(default_storage, list_keys(default_storage, folder))

    def processing_folder(self, run):
        """The storage folder in which run `run` of this measurement writes its
        derived files: `<TOPOBANK_PROCESSING_STORAGE_PREFIX>/<id>/<run>`, under
        `new` instead of the id for a measurement that has no row yet.

        The files of a run are deleted only from this folder. The files the run
        replaces are deleted from wherever this measurement referenced them."""
        return _processing_folder("new" if self.pk is None else self.pk, run)

    def discard_run(self, task_id):
        """Delete what the run `task_id` stored and this measurement does not
        reference, e.g. after a run that was lost."""
        prefix = self.processing_folder(_run_id(task_id))
        keys = list_keys(default_storage, prefix)
        if not keys:
            return
        with transaction.atomic():
            # After a result that is being recorded right now, whose files are
            # then referenced
            row = self._lock_row(*(f"{name}_id" for name in self._DERIVED_FIELDS))
            if (
                row is not None
                and str(row["task_id"]) == _run_id(task_id)
                and row["task_state"] == self.STARTED
            ):
                # The run is still in progress; whatever ends it cleans up
                return
            self._discard(keys, prefix, row)

    def task_lost(self, task_id=None):
        """Clean up the files of a run the custodian has failed as lost.

        The run left its files behind, and nothing else deletes them. The
        custodian calls this only once the run can no longer record (see
        `taskapp.custodian`): a run on a backend once it has been failed, a
        Celery run once it is past the task's hard time limit. Files the row
        references are kept (`discard_run`).
        """
        task_id = self.task_id if task_id is None else task_id
        if task_id is not None:
            self.discard_run(task_id)

    def _save_inspection(self, update_fields=None):
        """Save what an inspection found, without dispatching another.

        Writes `update_fields` through `models.Model.save`, bypassing `save`,
        which would dispatch the very processing this is. A measurement without a
        row yet is inserted in full, which dispatches nothing either.
        """
        if self.pk is None:
            self.save()
        else:
            models.Model.save(self, update_fields=update_fields)

    def _attach_derived(self, result, row):
        """Swap in a new derived folder holding the files `result` wrote.

        Creates the folder and the manifests of files already in storage, without
        copying them. For a result that is not `complete` (single steps rerun),
        the files of the other steps are moved over from the current folder.
        Returns the folders that are replaced: the one `row` references (the row
        as locked now, so that files a concurrent refresh swapped in are replaced
        too), or this instance does when there is no row yet. A result without derived entries (metadata
        incomplete) changes nothing.
        """
        if not result.derived:
            return []
        ids = {
            field: getattr(self, f"{field}_id") if row is None else row[f"{field}_id"]
            for field in self._DERIVED_FIELDS
        }
        old_id = ids["derived"]
        files = result.written_files()
        held = self._held_keys(old_id, files) if old_id is not None else set()
        derived_version = (
            self.derived_version if row is None else row["derived_version"]
        )
        if held and held == {item["key"] for item in files}:
            # This result was applied before (a redelivery): keep its files,
            # whose objects a replacement would delete
            for field, pk in ids.items():
                setattr(self, f"{field}_id", pk)
            self.derived_version = derived_version
            return []
        if held:
            # Part of it was applied before: recorded as new, it would adopt
            # files the current folder holds, and retiring that folder would
            # delete them
            raise ValueError(
                "An inspection result repeats only some of the derived files of "
                "the one applied before."
            )

        now = timezone.now()
        new = ManifestSet.objects.create(permissions=self.permissions)
        Manifest.objects.bulk_create(
            [
                Manifest(
                    permissions=self.permissions,
                    folder=new,
                    filename=item["filename"],
                    kind="der",
                    file=item["key"],
                    confirmed_at=now,
                    size_bytes=item.get("size"),
                )
                for item in files
            ]
        )
        if not result.complete and old_id is not None:
            # Keep what the steps that did not run wrote
            rerun = [
                step
                for step in map(self._configured_step, result.derived)
                if step is not None
            ]
            keep = [
                pk
                for pk, filename in Manifest.objects.filter(folder_id=old_id)
                .exclude(filename__in=[item["filename"] for item in files])
                .values_list("pk", "filename")
                # The index and the report of the run that wrote the old folder
                # describe a folder that is no more
                if filename not in RUN_FILENAMES
                and not any(step.owns(filename) for step in rerun)
            ]
            Manifest.objects.filter(pk__in=keep).update(folder=new)

        self.derived = new
        self.derived_version = self._derived_version_after(result, derived_version)

        retired = []
        if old_id is not None:
            old = ManifestSet.objects.filter(pk=old_id).first()
            if old is not None:
                retired.append(old)
        return retired

    def _configured_step(self, name, builtin=True):
        """The configured processing step called `name`, or None.

        With `builtin`, a built-in step of that name stands in for one the
        deployment does not run: its files may still be in the folder, and it
        tells which they are. Writing files takes a step the deployment runs.
        """
        for step in resolve_steps(self.inspection_parameters().steps):
            if step.name == name:
                return step
        return BUILTIN_STEPS.get(name) if builtin else None

    def _held_keys(self, folder_id, files):
        """The storage keys of the written `files` that the derived folder
        `folder_id` holds already."""
        keys = {item["key"] for item in files}
        return set(
            Manifest.objects.filter(folder_id=folder_id, file__in=keys).values_list(
                "file", flat=True
            )
        )

    def _record_steps(self, result):
        """Record which version of each processing step the derived files are of
        (`processing_steps`); after a `complete` result, of exactly its steps."""
        if not result.derived or self.pk is None:
            return
        records = self.processing_steps.all()
        if result.complete:
            records.exclude(name__in=list(result.derived)).delete()
        for name, entry in result.derived.items():
            ProcessingStepRecord.objects.update_or_create(
                topography=self,
                name=name,
                defaults=dict(
                    version=entry["version"],
                    succeeded="files" in entry,
                    error=(entry.get("error") or "")[:4000],
                ),
            )

    def _derived_version_after(self, result, version):
        """The version of the data the derived files are of once the files of
        `result` are swapped in, where they were of `version` before.

        A result's files are of the version the run reports
        (`InspectionResult.data_version`; 0 where unknown). One that replaces
        all derived files (`complete`) leaves them of that version. A rerun of
        single steps leaves the other steps' files as they are: the folder is of
        the older of the two. A rerun that wrote nothing changes nothing.
        """
        written = result.data_version or 0
        if result.complete:
            return written
        if not any("files" in entry for entry in result.derived.values()):
            return version
        return min(version, written)

    def derived_files_are_current(self):
        """Whether the derived files were computed for the data as it is now
        (`derived_version`)."""
        return self.derived_version == self.data_version

    def squeezed_datafile_is_current(self):
        """Whether this measurement has a squeezed datafile that holds the heights
        `read` would compute from the raw file now: there is one, and the
        derived files are current. Nothing waits for processing: where it has
        none, `read` reads the raw file."""
        if not self.derived_files_are_current() or self.derived_id is None:
            return False
        return self.derived_file(SQUEEZED_FILENAME) is not None

    @property
    def adapter(self):
        """The adapter of this measurement's kind (`topobank_file_processing.kinds`), or
        None before its file has been inspected."""
        return None if self.kind is None else get_adapter(self.kind)

    def get_undefined_data_status(self):
        """Get human-readable description about status of undefined data as string."""
        s = self.HAS_UNDEFINED_DATA_DESCRIPTION[self.has_undefined_data]
        if self.has_undefined_data and self.undefined_data_fraction is not None:
            percentage = f"{100 * self.undefined_data_fraction:.2g}"
            s += f" {percentage}% of the data points are undefined."
        if (
            self.fill_undefined_data_mode
            == Topography.FILL_UNDEFINED_DATA_MODE_NOFILLING
        ):
            s += " No correction of undefined data is performed."
        elif (
            self.fill_undefined_data_mode
            == Topography.FILL_UNDEFINED_DATA_MODE_HARMONIC
        ):
            s += (
                " Undefined/missing values are filled in with values obtained from a "
                "harmonic interpolation."
            )
        return s

    def task_worker(self, timer=None):
        self.refresh_cache(timer=timer)

    def ensure_task_started(self):
        """Ensures that the task has started running"""
        if self.task_state == "no" and self.datafile is not None:
            # Note: This should be reworked in the future since this is called via a GET request.
            # The instance may be stale: process the measurement only if it still
            # has not been processed, rather than reprocessing one that has since.
            run_task(self, from_states=(TaskStateModel.NOTRUN,))


class ProcessingStepRecord(models.Model):
    """Which version of a processing step (`topobank_file_processing.steps`) the derived
    files of a measurement are of, and whether the step succeeded.

    One row per measurement and step, replaced by each processing. A measurement
    whose row for a configured step is missing, or of another version, is out of
    date (see the management command ``reprocess_outdated``).
    """

    #: The longest step version (with the digest of its options)
    VERSION_LENGTH = 64

    topography = models.ForeignKey(
        Topography, on_delete=models.CASCADE, related_name="processing_steps"
    )
    name = models.CharField(max_length=64)
    version = models.CharField(max_length=VERSION_LENGTH)
    succeeded = models.BooleanField()
    error = models.TextField(blank=True, default="")
    processed_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["topography", "name"], name="unique_processing_step"
            )
        ]
        indexes = [models.Index(fields=["name", "version"])]

    def __str__(self):
        return f"{self.name} {self.version} of topography {self.topography_id}"
