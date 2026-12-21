import json
import logging

from django.db.models import F, Q
from django.http import Http404

from topobank.analysis.models import Workflow, WorkflowResult
from topobank.analysis.registry import (
    WorkflowNotImplementedException,
    get_implementation,
)
from topobank.manager.models import Surface, Tag, Topography
from topobank.manager.utils import demangle_content_type, subjects_to_dict

_log = logging.getLogger(__name__)


class TooManySubjectsError(ValueError):
    """More subjects were named than one controller handles."""


class AnalysisController:
    """Retrieve and toggle status of analyses"""

    queryset = WorkflowResult.objects.all().select_related(
        "subject_topography",
        "subject_surface",
        "subject_tag",
    )

    #: The most subjects a controller handles, counting the measurements added
    #: for their datasets. Every subject is looked up, serialized and possibly
    #: analyzed, so whoever names the subjects decides how much work that is.
    max_nb_subjects = 1000

    #: The most analyses one call of `trigger_missing_analyses` starts. The
    #: rest is started by the calls that follow: whoever waits for results asks
    #: again.
    max_nb_triggered = 200

    def __init__(
        self,
        user,
        subjects=None,
        workflow=None,
        workflow_name=None,
        kwargs=None,
        with_children=True,
    ):
        """
        Construct a controller object that filters for specific user, subjects,
        functions, and function arguments. Without subjects, there are no
        analyses.

        Parameters
        ----------
        user : topobank.manager.models.User
            Currently logged-in user.
        subjects : list of Tag, Topography or Surface, or dict, optional
            Subjects for which to filter analyses, as instances or as a
            dictionary of ids (names, for tags) by type of subject. Subjects
            that the user cannot view are dropped. (Default: None)
        workflow : Workflow, optional
            Workflow function object. (Default: None)
        workflow_name : str, optional
            Name of analysis function. (Default: None)
        with_children : bool, optional
            Also return analyses of children, i.e. of topographies that belong
            to a surface. (Default: True)
        """
        self._user = user

        self._workflow = workflow
        if self._workflow is None:
            if workflow_name is not None:
                if get_implementation(name=workflow_name) is None:
                    raise Http404(f"Workflow '{workflow_name}' not found in registry.")
                self._workflow = Workflow(name=workflow_name)
        if self._workflow is None:
            raise ValueError(
                "Please restrict this analysis controller to a specific workflow."
            )

        # Validate (and type convert) kwargs
        if kwargs is None or kwargs == {}:
            self._kwargs = None
        else:
            self._kwargs = self._workflow.clean_kwargs(kwargs)

        # The subjects the user may view, with the measurements of datasets
        self._subjects = None
        if subjects is not None:
            self._subjects = self._authorized_subjects(subjects)
            if with_children:
                self._subjects = self._with_children(self._subjects)

        # Find the latest analyses for which the user has read permission for the related data
        self._analyses = self._get_latest_analyses()

        self._reset_cache()

    def _check_nb_subjects(self, nb_subjects):
        if nb_subjects > self.max_nb_subjects:
            raise TooManySubjectsError(
                f"Too many subjects: at most {self.max_nb_subjects}, counting the "
                "measurements of datasets, can be analyzed in one request."
            )

    def _authorized_subjects(self, subjects):
        """
        The subjects that the user may view, of those given as instances or as
        a dictionary of ids (names, for tags) by type of subject.

        Costs one query per type of subject, however many subjects there are.
        """
        # Sort by type what was asked for
        by_instance = not isinstance(subjects, dict)
        requested = {}
        if by_instance:
            for subject in subjects:
                requested.setdefault(type(subject), []).append(subject)
        else:
            for name, keys in subjects.items():
                if not isinstance(keys, (list, tuple)):
                    raise ValueError(f"Malformed subjects of type '{name}'.")
                model = demangle_content_type(name).model_class()
                requested.setdefault(model, []).extend(keys)
        self._check_nb_subjects(sum(len(keys) for keys in requested.values()))

        authorized = []
        for model, keys in requested.items():
            if model is Tag:
                # A tag is visible to everyone; `authorize_user` restricts what
                # is found through it to the datasets the user may view
                tags = keys if by_instance else Tag.objects.filter(name__in=keys)
                for tag in tags:
                    tag.authorize_user(self._user, "view")
                    authorized.append(tag)
            elif model in (Surface, Topography):
                visible = model.objects.for_user(self._user)
                if by_instance:
                    visible_ids = set(
                        visible.filter(id__in=[s.id for s in keys]).values_list(
                            "id", flat=True
                        )
                    )
                    authorized += [s for s in keys if s.id in visible_ids]
                else:
                    authorized += list(visible.filter(id__in=keys))
            else:
                raise ValueError(f"Cannot analyze subjects of type '{model}'.")
        return authorized

    def _with_children(self, subjects):
        """
        `subjects` with the measurements of the datasets among them. Measurements
        inherit the permissions of their dataset, so there is nothing to check.
        """
        surfaces = [s for s in subjects if isinstance(s, Surface)]
        if surfaces:
            # One more than is allowed is enough to tell that there are too many
            children = Topography.objects.filter(surface__in=surfaces)
            subjects = list(set(subjects) | set(children[: self.max_nb_subjects + 1]))
            self._check_nb_subjects(len(subjects))
        return subjects

    def _reset_cache(self):
        self._dois = None
        self._unique_kwargs = None
        self._has_nonunique_kwargs = None
        self._subjects_without_analysis_results = None

    @property
    def dois(self):
        if self._dois is None:
            self._dois = self._get_dois()
        return self._dois

    @property
    def unique_kwargs(self):
        if self._unique_kwargs is None:
            self._unique_kwargs, self._has_nonunique_kwargs = self._get_unique_kwargs(
                self._parameter_source()
            )
        return self._unique_kwargs

    @property
    def has_nonunique_kwargs(self):
        if self._has_nonunique_kwargs is None:
            self._unique_kwargs, self._has_nonunique_kwargs = self._get_unique_kwargs(
                self._parameter_source()
            )
        return self._has_nonunique_kwargs

    @property
    def subjects_without_analysis_results(self):
        if self._subjects_without_analysis_results is None:
            self._subjects_without_analysis_results = (
                self._get_subjects_without_analysis_results()
            )
        return self._subjects_without_analysis_results

    @property
    def workflow(self):
        return self._workflow

    @property
    def subjects(self):
        return self._subjects

    @property
    def subjects_dict(self):
        # The following is needed for re-triggering analyses, now filtered
        # in order to trigger only for subjects which have an implementation
        return None if self._subjects is None else subjects_to_dict(self._subjects)

    def get(self, task_states=None, has_result_file=None):
        """
        Return list of analyses filtered by arguments (if present).

        Parameters
        ----------
        task_states : list of str, optional
            List of task states to filter for, e.g. ['su', 'fa'] to filter for
            success and failure. (Default: None)
        has_result_file : boolean, optional
            If true, only return analyses that have a results file. If false,
            return analyses without a results file. Don't filter for results
            file if unset. (Default: None)
        """
        if task_states is None:
            if has_result_file is None:
                analyses = self._analyses
            else:
                analyses = [
                    analysis
                    for analysis in self._analyses
                    if analysis.has_result_file == has_result_file
                ]
        else:
            if has_result_file is None:
                analyses = [
                    analysis
                    for analysis in self._analyses
                    if analysis.task_state in task_states
                ]
            else:
                analyses = [
                    analysis
                    for analysis in self._analyses
                    if analysis.task_state in task_states
                    and analysis.has_result_file == has_result_file
                ]
        return analyses

    def __len__(self):
        return len(self._analyses)

    def _get_latest_analyses(
        self, include_deprecated=False, latest_first=None, also=None
    ):
        """
        Get the latest analyses.

        `also` are ids of further results to return, results of other users
        that `trigger_missing_analyses` found the user may view and reuses. The
        query stays lazy either way: it reads the results when they are used,
        which may be after the analyses just submitted have run.

        Outdated results (computed from data that has changed since, see
        `WorkflowResult.outdated_q`) are left out unless `include_deprecated`
        is set: without them, their subjects count as missing and are computed
        again.

        `latest_first` is the ordering that decides which analysis of a
        subject is the latest one; by default the one started last.

        The returned queryset comprises only the latest analyses, so for each
        subject there should be at most one result. Only analyses for the
        given function are returned and only analyses which should be visible
        for the given user.

        It is not guaranteed that there are results for the returned analyses
        or if these analyses are marked as successful.
        """
        # No subjects, no results: there is no listing every result of a
        # workflow, whatever the keyword arguments
        if self._subjects is None or len(self._subjects) == 0:
            return []

        # Query for user, function and subjects
        query = Q(permissions__user_permissions__user=self._user) & Q(
            workflow_name=self._workflow.name
        )
        if not include_deprecated:
            query &= WorkflowResult.current_q()

        # Query for subjects
        query = WorkflowResult.Qs(self._user, self._subjects) & query

        # Add kwargs (if specified)
        if self._kwargs is not None:
            query = Q(kwargs=self._kwargs) & query

        if latest_first is None:
            latest_first = ["-task_start_time"]

        # Find and return analyses
        qs = (
            self.queryset.filter(query)
            .order_by(
                "subject_topography_id",
                "subject_surface_id",
                "subject_tag_id",
                *latest_first,
            )
            .distinct(
                "subject_topography_id",
                "subject_surface_id",
                "subject_tag_id",
            )
        )
        if also:
            qs = self.queryset.filter(
                Q(pk__in=qs.values("pk")) | Q(pk__in=also)
            ).order_by("subject_topography_id", "subject_surface_id", "subject_tag_id")

        return qs

    def _get_subjects_without_analysis_results(self):
        """Find analyses that are missing (i.e. have not yet run)"""
        # collect subjects for which an analysis instance is missing
        subjects_with_analysis_results = {
            analysis.subject for analysis in self._analyses
        }
        if self._subjects is None or len(self._subjects) == 0:
            # If the no subjects are specified, then there are no subjects without
            # analysis result by definition. This controller is then simply returning
            # the analyses that have run.
            subjects_without_analysis_results = []
        else:
            subjects_without_analysis_results = [
                subject
                for subject in self._subjects
                if subject not in subjects_with_analysis_results
            ]
        return subjects_without_analysis_results

    def _parameter_source(self):
        """
        Latest analyses whose keyword arguments are the user's last choice.

        Deprecated results count too: a subject whose only result was
        invalidated must be recomputed with the parameters chosen for it, not
        with the defaults.

        The latest analysis is the one submitted last, not the one started
        last: a deprecated analysis that never ran has no start time, and
        PostgreSQL sorts NULL first in descending order, so it would otherwise
        override the parameters of a newer analysis.
        """
        return self._get_latest_analyses(
            include_deprecated=True,
            latest_first=[
                F("task_submission_time").desc(nulls_last=True),
                "-created_at",
                "-id",
            ],
        )

    def _get_unique_kwargs(self, analyses=None):
        """
        Collect all keyword arguments and return only those that are common to
        every analysis with an identical value.

        A key is kept only if it is present in *all* analyses with the same
        value; a key that is missing from, or differs in, any analysis is
        dropped. The returned dict is a fresh copy, so callers may mutate it
        without touching any analysis's stored ``kwargs``.
        """
        unique_kwargs = None
        has_nonunique_kwargs = False
        if analyses is None:
            analyses = self._analyses
        for analysis in analyses:
            kwargs = analysis.kwargs
            if unique_kwargs is None:
                unique_kwargs = dict(kwargs)  # copy: never alias analysis.kwargs
            else:
                for key in list(unique_kwargs):
                    if key not in kwargs or kwargs[key] != unique_kwargs[key]:
                        # Drop keys that are absent from or differ in this analysis
                        del unique_kwargs[key]
                        has_nonunique_kwargs = True
        return {} if unique_kwargs is None else unique_kwargs, has_nonunique_kwargs

    def _reusable_results(self, planned):
        """
        The results `Workflow.submit` would hand back for ``planned``, a list of
        ``(subject, kwargs)`` with cleaned keyword arguments, instead of
        starting an analysis: current, viable results with these parameters
        that the user can see, also through the anonymous user or an
        organization. Results of tags count only with a permission of the user
        itself, as in `submit`. Returns them by subject.

        This controller lists only the results the user holds a permission on,
        so without this a subject whose result reaches the user otherwise would
        stay missing for good: each call would submit it again, get the same
        result back and, at the cap on starts, keep the subjects after it from
        ever being started.
        """
        by_kwargs = {}
        for subject, kwargs in planned:
            key = json.dumps(kwargs, sort_keys=True, default=str)
            by_kwargs.setdefault(key, (kwargs, []))[1].append(subject)
        if not by_kwargs:
            return {}
        query = Q()
        for kwargs, subjects in by_kwargs.values():
            query |= WorkflowResult.Qs(self._user, subjects) & Q(kwargs=kwargs)
        results = (
            self.queryset.filter(
                query,
                # As in `submit`: an outdated result is not handed back
                WorkflowResult.current_q(),
                pk__in=WorkflowResult.objects.for_user(self._user).values("pk"),
                workflow_name=self._workflow.name,
                task_state__in=[
                    WorkflowResult.PENDING,
                    WorkflowResult.PENDING_DEPENDENCIES,
                    WorkflowResult.RETRY,
                    WorkflowResult.STARTED,
                    WorkflowResult.SUCCESS,
                ],
            )
            .order_by(
                "subject_topography_id",
                "subject_surface_id",
                "subject_tag_id",
                "kwargs",
                F("task_start_time").desc(nulls_last=True),
            )
            .distinct(
                "subject_topography_id",
                "subject_surface_id",
                "subject_tag_id",
                "kwargs",
            )
        )
        wanted = {
            (subject, json.dumps(kwargs, sort_keys=True, default=str))
            for subject, kwargs in planned
        }
        reusable = {}
        for result in results:
            key = (result.subject, json.dumps(result.kwargs, sort_keys=True, default=str))
            if key in wanted:
                reusable[result.subject] = result
        return reusable

    def trigger_missing_analyses(self):
        """
        Automatically trigger analyses for missing subjects (tags,
        topographies or surfaces).

        A subject whose previous result was invalidated is recomputed with the
        keyword arguments of that result; any other missing subject uses the
        keyword arguments common to all selected subjects. Keyword arguments
        given to the controller override both.

        For a user who is not signed in, analyses are started with the default
        keyword arguments of the workflow only, and not at all if the
        controller was given other ones. Everyone who is not signed in shares
        one user and its results, so this bounds what they can have computed
        to one analysis per subject and workflow: choosing parameters, each
        choice a new computation, needs an account.

        At most `max_nb_triggered` analyses are started per call. The subjects
        left over stay without a result and are picked up by the next call.
        """
        if self._user.is_authenticated:
            defaults = None
        else:
            defaults = self._workflow.clean_kwargs(None)
            if self._kwargs is not None and self._kwargs != defaults:
                return

        # A subject whose result was invalidated is recomputed with the
        # parameters of that result. Other missing subjects get the parameters
        # common to all selected subjects.
        previous_kwargs = {}
        if defaults is None and self.subjects_without_analysis_results:
            for analysis in self._parameter_source():
                previous_kwargs.setdefault(analysis.subject, analysis.kwargs)

        planned = []
        for subject in self.subjects_without_analysis_results:
            if not subject.is_shared(self._user):
                continue
            if defaults is not None:
                kwargs = dict(defaults)
            else:
                kwargs = dict(previous_kwargs.get(subject, self.unique_kwargs))
                # Manually provided function kwargs override those of prior analyses
                if self._kwargs is not None:
                    kwargs.update(self._kwargs)
            if self._workflow.has_implementation(type(subject)):
                # As `submit` does, so that they compare with stored results
                kwargs = self._workflow.clean_kwargs(kwargs)
            planned.append((subject, kwargs))

        # Results that reach the user other than through a permission of its own
        # are what `submit` would return: they are shown, not submitted, and do
        # not count against the cap on starts
        reused = self._reusable_results(planned)

        nb_triggered = 0
        for subject, kwargs in planned:
            if subject in reused:
                continue
            if nb_triggered >= self.max_nb_triggered:
                _log.info(
                    f"Triggered workflow '{self._workflow.name}' for "
                    f"{nb_triggered} subjects; leaving the remaining ones to the "
                    "next request."
                )
                break
            try:
                triggered_analysis = self._workflow.submit(
                    self._user, subject, kwargs=kwargs
                )
                nb_triggered += 1
                _log.info(
                    f"Triggered workflow '{self._workflow.name}' for "
                    f"{subject} with kwargs '{triggered_analysis.kwargs}' "
                    f"(result id {triggered_analysis.id})."
                )
            except WorkflowNotImplementedException:
                _log.info(
                    f"Did NOT trigger workflow '{self._workflow.name}' because it "
                    f"does not have an implementation for {subject}."
                )

        # Now all subjects which needed to be triggered, should have been triggered with common arguments if possible
        # collect information about available analyses again.
        if nb_triggered > 0 or reused:
            self._analyses = self._get_latest_analyses(
                also=[result.id for result in reused.values()]
            )
            self._reset_cache()

    def _get_dois(self):
        """Collect dois from all available analyses"""
        return sorted(set().union(*[analysis.dois for analysis in self._analyses]))
