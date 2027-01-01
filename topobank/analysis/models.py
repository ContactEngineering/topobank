"""
Models related to analyses.
"""

import json
import logging
import warnings
from functools import partial
from typing import Union
from urllib.parse import urlparse

import celery
from django.conf import settings
from django.db import models, transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.urls import resolve
from django.urls.exceptions import Resolver404
from django.utils import timezone
from django.utils.module_loading import import_string

from topobank.authorization.models import EDIT, FULL

from ..authorization import get_permission_model
from ..authorization.mixins import PermissionMixin
from ..authorization.models import AuthorizedManager, ViewEditFull
from ..files.models import ManifestSet
from ..manager.models import Surface, Tag, Topography
from ..settings import defaults
from ..supplib.db import advisory_lock
from ..supplib.dict import (
    decode_constants,
    loads_with_constants_as_strings,
    rename_legacy_file_keys,
    store_split_dict,
)
from ..taskapp.models import Configuration, TaskStateModel
from .registry import WorkflowNotImplementedException, get_implementation

_log = logging.getLogger(__name__)

RESULT_FILE_BASENAME = "result"

#: The largest result file (`result.json`), in bytes, that is kept in the database
#: (`WorkflowResult.result_data`). A larger one is only kept in storage, read
#: from there, and cannot be queried.
RESULT_DATA_MAX_BYTES = 64 * 1024


def _parse_result_file(content):
    """The result in the result file with `content`, as `WorkflowResult.result`
    returns it whichever way it is read: with the keys `__external__` renamed to
    `file`, and the strings "NaN", "Infinity" and "-Infinity" as floats, as they
    come out of `result_data`."""
    return decode_constants(rename_legacy_file_keys(json.loads(content)))


def cascade_or_set_null(collector, field, sub_objs, using):
    """Cascade delete unless the WorkflowResult has a name, in which case set null."""
    from django.db.models import CASCADE, SET_NULL

    named = [obj for obj in sub_objs if obj.name]
    unnamed = [obj for obj in sub_objs if not obj.name]
    if named:
        SET_NULL(collector, field, named, using)
    if unnamed:
        CASCADE(collector, field, unnamed, using)


