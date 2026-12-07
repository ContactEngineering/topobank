"""Finding measurements whose derived files are out of date.

A measurement's derived files are out of date when a processing step the
deployment runs (``TOPOBANK_PROCESSING_STEPS``) applies to its kind but its files
were not written by the step's current version (with the current options), see
`ProcessingStepRecord`. That is the case after a step's version is bumped, its
options changed, or a step added: e.g. a deployment that adds a mesh-map step
gets mesh maps for every measurement uploaded before.

Measurements that were inspected before kinds were recorded, and whose kind
could not be told from their columns, count as out of date too. So do those
whose squeezed datafile is not current (`Topography.squeezed_current`), e.g.
written before the data parameters were recorded with it, or after a run whose
squeezed datafile was not of the measurement's parameters when it was recorded.
"""

from django.conf import settings
from django.db.models import Exists, OuterRef, Q

from ..settings import defaults
from .kinds import get_adapters
from .models import ProcessingStepRecord, Topography
from .steps import SqueezedStep, resolve_steps, step_version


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
        if step.name == SqueezedStep.name:
            # Of the current version, but not of the measurement's parameters.
            # One the step failed to write counts as up to date (see above).
            stale = Q(kind__in=kinds, squeezed_current=False)
            if not retry_failed:
                stale &= ~Exists(current.filter(succeeded=False))
            outdated |= stale
    return queryset.filter(outdated)
