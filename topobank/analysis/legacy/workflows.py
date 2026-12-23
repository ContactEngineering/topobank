"""
WorkflowImplementation base class and helpers.
"""

import collections
import hashlib
import inspect
import logging
import warnings
from dataclasses import dataclass
from typing import Union

import numpy as np
import pydantic
from muTimer import Timer
from pydantic import field_validator

from ...manager.models import Surface, Tag, Topography
from ...supplib.dict import SplitDictionaryHere
from ..models import Workflow
from ..outputs import get_outputs_schema
from .registry import WorkflowNotImplementedException

_log = logging.getLogger(__name__)

APP_NAME = "analysis"
VIZ_SERIES = "series"


def compute_subject_hash(subject_type: str, subject_ids):
    """Compute a deterministic hash for a set of subject IDs, prefixed by type."""
    sorted_ids = sorted(set(subject_ids))
    key = ",".join(str(sid) for sid in sorted_ids)
    return f"{subject_type}:{hashlib.sha256(key.encode()).hexdigest()}"


class SurfaceSet(pydantic.BaseModel):
    """Validates and normalizes a set of surface IDs for workflow submission."""

    surfaces: list[int]

    @field_validator("surfaces")
    @classmethod
    def validate_surfaces(cls, v):
        if not v:
            raise ValueError("At least one surface required")
        return sorted(set(v))

    @property
    def subject_hash(self) -> str:
        return compute_subject_hash("surfaces", self.surfaces)


class WorkflowError(Exception):
    """Error for signaling problems in workflows."""

    pass


class ContainerProxy(collections.abc.Iterator):
    """
    Proxy class that emulates a SurfaceTopography `Container` and can be used
    to iterate over native SurfaceTopography objects.
    """

    def __init__(self, obj):
        self._obj = obj
        self._iter = iter(obj)

    def __len__(self):
        return len(self._obj)

    def __iter__(self):
        return ContainerProxy(self._obj)

    def __next__(self):
        return next(self._iter).read()


def reasonable_bins_argument(topography):
    """Returns a reasonable 'bins' argument for np.histogram for given topography's heights.

    :param topography: Line scan or topography from SurfaceTopography module
    :return: argument for 'bins' argument of np.histogram
    """
    if topography.is_uniform:
        return int(np.sqrt(np.prod(topography.nb_grid_pts)) + 1.0)
    else:
        return int(
            np.sqrt(np.prod(len(topography.positions()))) + 1.0
        )  # TODO discuss whether auto or this
        # return 'auto'


def _finite_range(values):
    """Smallest and largest finite value of a data series.

    Parameters
    ----------
    values : array_like
        The data.

    Returns
    -------
    list of float or None
        `[minimum, maximum]`, or None if nothing in the series is finite. Series
        can carry NaN (an undefined data point) and infinities (a distribution
        that diverges), neither of which says anything about the extent of the
        data.
    """
    finite = np.asarray(values, dtype=float)
    finite = finite[np.isfinite(finite)]
    if finite.size == 0:
        return None
    return [float(finite.min()), float(finite.max())]


def series_entry(series, file, primary_key="x"):
    """
    The entry for a data series in a result: the name of the file the series is
    written to, and what a plot needs to know about it without reading that
    file.

    A workflow writes each series into a file of its own, and puts the entries
    into its result, e.g.

    ```
    entries = []
    for i, s in enumerate(series):
        filename = f"series-{i}.json"
        analysis.folder.save_json(filename, s, cache_in_db=True)
        entries.append(series_entry(s, filename))
    return {..., "series": entries}
    ```

    Parameters
    ----------
    series : dict
        The data series, with the name of the series (`name`), the data
        (`primary_key` and `y`) and optionally whether it is shown at first
        (`visible`).
    file : str
        Name of the file the series is written to.
    primary_key : str, optional
        The key of the abscissa of the series. Default is 'x'.

    Returns
    -------
    dict
        The entry: `file`, `name`, `nbDataPoints`, `visible` (if given), and
        `xRange` and `yRange` (the extent of the finite data, if there is any).
    """
    entry = {"file": file, "name": series["name"], "nbDataPoints": len(series[primary_key])}
    if "visible" in series:
        entry["visible"] = series["visible"]
    # The extent of the data, recorded here because this is where the series is
    # still in memory. A plot that combines several results needs it to choose a
    # display unit that suits the data, and reading the series back out of the
    # object store to find out would defeat the purpose of writing them into
    # files of their own (ContactEngineering/ce-ui#39).
    for axis, key in (("x", primary_key), ("y", "y")):
        if key in series:
            data_range = _finite_range(series[key])
            if data_range is not None:
                entry[f"{axis}Range"] = data_range
    return entry


