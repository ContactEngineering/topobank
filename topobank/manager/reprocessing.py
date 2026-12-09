"""Finding measurements whose derived files are out of date.

A measurement's derived files are out of date when a processing step the
deployment runs (``TOPOBANK_PROCESSING_STEPS``) applies to its kind but its files
were not written by the step's current version (with the current options), see
`ProcessingStepRecord`. That is the case after a step's version is bumped, its
options changed, or a step added: e.g. a deployment that adds a mesh-map step
gets mesh maps for every measurement uploaded before.

Measurements that were inspected before kinds were recorded, and whose kind
could not be told from their columns, count as out of date too. So do those
whose derived files are not of the current version of their data
(`Topography.derived_version`): edited since the files were written, or
written by a run that did not report the version.
"""

from django.conf import settings
from django.db.models import Exists, F, OuterRef, Q
from topobank_file_processing.kinds import get_adapters
from topobank_file_processing.steps import resolve_steps, step_version

from ..settings import defaults
from .models import ProcessingStepRecord, Topography


def configured_steps():
    """The deployment's processing steps, with the version each records."""
    specs = getattr(
        settings, "TOPOBANK_PROCESSING_STEPS", defaults.TOPOBANK_PROCESSING_STEPS
    )
    options = getattr(
        settings,
        "TOPOBANK_PROCESSING_STEP_OPTIONS",
        defaults.TOPOBANK_PROCESSING_STEP_OPTIONS,
    )
    return [
        (step, step_version(step, options.get(step.name)))
        for step in resolve_steps(specs)
    ]


def outdated_topographies(retry_failed=False):
    """The measurements whose derived files are out of date.

    Only measurements with complete metadata count: the others have no derived
    files at all until the user completes it. A step that failed with its current
    version counts as up to date, unless `retry_failed`. So does a measurement
    whose last processing failed as a whole: one that fails before any step runs
    records no step, and would be out of date for ever.
    """
    queryset = Topography.objects.filter(
        resolution_x__isnull=False, size_x__isnull=False, unit__isnull=False
    )
    if not retry_failed:
        queryset = queryset.exclude(task_state=Topography.FAILURE)
    adapters = get_adapters()
    outdated = Q(kind__isnull=True)
    processed_kinds = set()
    for step, version in configured_steps():
        kinds = [kind for kind, adapter in adapters.items() if step.applies_to(adapter)]
        if not kinds:
            continue
        current = ProcessingStepRecord.objects.filter(
            topography=OuterRef("pk"), name=step.name, version=version
        )
        if retry_failed:
            current = current.filter(succeeded=True)
        outdated |= Q(kind__in=kinds) & ~Exists(current)
        processed_kinds.update(kinds)
    # Of the current step versions, but not of the current version of the data.
    # Kinds no step applies to have no derived files to be current.
    outdated |= Q(kind__in=processed_kinds) & ~Q(derived_version=F("data_version"))
    return queryset.filter(outdated)