class WorkflowResult(PermissionMixin, TaskStateModel):
    """
    This class represents the result of a Workflow. It refers to the actual
    implementation of the Workflow and subject of the Workflow and stores its output in
    a folder. There is additional metadata stored in the database, such as the time
    when the Workflow was run and information about the server configuration when the
    Workflow was run.
    """

    #
    # Manager
    #
    objects = AuthorizedManager()

    #
    # Permissions
    #
    permissions = models.ForeignKey(
        getattr(settings, "TOPOBANK_PERMISSION_MODEL", "authorization.PermissionSet"),
        on_delete=models.CASCADE,
        null=True,
    )

    #
    # Workflow result parameters
    #

    # Name of the workflow (replaces the former ForeignKey to the Workflow DB model)
    workflow_name = models.CharField(max_length=255, null=True, db_index=True)

    # Definition of the subject
    subject_topography = models.ForeignKey(
        Topography,
        null=True,
        blank=True,
        on_delete=cascade_or_set_null,
        related_name="workflow_results",
    )
    subject_surface = models.ForeignKey(
        Surface,
        null=True,
        blank=True,
        on_delete=cascade_or_set_null,
        related_name="workflow_results",
    )
    subject_tag = models.ForeignKey(
        Tag,
        null=True,
        blank=True,
        on_delete=cascade_or_set_null,
        related_name="workflow_results",
    )

    # New surface set system (coexists with subject FKs). Each entry records the
    # data version of its surface the result was computed for (see
    # `WorkflowResultSurface`).
    surfaces = models.ManyToManyField(
        Surface,
        blank=True,
        related_name="workflow_result_sets",
        through="WorkflowResultSurface",
    )

    # The data version of the subject (`subject_topography` or
    # `subject_surface`: its `data_version`) the result was computed for,
    # recorded when it is created and when it is submitted. The result is out
    # of date once the subject's version is another one (see `outdated_q`).
    # Null where nothing is recorded: for a tag or a surface set (whose
    # versions are in `WorkflowResultSurface`), and for a result without a
    # subject.
    subject_data_version = models.PositiveIntegerField(
        null=True, blank=True, editable=False
    )
    # Hash of subject IDs for quick lookup of existing results with the same subject set.
    # Prefixed with subject type, e.g. "surfaces:<sha256>".
    subject_hash = models.CharField(
        max_length=128, null=True, blank=True, db_index=True
    )

    # Unique, user-specified name
    name = models.TextField(null=True)

    # user-specified description
    description = models.TextField(
        null=True, blank=True, help_text="Optional description of the analysis."
    )

    # Keyword arguments passed to the Python workflow result function
    kwargs = models.JSONField(default=dict)

    # Metadata describing the report generation
    metadata = models.JSONField(default=dict, blank=True, null=True)

    # Dependencies
    dependencies = models.JSONField(default=dict)

    # While a run polls for an unfinished dependency (see
    # `analysis.tasks.execute_workflow`), when its next poll must have run by.
    # Each poll pushes it on; the custodian fails a row still waiting past it,
    # whose poll was lost (see `analysis.custodian.fail_abandoned_waiters`).
    # None while the row waits for its chord, which no deadline bounds.
    task_wait_deadline = models.DateTimeField(null=True, blank=True)

    # Results
    folder = models.ForeignKey(ManifestSet, on_delete=models.CASCADE, null=True)

    # The result: what the workflow returned, as written to the result file
    # (`result.json`). Everything about a result that can be queried is in here;
    # larger data (the data series of a plot, say) are files of their own in
    # `folder`, which the result names. Written with the file; null while there
    # is no result, if the file is larger than `RESULT_DATA_MAX_BYTES`, and for
    # results from before this field until they are first read (see `result`).
    # `NaN` and `Infinity`, which result files written before non-finite
    # numbers were written as null hold, are stored as the strings of the same name.
    result_data = models.JSONField(null=True, blank=True)

    # Size of the result file in bytes, if known. A result without `result_data`
    # whose size is larger than `RESULT_DATA_MAX_BYTES` is too large to be kept
    # in the database.
    result_size = models.PositiveIntegerField(null=True, blank=True)

    # Bibliography
    dois = models.JSONField(default=list)

    # Server configuration (version information)
    configuration = models.ForeignKey(
        Configuration, null=True, on_delete=models.SET_NULL
    )

    # Timestamp of creation of this WorkflowResult instance
    created_at = models.DateTimeField(auto_now_add=True)

    # Last modification time
    updated_at = models.DateTimeField(auto_now=True)

    # Creator of this WorkflowResult instance
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL
    )

    # Last user updating this WorkflowResult instance (removed reverse relation)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    # Organization owning this WorkflowResult
    owned_by = models.ForeignKey(
        getattr(settings, "TOPOBANK_ORGANIZATION_MODEL", "organizations.Organization"),
        null=True,
        on_delete=models.CASCADE,
    )

    # A mark that the result is out of date whatever its data versions (see
    # `outdated_q`), and since when: the custodian deletes it once that is
    # longer ago than `TOPOBANK_ANALYSIS_DELETE_DELAY`. Topobank itself no
    # longer sets it: a change of the data outdates results through their data
    # versions. It is the way to outdate results for any other reason, e.g. a
    # plugin's data migration for results its workflows now compute
    # differently, which can set it with historical models:
    # `WorkflowResult.objects.filter(...).update(deprecation_time=now())`.
    # Cleared when the result is submitted again (`set_pending_state`).
    deprecation_time = models.DateTimeField(null=True)

    # If set, this result was soft-deleted. Stamped by container cascades (the
    # result rides along when the container it belongs to is soft-deleted) and
    # cleared again by a timestamp-matched restore. The custodian hard-deletes
    # stamped rows after TOPOBANK_DELETE_DELAY.
    deleted_at = models.DateTimeField(null=True)
    # User who soft-deleted this result. NULL when it is not deleted, when the
    # deletion was a system operation, or for results deleted before this
    # field existed. Only meaningful while `deleted_at` is set.
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    # Dispatched by `schedule_workflow`, not `run_task`: a message that waited
    # in a backlogged queue for hours still runs, so a pending row is only
    # declared lost after `TOPOBANK_ANALYSIS_PENDING_HORIZON` (see
    # `analysis.custodian`).
    PENDING_CLAIMS_EXPIRE = False

    class Meta(TaskStateModel.Meta):
        indexes = [
            # Index on task_start_time for ordering recent results
            models.Index(fields=["-task_start_time"], name="result_task_start_idx"),
            # Composite index for filtering by state and ordering by time
            # Used in: WHERE task_state = x ORDER BY task_start_time
            models.Index(
                fields=["task_state", "-task_start_time"], name="result_state_time_idx"
            ),
            # Composite index for filtering by workflow_name and ordering by time
            # Used in: WHERE workflow_name = x ORDER BY task_start_time
            models.Index(
                fields=["workflow_name", "-task_start_time"],
                name="result_workflow_time_idx",
            ),
            # Partial index for active (non-deprecated) results
            # Most common query pattern: active results ordered by time
            # Smaller than full index since it only includes non-deprecated rows
            models.Index(
                fields=["-task_start_time"],
                name="result_active_time_idx",
                condition=Q(deprecation_time__isnull=True),
            ),
            # Composite indexes for filtering by workflow_name + subject and ordering by time
            models.Index(
                fields=["workflow_name", "subject_topography", "-task_start_time"],
                name="result_func_topo_time_idx",
            ),
            models.Index(
                fields=["workflow_name", "subject_surface", "-task_start_time"],
                name="result_func_surf_time_idx",
            ),
            models.Index(
                fields=["workflow_name", "subject_tag", "-task_start_time"],
                name="result_func_tag_time_idx",
            ),
            # Serves the custodian's purge scan (deleted_at < cutoff) and the
            # cascade/restore sweeps that match rows by exact deleted_at.
            models.Index(fields=["deleted_at"], name="result_deleted_at_idx"),
        ]

    def __init__(self, *args, result=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._result = result  # temporary storage
        self._result_cache = None  # cached result, as stored

    def __str__(self):
        return f"WorkflowResult {self.id} on subject {self.subject} with state {self.task_state}"

    @property
    def function(self):
        """Return the Workflow for this result, or None if workflow_name is not set."""
        if self.workflow_name is None:
            return None
        return Workflow(name=self.workflow_name)

    # Fields `set_pending_state` resets besides `PENDING_STATE_FIELDS`
    _PENDING_RESULT_FIELDS = (
        "result_data",
        "result_size",
        "subject_data_version",
        "deprecation_time",
    )

    def save(self, *args, **kwargs):
        """
        Save the WorkflowResult instance to the database.

        This method performs the following steps:
        1. Ensures permissions and folder are set, creating them if necessary.
        2. Calls the superclass's save method to persist the changes to the database and create
           the WorkflowResult instance if it is new.
        3. If a result dictionary was provided during initialization, it stores the result
           in the storage backend and in `result_data`, and clears the temporary
           result storage.

        Note: When a result is given a name, its subject FKs are cleared so that
        named results are not tied to any specific subject and survive subject deletion.

        Parameters
        ----------
        *args : tuple
            Variable length argument list.
        **kwargs : dict
            Arbitrary keyword arguments.
        """

        if self.pk is None and self.subject_data_version is None:
            # Computed for the data as it is now, unless it is submitted later
            # (see `set_pending_state`)
            self.subject_data_version = self._current_subject_data_version()

        # Named results are detached from their subject
        if self.name and (
            self.subject_topography_id is not None
            or self.subject_surface_id is not None
            or self.subject_tag_id is not None
        ):
            self.subject_topography = None
            self.subject_surface = None
            self.subject_tag = None
            if "update_fields" in kwargs and kwargs["update_fields"] is not None:
                kwargs["update_fields"] = list(kwargs["update_fields"]) + [
                    "subject_topography",
                    "subject_surface",
                    "subject_tag",
                ]

        # Ensure permissions and folder are set
        if self.permissions is None:
            _log.debug(
                "WorkflowResult has no permissions. Attempting to create new permission set."
            )
            if self.created_by:
                self.permissions = get_permission_model().objects.create()
                self.permissions.grant(self.created_by, FULL)
            else:
                raise RuntimeError(
                    "WorkflowResult is missing permission set and created_by. Cannot create permissions."
                )
        if self.folder is None:
            self.folder = ManifestSet.objects.create(
                permissions=self.permissions, read_only=True
            )
            if "update_fields" in kwargs:
                if kwargs["update_fields"] is not None:
                    kwargs["update_fields"].append("folder")

        if not self.pk:
            # New instance - ensure creator has EDIT permission
            if self.created_by:
                self.permissions.grant(self.created_by, EDIT)
            else:
                # This should be an error, but v1 does not enforce it like v2 does
                _log.warning("WorkflowResult saved without created_by user set.")

        # If a result dict is given on input, we store it. However, we can only do
        # this once we have an id. This happens during testing.
        # TODO: Fix testing so that we do not need this workaround.
        update_fields = kwargs.get("update_fields")
        if getattr(self, "_surface_versions_pending", False) and (
            update_fields is None or "task_state" in update_fields
        ):
            # The versions of a surface set, read by `set_pending_state`, are
            # written with the save that persists the pending state, and only
            # with that one: another partial save leaves the stored result as
            # it was, with the versions it was computed for. A partial save
            # of the pending state also writes the rest of what
            # `set_pending_state` reset: the row's own version, which goes
            # with the versions of its surfaces, and the task id and start
            # time, without which a run still in progress would keep owning
            # the row (`is_current_task_run`) and record its result, computed
            # for the versions before, under the new ones
            if update_fields is not None:
                kwargs["update_fields"] = list(update_fields) + [
                    name
                    for name in (*self.PENDING_STATE_FIELDS, *self._PENDING_RESULT_FIELDS)
                    if name not in update_fields
                ]
            with transaction.atomic():
                super().save(*args, **kwargs)
                self._record_surface_data_versions()
            self._surface_versions_pending = False
        else:
            super().save(*args, **kwargs)

        # We now have an id
        if self._result:
            content = store_split_dict(self.folder, RESULT_FILE_BASENAME, self._result)
            self._result = None
            self.store_result_data(content)
            WorkflowResult.objects.filter(pk=self.pk).update(
                result_data=self.result_data, result_size=self.result_size
            )

    @property
    def subject(self):
        """
        Return the subject of the WorkflowResult, which can be a Tag, a Topography, or a
        Surface.

        Returns
        -------
        Tag, Topography, Surface, or QuerySet
            The subject of the WorkflowResult. For surface-set analyses with a single
            surface, returns that Surface. For multi-surface sets, returns the queryset.
        """
        if self.subject_topography_id is not None:
            return self.subject_topography
        elif self.subject_surface_id is not None:
            return self.subject_surface
        elif self.subject_tag_id is not None:
            return self.subject_tag
        # Fall back to surfaces M2M for surface-set analyses
        surfaces = self.surfaces.all()
        if surfaces.exists():
            if surfaces.count() == 1:
                return surfaces.first()
            return surfaces
        return None

    @property
    def result(self):
        """
        The result: what the workflow returned, as written to the result file
        (`result.json`), or None if there is none yet.

        It is read from the database (`result_data`). A result without a copy
        there is read from storage, and its copy is filled for the next time, if
        the result has succeeded and the file is small enough. Files of the
        result other than `result.json` are not read: the result names them
        (under the key `file`), and whoever needs them reads them from `folder`.

        Returns
        -------
        dict or None
            The result, if there is one.
        """
        if self._result_cache is None:
            if self.result_data is not None:
                self._result_cache = decode_constants(self.result_data)
            else:
                try:
                    with self.folder.open_file(
                        f"{RESULT_FILE_BASENAME}.json", "rb"
                    ) as f:
                        content = f.read()
                except FileNotFoundError:
                    # Artifact-only workflows (e.g. the v3 map tasks) return
                    # None from their implementation, so no result.json is
                    # stored - honor the documented "None if there is nothing
                    # yet" contract instead of leaking the storage lookup
                    # failure.
                    return None
                if self.pk is not None and self.task_state == self.SUCCESS:
                    known_size = self.result_size
                    if self.store_result_data(content) or known_size is None:
                        # Only for the run that wrote the file: another run
                        # may have replaced it since this instance was loaded
                        WorkflowResult.objects.filter(
                            pk=self.pk,
                            task_id=self.task_id,
                            task_state=self.SUCCESS,
                            result_data__isnull=True,
                        ).update(
                            result_data=self.result_data, result_size=self.result_size
                        )
                else:
                    self._result_cache = _parse_result_file(content)
        return self._result_cache

    @property
    def result_metadata(self):
        """Deprecated alias of `result`."""
        warnings.warn(
            "`WorkflowResult.result_metadata` is deprecated, use `result`.",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.result

    def set_pending_state(self, autosave=True):
        """Reset the task state for a new run, and drop the previous run's
        result with it. Records the data versions the run is computed for (see
        `record_data_versions`); with `autosave=False` they are written by the
        next save, like the other fields reset here.

        A run need not end in `save_result`, which replaces the result: a
        dispatcher other than Celery (`TOPOBANK_WORKFLOW_DISPATCHER`) or an
        implementation may write the result file itself. Its copy is then filled
        when it is first read, from the new file.
        """
        super().set_pending_state(autosave=False)
        self.result_data = None
        self.result_size = None
        self._result_cache = None
        # Like the other fields reset here, the versions are written by the
        # save that persists the pending state (see `save`), not before
        self.subject_data_version = self._current_subject_data_version()
        self._surface_versions_pending = True
        # Computed anew for the data as it is now
        self.deprecation_time = None
        if autosave:
            self.save(
                update_fields=[*self.PENDING_STATE_FIELDS, *self._PENDING_RESULT_FIELDS]
            )

    def refresh_from_db(self, *args, **kwargs):
        """Reload fields from the database. Reloading the task state discards a
        pending state that `set_pending_state(autosave=False)` left unsaved,
        and with it the surface-set versions the next save would write; the
        other fields that `set_pending_state` reset (`PENDING_STATE_FIELDS`,
        `_PENDING_RESULT_FIELDS`) are reloaded with it, so that a later save
        neither takes the row from a run in progress by clearing its task id,
        nor writes the new data version onto the result of the old run."""
        fields = kwargs.get("fields", args[1] if len(args) > 1 else None)
        if (
            getattr(self, "_surface_versions_pending", False)
            and fields is not None
            and "task_state" in fields
        ):
            fields = list(fields) + [
                name
                for name in (*self.PENDING_STATE_FIELDS, *self._PENDING_RESULT_FIELDS)
                if name not in fields
            ]
            if len(args) > 1:
                args = (args[0], fields, *args[2:])
            else:
                kwargs["fields"] = fields
        super().refresh_from_db(*args, **kwargs)
        if fields is None or "task_state" in fields:
            self._surface_versions_pending = False

    #
    # Data versions
    #

    def _current_subject_data_version(self):
        """The data version of `subject_topography` or `subject_surface` as the
        database has it now; None for any other subject."""
        if self.subject_topography_id is not None:
            model, pk = Topography, self.subject_topography_id
        elif self.subject_surface_id is not None:
            model, pk = Surface, self.subject_surface_id
        else:
            return None
        return (
            model.all_objects.filter(pk=pk)
            .values_list("data_version", flat=True)
            .first()
        )

    def record_data_versions(self):
        """Record the data versions of the subject as they are now, as those
        the result is computed for: the subject's (`subject_data_version`, not
        saved here) and those of the surfaces of a surface set
        (`WorkflowResultSurface.data_version`, written to the database).

        Read before the run, so that data that changes while it runs leaves the
        result out of date rather than current."""
        self.subject_data_version = self._current_subject_data_version()
        self._record_surface_data_versions()

    def _record_surface_data_versions(self):
        """Write the data versions the surfaces of the surface set have now as
        those the result is computed for (`WorkflowResultSurface.data_version`)."""
        if self.pk is not None:
            WorkflowResultSurface.objects.filter(workflowresult_id=self.pk).update(
                data_version=Subquery(
                    Surface.all_objects.filter(pk=OuterRef("surface_id")).values(
                        "data_version"
                    )[:1]
                )
            )

    @staticmethod
    def outdated_q(changed_before=None):
        """A condition for the results that are out of date: computed for data
        versions other than the current ones (see `subject_data_version` and
        `WorkflowResultSurface.data_version`), or marked out of date
        (`deprecation_time`). A result for which no version is recorded is not
        out of date by its versions (a tag's, or one without a subject).

        With `changed_before` (a time), only those outdated by their versions
        whose subject's data changed before it (`data_changed_at`); the
        custodian deletes those marked by the time of the mark.
        """

        def differs(version):
            return Q(data_version__lt=version) | Q(data_version__gt=version)

        def changed(prefix=""):
            if changed_before is None:
                return Q()
            return Q(**{f"{prefix}data_changed_at__lt": changed_before})

        recorded = OuterRef("subject_data_version")
        marked = Q(deprecation_time__isnull=False) if changed_before is None else Q()
        return (
            marked
            | Q(
                Exists(
                    Topography.all_objects.filter(
                        differs(recorded),
                        changed(),
                        pk=OuterRef("subject_topography_id"),
                    )
                )
            )
            | Q(
                Exists(
                    Surface.all_objects.filter(
                        differs(recorded),
                        changed(),
                        pk=OuterRef("subject_surface_id"),
                    )
                )
            )
            | Q(
                Exists(
                    WorkflowResultSurface.objects.filter(
                        differs(F("surface__data_version")),
                        changed("surface__"),
                        workflowresult_id=OuterRef("pk"),
                    )
                )
            )
        )

    @classmethod
    def current_q(cls):
        """A condition for the results that are not out of date (see
        `outdated_q`)."""
        return ~cls.outdated_q()

    @property
    def is_outdated(self):
        """Whether the result was computed for data versions other than the
        current ones (see `outdated_q`)."""
        if self.pk is None:
            return False
        return WorkflowResult.objects.filter(self.outdated_q(), pk=self.pk).exists()

    def store_result_data(self, content):
        """Keep the result file with `content` (bytes, as written to storage) in
        `result_data`, if it is small enough, and its size in `result_size`.
        Does not save. Returns whether it is kept.

        The database stores standard JSON only, while an older result file
        may hold `NaN` or `Infinity` (a newer one has null in their place):
        those are kept as strings, which `result` turns
        back into floats. A result file from before the key `file` has its
        `__external__` keys renamed.
        """
        if content is None:
            self.result_data = None
            self.result_size = None
            self._result_cache = None
            return False
        self.result_size = len(content)
        self._result_cache = _parse_result_file(content)
        if len(content) <= RESULT_DATA_MAX_BYTES:
            self.result_data = rename_legacy_file_keys(
                loads_with_constants_as_strings(content)
            )
        else:
            _log.warning(
                "The result file of workflow result %s (%s) is %d bytes, larger "
                "than %d: it is not kept in the database, and cannot be "
                "queried. Write large data into files of their own.",
                self.pk,
                self.workflow_name,
                len(content),
                RESULT_DATA_MAX_BYTES,
            )
            self.result_data = None
        return self.result_data is not None

    @property
    def result_file_name(self):
        """Returns name of the result file in storage backend as string."""
        return f"{RESULT_FILE_BASENAME}.json"

    @property
    def has_result_file(self):
        """Returns True if result file exists in storage backend, else False."""
        return self.folder.exists(self.result_file_name)

    def get_related_surfaces(self):
        """Returns sequence of surface instances related to the subject of this WorkflowResult."""
        return self.subject.get_related_surfaces()

    @property
    def implementation(self):
        return Workflow(name=self.workflow_name).implementation

    def get_celery_queue(self) -> str:
        impl = self.implementation
        if hasattr(impl.Meta, "celery_queue") and impl.Meta.celery_queue is not None:
            # Implementation-specific queue
            queue = impl.Meta.celery_queue
        else:
            # Default queue for workflow result tasks
            queue = settings.TOPOBANK_ANALYSIS_QUEUE
        # Implementations may emit bare logical queue names (e.g. "analysis");
        # translate them to the configured queue so the task routes to a
        # predefined queue. Unknown/already-configured names pass through.
        return getattr(settings, "CELERY_LOGICAL_QUEUE_MAP", {}).get(queue, queue)

    # FIXME: discuss whether to remove this method and use the generic one from PermissionMixin
    # overrides PermissionMixin.authorize_user <- this one returns nothing, raises exception on failure
    # v This one grants the user permission to access the WorkflowResult without permission.
    def authorize_user(
        self, user: settings.AUTH_USER_MODEL, access_level: ViewEditFull = "view"
    ):
        """
        Returns an exception if given user should not be able to see this WorkflowResult.
        """
        super().authorize_user(user, access_level)

        # Disabling automatic permission granting to avoid unintended access
        # if self.is_tag_related:
        #     # Check if the user can access this WorkflowResult
        #     super().authorize_user(user, access_level)

        # # Check if user can access the subject of this WorkflowResult
        # self.subject.authorize_user(user, access_level)
        # self.grant_permission(user, access_level)  # Required so files can be accessed

    @property
    def is_topography_related(self) -> bool:
        """Returns True, if the WorkflowResult subject is a topography, else False."""
        return self.subject_topography_id is not None

    @property
    def is_surface_related(self) -> bool:
        """Returns True, if the WorkflowResult subject is a surface, else False."""
        return self.subject_surface_id is not None

    @property
    def is_tag_related(self) -> bool:
        """Returns True, if the WorkflowResult subject is a tag, else False."""
        return self.subject_tag_id is not None

    @staticmethod
    def Q(subject) -> models.Q:
        """Build a Q object to filter WorkflowResults for a single subject."""
        if isinstance(subject, Tag):
            return models.Q(subject_tag_id=subject.id)
        elif isinstance(subject, Topography):
            return models.Q(subject_topography_id=subject.id)
        elif isinstance(subject, Surface):
            return models.Q(subject_surface_id=subject.id)
        else:
            raise ValueError(
                "`subject` argument must be of type `Tag`, `Topography` or `Surface`, "
                f"not {type(subject)}."
            )

    @staticmethod
    def Qs(user, subjects) -> models.Q | None:
        """Build a Q object to filter WorkflowResults for multiple subjects."""
        tag_ids = []
        topography_ids = []
        surface_ids = []
        for subject in subjects:
            if isinstance(subject, Tag):
                tag_ids.append(subject.id)
            elif isinstance(subject, Topography):
                topography_ids.append(subject.id)
            elif isinstance(subject, Surface):
                surface_ids.append(subject.id)
            else:
                raise ValueError(
                    "`subject` argument must be of type `Tag`, `Topography` or `Surface`, "
                    f"not {type(subject)}."
                )
        query = None
        if tag_ids:
            q = models.Q(subject_tag_id__in=tag_ids) & Q(
                permissions__user_permissions__user=user
            )
            query = q
        if topography_ids:
            q = models.Q(subject_topography_id__in=topography_ids)
            query = query | q if query else q
        if surface_ids:
            q = models.Q(subject_surface_id__in=surface_ids)
            query = query | q if query else q
        return query

    @staticmethod
    def compute_subject_hash(subject_type, subject_ids):
        """Compute a deterministic hash for a set of subject IDs, prefixed by type."""
        from .workflows import compute_subject_hash

        return compute_subject_hash(subject_type, subject_ids)

    def update_subject_hash(self):
        """Recompute and save subject_hash from current subject fields."""
        ids = list(self.surfaces.values_list("id", flat=True))
        if ids:
            self.subject_hash = self.compute_subject_hash("surfaces", ids)
        elif self.subject_topography_id is not None:
            self.subject_hash = self.compute_subject_hash("topography", [self.subject_topography_id])
        elif self.subject_surface_id is not None:
            self.subject_hash = self.compute_subject_hash("surface", [self.subject_surface_id])
        elif self.subject_tag_id is not None:
            self.subject_hash = self.compute_subject_hash("tag", [self.subject_tag_id])
        else:
            self.subject_hash = None
        self.save(update_fields=["subject_hash"])

    def eval_self(self, **auxiliary_kwargs):
        if self.surfaces.exists():
            # New path: use surface set routing
            return self.function.eval_surfaces(
                self,
                **auxiliary_kwargs,
            )

        # Old path: use subject FK
        if self.is_tag_related:
            users = self.permissions.user_permissions.all()
            if users.count() != 1:
                raise PermissionError(
                    "This is a tag WorkflowResult, which should only be assigned to a single "
                    "user."
                )
            self.subject.authorize_user(users.first().user, "view")

        return Workflow(name=self.workflow_name).eval(
            self,
            **auxiliary_kwargs,
        )

    def submit(self, force_submit: bool = False) -> "WorkflowResult":
        with transaction.atomic():
            self.set_pending_state()
            transaction.on_commit(
                partial(dispatch_workflow, self, force_submit)
            )
        return self

    def submit_again(self, force_submit: bool = True) -> "WorkflowResult":
        return self.submit(force_submit=force_submit)

    # v1 only
    def set_name(self, name: str, description: str = None):
        """
        DEPRECATED: v1 use only. Name is now set via normal field update and save.
        Setting a name essentially saves the WorkflowResult, i.e. it is no longer deleted
        when the WorkflowResult subject is deleted.
        """
        self.name = name
        self.description = description
        self.subject_topography = None
        self.subject_surface = None
        self.subject_tag = None
        self.save(
            update_fields=[
                "name",
                "description",
                "subject_topography",
                "subject_surface",
                "subject_tag",
            ]
        )


class WorkflowResultSurface(models.Model):
    """A surface of the surface set of a result (`WorkflowResult.surfaces`),
    with the data version of the surface the result was computed for."""

    workflowresult = models.ForeignKey(WorkflowResult, on_delete=models.CASCADE)
    surface = models.ForeignKey(Surface, on_delete=models.CASCADE)

    # The surface's `data_version` the result was computed for, recorded when
    # the surface is added to the set and when the result is submitted (see
    # `WorkflowResult.record_data_versions`); null if unknown
    data_version = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        # The table of the former automatic through model
        db_table = "analysis_workflowresult_surfaces"
        unique_together = [("workflowresult", "surface")]


def dispatch_workflow(analysis: WorkflowResult, force_submit: bool):
    """
    Hand a WorkflowResult that was just set pending to whatever runs workflows.

    Called in an on_commit hook from every submit path (`WorkflowResult.submit`,
    `Workflow.submit`, `Workflow.submit_for_surfaces`, `Workflow.submit_again`).
    By default this is `submit_analysis_task_to_celery`; a deployment names
    another callable `(analysis, force_submit)` in `TOPOBANK_WORKFLOW_DISPATCHER`
    to run some or all workflows elsewhere. Such a dispatcher must either
    delegate to `submit_analysis_task_to_celery` or set `analysis.task_id` to an
    id of its own right away and drive `task_state` itself: a pending row whose
    `task_id` is still None is reported as failed after
    `TaskStateModel.COMMIT_EXPIRATION` seconds and marked FAILURE by the
    custodian. A dotted path that does not resolve is reported by Django's
    system checks (`manage.py check`, `migrate`), not first at a submit.
    Dependencies scheduled by `schedule_workflow` do not pass through here.
    """
    path = getattr(
        settings, "TOPOBANK_WORKFLOW_DISPATCHER", defaults.TOPOBANK_WORKFLOW_DISPATCHER
    )
    dispatcher = import_string(path) if path else submit_analysis_task_to_celery
    dispatcher(analysis, force_submit)


def submit_analysis_task_to_celery(analysis: WorkflowResult, force_submit: bool):
    """
    Send task to the queue after the WorkflowResult has been created. This is typically run
    in an on_commit hook (see `dispatch_workflow`). Note: on_commit will not execute in
    tests, unless transaction=True is added to pytest.mark.django_db
    """
    from .tasks import schedule_workflow

    # TODO: force_submit is currently hardcoded to True everywhere this is called.
    _log.debug(f"Submitting task for WorkflowResult {analysis.id}...")
    # The row names its task before the task is published: a task that runs at
    # once (and may hand the row on to a chord callback or a re-queued run)
    # must find its own id there, and must not have it overwritten afterwards.
    # Only a row still waiting for its submission is claimed; one a concurrent
    # submission has claimed meanwhile is left to that submission.
    task_id = celery.uuid()
    claimed = WorkflowResult.objects.filter(
        pk=analysis.pk, task_state=WorkflowResult.PENDING, task_id__isnull=True
    ).update(task_id=task_id)
    if not claimed:
        _log.info(
            "WorkflowResult %s was submitted again meanwhile; not submitting it "
            "twice.",
            analysis.id,
        )
        return
    analysis.task_id = task_id
    try:
        schedule_workflow.apply_async(
            args=[analysis.id, force_submit],
            queue=analysis.get_celery_queue(),
            task_id=task_id,
        )
    except Exception as exc:
        # The row names a task that was never queued: fail it, unless it has
        # been taken over meanwhile
        WorkflowResult.objects.filter(
            pk=analysis.pk, task_state=WorkflowResult.PENDING, task_id=task_id
        ).update(
            task_state=WorkflowResult.FAILURE,
            task_error=f"The workflow could not be queued ({exc}). Submit it again.",
            task_end_time=timezone.now(),
        )
        raise


class WorkflowResultStaging(models.Model):
    """The folder a run of a workflow writes its files to while it computes
    (see `topobank.analysis.tasks.execute_workflow`), recorded so that it can
    be found again without the run.

    A run publishes the files and deletes the folder when it ends. A worker
    that is killed (out of memory, hard time limit, restart) does neither, and
    nothing else names the folder: the custodian deletes the folders recorded
    here once they have expired (`custodian.discard_abandoned_staging`).
    """

    #: Deleting the folder deletes its record
    folder = models.OneToOneField(
        ManifestSet, on_delete=models.CASCADE, related_name="+"
    )
    #: The result the run computes. Should it be deleted without the folder
    #: (which shares its permissions and normally goes with them), the record
    #: stays, and leaves the folder to the custodian.
    result = models.ForeignKey(
        WorkflowResult, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    #: The id of the task of the run
    task_id = models.UUIDField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    #: When the worker has killed the run at the latest, so that it can no
    #: longer write to the folder or publish it (`taskapp.utils.hard_deadline`).
    #: Null if that is not known; the folder is then kept.
    expires_at = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=["expires_at"])]

    @classmethod
    def create(cls, result, task_id=None, expires_at=None):
        """Create a staging folder for a run `task_id` of `result`, and its
        record. `expires_at` is when the worker has killed the run at the
        latest, None if that is not known. Returns the folder."""
        with transaction.atomic():
            folder = ManifestSet.objects.create(
                permissions=result.folder.permissions, read_only=True
            )
            cls.objects.create(
                folder=folder, result=result, task_id=task_id, expires_at=expires_at
            )
        return folder

    @staticmethod
    def discard(folder):
        """Delete the staging `folder` with what is left in it, and its
        record: everything a superseded, failed or killed run wrote, and once
        it is published the files it replaced (`tasks._publish`)."""
        # The manifests one by one, so that each takes its file with it
        for manifest in folder.files.all():
            manifest.delete()
        ManifestSet.objects.filter(pk=folder.pk).delete()


class Workflow:
    """
    Workflow represents a registered analysis workflow.

    This is a plain Python class — not a Django model. Workflow metadata is
    derived from the implementation registry at runtime; there is no database
    table for workflows.
    """

    def __init__(self, name: str):
        self.name = name

    def __str__(self):
        return self.name

    def __repr__(self):
        return f"Workflow({self.name!r})"

    def __eq__(self, other):
        if isinstance(other, Workflow):
            return self.name == other.name
        return NotImplemented

    def __hash__(self):
        return hash(self.name)

    @property
    def display_name(self):
        impl = self.implementation
        if impl is not None:
            return impl.Meta.display_name
        return self.name

    @property
    def implementation(self):
        """Return implementation for given subject type.

        Returns
        -------
        AnalysisImplementation instance

        Raises
        ------
        ImplementationMissingException
            in case the implementation is missing
        """
        return get_implementation(name=self.name)

    def has_implementation(self, model_class):
        """
        Returns whether implementation function for a specific subject model exists
        """
        impl = self.implementation
        if impl is not None:
            return impl.has_implementation(model_class)
        return False

    def get_default_kwargs(self):
        """
        Return default keyword arguments as a dictionary.
        """
        impl = self.implementation
        if impl is None:
            return {}
        try:
            params = impl.Parameters
            if params is None:
                return {}
            return params().model_dump()
        except Exception:
            return {}

    def get_kwargs_schema(self):
        """
        JSON schema describing the keyword arguments.
        """
        impl = self.implementation
        if impl is None:
            return {}
        params = impl.Parameters
        if params is not None:
            return params.model_json_schema()
        return {}

    def get_outputs_schema(self) -> list:
        """
        JSON schema describing workflow outputs.

        Returns
        -------
        list
            List of file descriptors with their schemas
        """
        impl = self.implementation
        if impl is not None and hasattr(impl, "get_outputs_schema"):
            return impl.get_outputs_schema()
        return []

    def clean_kwargs(self, kwargs: Union[dict, None], fill_missing: bool = True):
        """
        Validate keyword arguments (parameters) and return validated dictionary

        Parameters
        ----------
        kwargs: Union[dict, None]
            Keyword arguments
        fill_missing: bool, optional
            Fill missing keys with default values. (Default: True)

        Raises
        ------
        pydantic.ValidationError if validation fails
        """
        impl = self.implementation
        if impl is None:
            return kwargs or {}
        if hasattr(impl, "instance_clean_kwargs"):
            return impl.instance_clean_kwargs(kwargs, fill_missing=fill_missing)
        return impl.clean_kwargs(kwargs, fill_missing=fill_missing)

    def get_dependencies(self, analysis):
        impl = self.implementation
        if impl is None:
            return {}
        return impl(**analysis.kwargs).get_dependencies(analysis)

    def eval(self, analysis, **auxiliary_kwargs):
        """
        First argument is the subject of the WorkflowResult (`Surface`, `Topography` or `Tag`).
        """
        impl = self.implementation
        if impl is None:
            raise WorkflowNotImplementedException(self.name, type(analysis.subject))
        runner = impl(**analysis.kwargs)
        return runner.eval(analysis, **auxiliary_kwargs)

    def eval_surfaces(self, analysis, **auxiliary_kwargs):
        """Evaluate using the surfaces M2M path. Routes to existing implementations
        based on surface set size."""
        runner = self.implementation(**analysis.kwargs)
        return runner.eval_surfaces(analysis, **auxiliary_kwargs)

    def submit(
        self,
        user: settings.AUTH_USER_MODEL,
        subject: Union[Tag, Surface, Topography],
        kwargs: dict = None,
        force_submit: bool = False,
    ):
        """
        Submit workflow for a single subject.

        This method does not check permissions. Authorization is the job of
        the API layer that serves topobank (see #1347 and #1466), as for
        `submit_for_surfaces`: the caller must have established that `user`
        may view `subject`, for instance by taking it from a queryset limited
        to what `user` may access.

        Parameters
        ----------
        user : topobank.users.models.User
            User submitting the workflow. Recorded as creator of a new
            WorkflowResult and given edit permission on it; not checked
            against `subject`.
        subject : Tag or Topography or Surface
            Instance which will be subject of the WorkflowResult (first argument of WorkflowResult
            function), already authorized for `user` by the caller.
        kwargs : dict, optional
            Keyword arguments for the function which should be saved to database. If
            None is given, the default arguments for the given WorkflowResult function are
            used. The default arguments are the ones used in the function
            implementation (python function). (Default: None)
        force_submit : bool, optional
            Submit even if WorkflowResult already exists. (Default: False)
        """
        # No permission check here: the caller has authorized `user` for
        # `subject` (see the docstring)

        # Check whether there is an implementation for this Workflow/subject combination
        if not self.has_implementation(type(subject)):
            raise WorkflowNotImplementedException(self.name, type(subject))

        # FIXME!!! Weird things happen is a workflow is triggered before the dataset
        # is fully analyzed and in a SUCCESS state, but tests fail when this is enabled.
        # if hasattr(subject, "get_task_state"):
        #     # Make sure all tasks (e.g. refreshing caches) have completed
        #     if subject.get_task_state() != subject.SUCCESS:
        #         raise SubjectNotReadyException(subject)

        # Make sure the parameters are correct and fill in missing values
        # (will trigger validation error if not)
        kwargs = self.clean_kwargs(kwargs)

        # Query for all existing WorkflowResults with the same parameters
        q = WorkflowResult.Q(subject) & Q(workflow_name=self.name) & Q(kwargs=kwargs)

        # If subject is tag, we need to restrict this to the current user because those
        # WorkflowResults cannot be shared
        if isinstance(subject, Tag):
            q &= Q(permissions__user_permissions__user=user)

        # Serialize the check-then-create against concurrent identical
        # submissions. Without this, two requests for the same
        # subject/workflow/kwargs can both observe "no viable result", both
        # delete the failed set and both create+dispatch a new WorkflowResult,
        # producing duplicate rows and duplicate compute. The advisory lock is
        # released when the surrounding transaction commits.
        with transaction.atomic(), advisory_lock(
            "workflow-submit",
            self.name,
            f"{type(subject).__name__}:{subject.id}",
            json.dumps(kwargs, sort_keys=True, default=str),
        ):
            # All current WorkflowResults for this subject and parameter set.
            # Outdated ones were computed from data that has changed since
            # (e.g. instrument parameters); they must neither be returned nor
            # deleted here, the custodian removes them after a delay.
            existing_analyses = WorkflowResult.objects.for_user(user).filter(
                q, WorkflowResult.current_q()
            )

            # WorkflowResults, excluding those that have failed or that have not
            # been submitted to the task queue for some reason (state "no"t run)
            successful_or_running_analyses = existing_analyses.filter(
                task_state__in=[
                    WorkflowResult.PENDING,
                    WorkflowResult.PENDING_DEPENDENCIES,
                    WorkflowResult.RETRY,
                    WorkflowResult.STARTED,
                    WorkflowResult.SUCCESS,
                ]
            )

            # We submit a new WorkflowResult only if we are either forced to do
            # so or if there is no WorkflowResult with the same parameter
            # pending, running or successfully completed.
            if force_submit or successful_or_running_analyses.count() == 0:
                # Delete *all* existing WorkflowResults with this subject/parameter
                # set (which now may only contain failed ones), excluding
                # saved/named ones (name__isnull is redundant since all saved
                # analyses no longer have subjects)
                existing_analyses.filter(name__isnull=True).delete()

                return self._submit_new_analysis(user, subject, kwargs)
            else:
                # There seem to be viable analyses. Fetch the latest one. Select
                # from the successful/running set, not from all existing analyses:
                # NULL task_start_time (never-run rows) sort last in PostgreSQL,
                # so .last() over the full set could return a NOTRUN row instead
                # of an available SUCCESS one.
                return successful_or_running_analyses.order_by(
                    "task_start_time"
                ).last()

    def _submit_new_analysis(
        self,
        user: settings.AUTH_USER_MODEL,
        subject: Union[Tag, Topography, Surface],
        kwargs: dict,
    ):
        """
        Create and submit a new WorkflowResult analysis.

        Parameters
        ----------
        user: topobank.users.models.User
            User which should see the WorkflowResult.
        subject: Tag or Topography or Surface
            Instance which will be subject of the WorkflowResult.
        kwargs: dict
            Keyword arguments for the function which should be saved to database.

        Returns
        -------
        New WorkflowResult object.
        """
        _log.info(
            f"Submitting new WorkflowResult for user {user}, "
            f"subject {subject}, function {self}, kwargs: {kwargs}"
        )

        with transaction.atomic():
            # Create new entry in the WorkflowResult table and grant access to current user
            create_kwargs = dict(
                workflow_name=self.name,
                kwargs=kwargs,
                created_by=user,
                updated_by=user,
            )
            if isinstance(subject, Tag):
                create_kwargs["subject_tag"] = subject
                create_kwargs["subject_hash"] = WorkflowResult.compute_subject_hash("tag", [subject.id])
            elif isinstance(subject, Topography):
                create_kwargs["subject_topography"] = subject
                create_kwargs["subject_hash"] = WorkflowResult.compute_subject_hash("topography", [subject.id])
            elif isinstance(subject, Surface):
                create_kwargs["subject_surface"] = subject
                create_kwargs["subject_hash"] = WorkflowResult.compute_subject_hash("surface", [subject.id])
            analysis = WorkflowResult.objects.create(**create_kwargs)
            analysis.set_pending_state()
            analysis.permissions.grant_for_user(user, "edit")
            transaction.on_commit(
                partial(dispatch_workflow, analysis, True)
            )
        return analysis

    def submit_for_surfaces(
        self,
        user: settings.AUTH_USER_MODEL,
        surfaces: list,
        kwargs: dict = None,
        owned_by_id=None,
        force_submit: bool = False,
        ignore_existing: bool = False,
    ):
        """
        Submit workflow for a set of surfaces (new surface set system).

        This method does not check permissions. Authorization is the job of
        the API layer that serves topobank (see #1347): the caller must have
        established that `user` may use every surface in `surfaces`, for
        instance by taking them from a queryset limited to what `user` may
        access. `Workflow.submit` follows the same contract.

        Parameters
        ----------
        user : User
            User submitting the workflow. Recorded as creator of a new
            WorkflowResult and given edit permission on it; not checked
            against `surfaces`.
        surfaces : list[Surface]
            List of Surface instances to include in the surface set, already
            authorized for `user` by the caller.
        kwargs : dict, optional
            Keyword arguments for the workflow. (Default: None)
        force_submit : bool, optional
            Submit even if a matching WorkflowResult already exists. (Default: False)
        ignore_existing : bool, optional
            Skip the dedup/existing lookup entirely and always submit a new
            WorkflowResult, without deleting any previous matching result.
            (Default: False)
        """
        from .workflows import SurfaceSet

        surface_set = SurfaceSet(surfaces=[s.id for s in surfaces])

        # No permission check here: the caller has authorized `user` for
        # `surfaces` (see the docstring)

        kwargs = self.clean_kwargs(kwargs)

        if ignore_existing:
            return self._submit_new_analysis_for_surfaces(
                user, surfaces, surface_set, kwargs, owned_by_id=owned_by_id
            )

        # Serialize the check-then-create against concurrent identical
        # submissions (see Workflow.submit for the rationale). The advisory lock
        # is released when the surrounding transaction commits.
        with transaction.atomic(), advisory_lock(
            "workflow-submit-surfaces",
            self.name,
            surface_set.subject_hash,
            json.dumps(kwargs, sort_keys=True, default=str),
        ):
            # Dedup check using subject_hash
            # (Outdated results are skipped, see Workflow.submit.)
            existing = WorkflowResult.objects.filter(
                WorkflowResult.current_q(),
                workflow_name=self.name,
                subject_hash=surface_set.subject_hash,
                kwargs=kwargs,
            )

            successful_or_running = existing.filter(
                task_state__in=[
                    WorkflowResult.PENDING,
                    WorkflowResult.PENDING_DEPENDENCIES,
                    WorkflowResult.RETRY,
                    WorkflowResult.STARTED,
                    WorkflowResult.SUCCESS,
                ]
            )

            if force_submit or successful_or_running.count() == 0:
                existing.filter(name__isnull=True).delete()
                return self._submit_new_analysis_for_surfaces(
                    user, surfaces, surface_set, kwargs, owned_by_id=owned_by_id
                )
            else:
                # Select from the successful/running set (see Workflow.submit).
                return successful_or_running.order_by("task_start_time").last()

    def _submit_new_analysis_for_surfaces(
        self,
        user: settings.AUTH_USER_MODEL,
        surfaces: list,
        surface_set,
        kwargs: dict,
        owned_by_id=None,
    ):
        """Create and submit a new WorkflowResult for a surface set."""
        _log.info(
            "Submitting new surface-set WorkflowResult for user %s, "
            "surfaces %s, function %s, kwargs: %s",
            user,
            [s.id for s in surfaces],
            self,
            kwargs,
        )

        if not owned_by_id:
            owned_by_id = surfaces[0].owned_by_id

        with transaction.atomic():
            analysis = WorkflowResult.objects.create(
                workflow_name=self.name,
                kwargs=kwargs,
                subject_hash=surface_set.subject_hash,
                created_by=user,
                updated_by=user,
                owned_by_id=owned_by_id,
            )
            analysis.surfaces.set(surfaces)
            analysis.set_pending_state()
            analysis.permissions.grant_for_user(user, "edit")
            transaction.on_commit(
                partial(dispatch_workflow, analysis, True)
            )
        return analysis

    def submit_again(self, analysis: WorkflowResult):
        """
        Submit WorkflowResult with same arguments and users.

        Parameters
        ----------
        analysis: WorkflowResult
            WorkflowResult instance to be renewed.

        Returns
        -------
        New WorkflowResult object.
        """
        _log.info(
            f"Renewing WorkflowResult {analysis.id}: Users "
            f"{[user for user, allow in analysis.permissions.get_users()]}, "
            f"function {self}, subject {analysis.subject}, kwargs: {analysis.kwargs}"
        )
        with transaction.atomic():
            analysis.set_pending_state()
            transaction.on_commit(
                partial(dispatch_workflow, analysis, True)
            )
        return analysis


def resolve_workflow(identifier: str | int) -> Workflow:
    """Resolve workflow from name or URL.

    Accepts a plain workflow name string (e.g. 'topobank.testing.test') or a
    URL pointing to the workflow detail endpoint.  Integer IDs are no longer
    supported — workflows have no database primary key.
    """
    # Try as a plain name string
    if isinstance(identifier, str):
        if get_implementation(name=identifier) is not None:
            return Workflow(name=identifier)

        # Try resolving as a URL
        try:
            match = resolve(urlparse(identifier).path)
            name = match.kwargs.get("name")
            if name and get_implementation(name=name) is not None:
                return Workflow(name=name)
        except (Resolver404, Exception):
            pass

    raise ValueError(
        f"Could not resolve Workflow from '{identifier}'. "
        f"No workflow with that name or URL found in registry."
    )