def wrap_series(series, primary_key="x"):
    """
    Wrap each data series into a `SplitDictionaryHere` with a consecutive name
    'series-0', 'series-1'. Each `SplitDictionaryHere` is written into a separate
    file by `store_split_dict`.

    Deprecated: write the series with `ManifestSet.save_json` and put their
    `series_entry` into the result.

    Parameters
    ----------
    series : list
        The list of data series to be wrapped.
    primary_key : str, optional
        The primary key for the data series. Default is 'x'.

    Returns
    -------
    wrapped_series : list
        The list of wrapped data series.
    """
    warnings.warn(
        "`wrap_series` is deprecated: write each series with "
        "`ManifestSet.save_json` and put its `series_entry` into the result.",
        DeprecationWarning,
        stacklevel=2,
    )
    wrapped_series = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        for i, s in enumerate(series):
            supplementary = series_entry(s, None, primary_key=primary_key)
            del supplementary["file"]
            wrapped_series.append(
                SplitDictionaryHere(f"series-{i}", s, supplementary=supplementary)
            )
    return wrapped_series


def make_alert_entry(
    level, subject_name, data_series_name, detail_mesg, subject_url=None
):
    """Build string with alert message often used in the functions.

    Parameters
    ----------
    level: str
        One of ['info', 'warning', 'danger'], see also alert classes in bootstrap 4
    subject_name: str
        Name of the subject.
    data_series_name: str
        Name of the data series this applies to.
    detail_mesg: str
        Details about the alert.
    subject_url: str, optional
        URL of the subject. When given, the subject name is rendered as a link;
        otherwise the plain name is used. Analysis workers no longer build routed
        URLs (core is REST/UI-agnostic), so this is left unset there.

    Returns
    -------
    str
    """
    if subject_url:
        subject = f'<a class="alert-link" href="{subject_url}">{subject_name}</a>'
    else:
        subject = subject_name
    message = f"Failure for digital surface twin {subject}, data series '{data_series_name}': {detail_mesg}"
    return dict(alert_class=f"alert-{level}", message=message)


@dataclass
class WorkflowDefinition:
    # We don't allow tags as dependencies
    subject: Union[Surface, Topography] = None

    # Analysis function
    function: Workflow = None

    # Parameters
    kwargs: dict = None


class WorkflowImplementation:
    """Class that holds the actual implementation of a workflow"""

    class Meta:
        celery_queue = None
        implementations = {}
        dependencies = {}

    class Parameters(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(extra="forbid")

    # Optional outputs declaration - subclasses can define an Outputs class
    Outputs = None

    def __init__(self, **kwargs):
        self._kwargs = self.Parameters(**kwargs)

    @property
    def kwargs(self):
        return self._kwargs

    def _run_implementation(self, implementation, analysis, auxiliary_kwargs):
        """Invoke an implementation method with timing.

        The caller (the task runner) provides a ``timer`` (a ``muTimer.Timer``
        instance) via ``auxiliary_kwargs``. It is exposed to implementations as
        ``self.timer`` (so they can time individual steps, which nest under the
        workflow node) and is used here to record the total run time of the
        workflow under its name. Only keyword arguments the implementation
        actually accepts are forwarded, so the runner can pass extra context
        (e.g. ``timer``) without every implementation having to declare it.
        """
        self.timer = auxiliary_kwargs.get("timer") or Timer()
        signature = inspect.signature(implementation)
        accepts_var_keyword = any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in signature.parameters.values()
        )
        # Forward the same timer instance so any sub-steps an implementation
        # times nest under the workflow's own timing node.
        forwarded = {**auxiliary_kwargs, "timer": self.timer}
        if not accepts_var_keyword:
            forwarded = {
                k: v for k, v in forwarded.items() if k in signature.parameters
            }
        with self.timer(self.Meta.name):
            return implementation(analysis, **forwarded)

    def eval(self, analysis, **auxiliary_kwargs):
        if analysis.subject is None and analysis.surfaces.exists():
            return self.eval_surfaces(analysis, **auxiliary_kwargs)
        implementation = self.get_implementation(analysis.subject.__class__)
        result = self._run_implementation(implementation, analysis, auxiliary_kwargs)
        if result is not None:
            warnings.warn(
                f"Workflow implementation '{self.Meta.name}' returned a result of type {type(result)}. "
                f"Returning results from workflows is deprecated. Please store results as files instead.",
                DeprecationWarning,
            )
        return result

    def eval_surfaces(self, analysis, **auxiliary_kwargs):
        """Evaluate using the surfaces M2M. Routes to existing implementations
        based on surface set size."""
        surfaces = list(analysis.surfaces.all())
        n = len(surfaces)

        if n > 1:
            if not self.has_implementation(Tag):
                raise WorkflowNotImplementedException(self.Meta.name, Tag)
            impl = self.get_implementation(Tag)
        elif n == 1:
            if self.has_implementation(Surface):
                impl = self.get_implementation(Surface)
            elif self.has_implementation(Topography):
                impl = self.get_implementation(Topography)
            else:
                raise WorkflowNotImplementedException(self.Meta.name, Surface)
        else:
            raise ValueError("No surfaces in analysis")

        result = self._run_implementation(impl, analysis, auxiliary_kwargs)
        if result is not None:
            warnings.warn(
                f"Workflow implementation '{self.Meta.name}' returned a result of type {type(result)}. "
                f"Returning results from workflows is deprecated. Please store results as files instead.",
                DeprecationWarning,
            )
        return result

    @classmethod
    def clean_kwargs(cls, kwargs: Union[dict, None], fill_missing: bool = True):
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
        if kwargs is None:
            if fill_missing:
                return cls.Parameters().model_dump()
            else:
                return {}
        else:
            return cls.Parameters(**kwargs).model_dump(exclude_unset=not fill_missing)

    @classmethod
    def get_outputs_schema(cls) -> list:
        """
        Get JSON schema for declared outputs.

        Returns
        -------
        list
            List of file descriptors with their schemas
        """
        return get_outputs_schema(getattr(cls, "Outputs", None))

    @classmethod
    def download_layout(cls, result, filenames):
        """
        How the files of `result` appear in a downloaded archive (see
        `topobank.analysis.export_zip`).

        A workflow overrides this to present its files differently from how
        they are stored, e.g. to rename or renumber them, without touching
        storage.

        Parameters
        ----------
        result : topobank.analysis.models.WorkflowResult
            The result being bundled.
        filenames : list of str
            The names of the files of `result` that go into the archive,
            relative to its folder.

        Returns
        -------
        dict
            Maps a stored filename to `(archive filename, content)`: `content`
            is None to copy the stored file, or bytes to write instead of it.
            Files not in the mapping are copied under their stored names. The
            default changes nothing. Archive filenames are relative paths
            within the result's directory (no ``..``, no leading ``/``), and
            no two files may share one; a layout that does not keep to this,
            or raises, is ignored and the files are bundled as stored.
        """
        return {}

    def get_implementation(self, model_class):
        """Returns the implementation function for a specific subject model"""
        try:
            name = self.Meta.implementations[model_class]
        except KeyError:
            raise WorkflowNotImplementedException(self.Meta.name, model_class)
        return getattr(self, name)

    @classmethod
    def has_implementation(cls, model_class):
        """
        Returns whether implementation function for a specific subject model exists
        """
        return model_class in cls.Meta.implementations

    def get_dependencies(self, analysis):
        """Return dependencies required for running analysis for `subject`"""
        _log.debug(
            f"Checking whether analysis function '{self.Meta.name}' has "
            f"dependency function for subject {analysis.subject} ..."
        )

        try:
            dependencies = self.Meta.dependencies
        except AttributeError:
            _log.debug("No dependency definition found.")
            return []

        # Surface set path: route based on surface count
        if analysis.surfaces.exists():
            return self._get_dependencies_for_surfaces(analysis, dependencies)

        try:
            dependency_func = getattr(self, dependencies[analysis.subject.__class__])
            _log.debug("Dependency function exists.")
        except KeyError:
            _log.debug(f"No dependency function for subject {analysis.subject} found.")
            dependencies = []
        else:
            dependencies = dependency_func(analysis)
        return dependencies

    def _get_dependencies_for_surfaces(self, analysis, dependencies):
        """Route dependency resolution based on surface set size."""
        surfaces = list(analysis.surfaces.all())
        n = len(surfaces)

        # More than one surface → use Tag-based dependency function
        if n > 1:
            dep_key = Tag
        # Exactly one surface → prefer Surface, fall back to Topography
        elif n == 1:
            dep_key = Surface if Surface in dependencies else Topography
        else:
            return []

        try:
            dependency_func = getattr(self, dependencies[dep_key])
            _log.debug("Dependency function exists for %s.", dep_key)
        except KeyError:
            _log.debug("No dependency function for surfaces (key=%s) found.", dep_key)
            return []

        return dependency_func(analysis)

    @staticmethod
    def _get_app_config_for_obj(klass):
        """For given object, find out app config it belongs to."""
        from django.apps import apps

        search_path = klass.__module__
        if search_path.startswith("topobank."):
            search_path = search_path[9:]  # otherwise app from topobank are not found
        app = None
        while app is None:
            try:
                app = apps.get_app_config(search_path)
            except LookupError:
                if ("." not in search_path) or app:
                    break
                search_path, _ = search_path.rsplit(".", 1)
        return app
