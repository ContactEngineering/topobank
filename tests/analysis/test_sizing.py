"""
Tests for the memory-budget estimator (``topobank.analysis.sizing``).

The regression at the heart of these tests is issue #1393: coefficients were
learned as raw ``task_memory / points``, and peak RSS includes several hundred
MB of interpreter/Django baseline. A run on a small subject therefore taught
the estimator ``baseline / points`` - megabytes per point - and the high
percentile latched onto those samples, so every following analysis of that
workflow was refused with a TB-scale prediction regardless of its actual size.
"""

import types

import pytest
from django.core.cache.backends.locmem import LocMemCache
from topobank_file_processing import kinds

from topobank.analysis import sizing
from topobank.analysis.exceptions import AnalysisTooLargeError
from topobank.analysis.models import WorkflowResult
from topobank.manager.models import Topography
from topobank.testing.factories import (
    SurfaceFactory,
    Topography1DFactory,
    TopographyAnalysisFactory,
)

WORKFLOW = "topobank.testing.test"

GIB = 1024**3


@pytest.fixture(autouse=True)
def _fresh_coefficients(monkeypatch):
    """Learned coefficients are cached process-wide, under a key that depends on
    the settings; give each test a cache of its own."""
    monkeypatch.setattr(sizing, "cache", LocMemCache("test-sizing", {}))


@pytest.fixture(autouse=True)
def _learn_from_single_runs(settings):
    """One observation per scenario is enough for these tests."""
    settings.TOPOBANK_ANALYSIS_MEMORY_MIN_SAMPLES = 1


MAP = "topography-map"
UNIFORM = "uniform-line-scan"
NONUNIFORM = "nonuniform-line-scan"


def _kind(resolution_y, kind):
    """The kind of a measurement of the given resolution: as given, else a
    map if it has a second resolution and a uniform line scan if not."""
    if kind is not None:
        return kind
    return MAP if resolution_y is not None else UNIFORM


def _completed_run(task_memory, resolution_x, resolution_y=None, kind=None):
    """A finished analysis whose subject has the given grid resolution."""
    analysis = TopographyAnalysisFactory()
    Topography.objects.filter(pk=analysis.subject_topography_id).update(
        resolution_x=resolution_x,
        resolution_y=resolution_y,
        kind=_kind(resolution_y, kind),
    )
    WorkflowResult.objects.filter(pk=analysis.pk).update(task_memory=task_memory)
    analysis.refresh_from_db()
    return analysis


def _pending_analysis(resolution_x, resolution_y=None, kind=None):
    """An analysis about to run on a subject of the given grid resolution."""
    analysis = TopographyAnalysisFactory()
    Topography.objects.filter(pk=analysis.subject_topography_id).update(
        resolution_x=resolution_x,
        resolution_y=resolution_y,
        kind=_kind(resolution_y, kind),
    )
    WorkflowResult.objects.filter(pk=analysis.pk).update(task_memory=None)
    analysis.refresh_from_db()
    return analysis


def _measurement(surface, resolution_x, resolution_y=None, kind=None):
    """A measurement of `surface` with the given grid resolution."""
    topography = Topography1DFactory(surface=surface)
    Topography.objects.filter(pk=topography.pk).update(
        resolution_x=resolution_x,
        resolution_y=resolution_y,
        kind=_kind(resolution_y, kind),
    )
    topography.refresh_from_db()
    return topography


def _surface_analysis(surface):
    """What `grid_points` reads of an analysis of all of `surface`."""
    return types.SimpleNamespace(
        subject_topography_id=None,
        subject_surface_id=surface.pk,
        subject_tag_id=None,
    )


@pytest.mark.django_db
def test_small_subjects_do_not_teach():
    # A line scan of 200 points that peaked at 1 GB: under the pre-#1393
    # arithmetic this is ~5 MB/point. It must not produce a coefficient.
    _completed_run(task_memory=GIB, resolution_x=200)

    assert WORKFLOW not in sizing.observed_bytes_per_point(use_cache=False)


@pytest.mark.django_db
def test_baseline_is_subtracted_when_learning_and_restored_when_predicting(settings):
    settings.TOPOBANK_ANALYSIS_MEMORY_BASELINE = sizing.DEFAULT_BASELINE
    points = 8192 * 8192  # above the minimum-points floor
    true_coefficient = 200  # B/point
    _completed_run(
        task_memory=sizing.DEFAULT_BASELINE + true_coefficient * points,
        resolution_x=8192,
        resolution_y=8192,
    )

    coefficients = sizing.observed_bytes_per_point(use_cache=False)
    assert coefficients[WORKFLOW] == pytest.approx(true_coefficient)

    analysis = _pending_analysis(resolution_x=8192, resolution_y=8192)
    expected = int(
        sizing.DEFAULT_BASELINE
        + points * true_coefficient * sizing.DEFAULT_SAFETY_FACTOR
    )
    assert sizing.estimate_memory(analysis) == expected


@pytest.mark.django_db
def test_poisoned_small_run_does_not_reject_ordinary_analyses(settings):
    """The #1393 scenario end to end."""
    settings.TOPOBANK_ANALYSIS_MEMORY_BUDGET = 64 * GIB

    # The poison: a tiny line scan whose peak RSS is all baseline.
    _completed_run(task_memory=GIB, resolution_x=200)
    # An honest observation on a large map: 200 B/point.
    big_points = 8192 * 8192
    _completed_run(
        task_memory=sizing.DEFAULT_BASELINE + 200 * big_points,
        resolution_x=8192,
        resolution_y=8192,
    )

    # An ordinary 1024 x 1024 measurement fits easily and must be allowed to
    # run. With the poisoned coefficient (~5 MB/point) it would have been
    # predicted at ~5 TB and refused.
    analysis = _pending_analysis(resolution_x=1024, resolution_y=1024)
    estimate = sizing.check_memory_budget(analysis)
    assert estimate is not None
    assert estimate < settings.TOPOBANK_ANALYSIS_MEMORY_BUDGET


@pytest.mark.django_db
def test_genuinely_too_large_analysis_is_still_refused(settings):
    settings.TOPOBANK_ANALYSIS_MEMORY_BUDGET = 64 * GIB

    big_points = 8192 * 8192
    _completed_run(
        task_memory=sizing.DEFAULT_BASELINE + 200 * big_points,
        resolution_x=8192,
        resolution_y=8192,
    )

    # 46000 x 46000 at 200 B/point x 1.2 safety is ~475 GB.
    analysis = _pending_analysis(resolution_x=46000, resolution_y=46000)
    with pytest.raises(AnalysisTooLargeError):
        sizing.check_memory_budget(analysis)


@pytest.mark.django_db
def test_runs_that_never_exceed_the_baseline_are_skipped():
    # Large subject, but the recorded peak is below the assumed baseline
    # (e.g. recorded by a fallback mechanism, or the workflow streamed its
    # data). There is no per-point information in it.
    _completed_run(task_memory=100 * 1024**2, resolution_x=8192, resolution_y=8192)

    assert WORKFLOW not in sizing.observed_bytes_per_point(use_cache=False)


@pytest.mark.django_db
def test_fails_open_without_history(settings):
    settings.TOPOBANK_ANALYSIS_MEMORY_BUDGET = 64 * GIB

    analysis = _pending_analysis(resolution_x=46000, resolution_y=46000)
    assert sizing.check_memory_budget(analysis) is None


#
# Sizing by kind (issue #1383)
#

# How many data points each built-in kind holds at 1000 x 500 (a line scan
# has no second resolution)
EQUATIONS = {
    MAP: (1000, 500, 1000 * 500),
    UNIFORM: (1000, None, 1000),
    # Its positions are held as well as its heights
    NONUNIFORM: (1000, None, 2 * 1000),
}


def test_every_kind_is_sized():
    """A kind added to topobank fails here until it is decided how it is
    sized, and listed in `EQUATIONS`."""
    built_in = {
        kind
        for kind, adapter in kinds.get_adapters().items()
        if type(adapter).__module__ == kinds.__name__
    }
    assert built_in == set(EQUATIONS)


@pytest.mark.django_db
@pytest.mark.parametrize("kind", sorted(EQUATIONS))
def test_a_measurement_is_sized_by_its_kind_in_python_and_in_sql(kind):
    resolution_x, resolution_y, points = EQUATIONS[kind]
    surface = SurfaceFactory()
    topography = _measurement(surface, resolution_x, resolution_y, kind=kind)

    assert sizing.nb_data_points(topography) == points
    assert sizing.grid_points(_surface_analysis(surface)) == points


@pytest.mark.django_db
def test_a_dataset_is_sized_by_its_largest_measurement_each_by_its_kind():
    surface = SurfaceFactory()
    _measurement(surface, 30, 30)  # 900 points
    _measurement(surface, 1500, kind=UNIFORM)  # 1500 points
    # 1000 positions and 1000 heights: the largest, although its resolution
    # is the smaller one of the two line scans
    _measurement(surface, 1000, kind=NONUNIFORM)

    assert sizing.grid_points(_surface_analysis(surface)) == 2000


@pytest.mark.django_db
@pytest.mark.parametrize(
    "kind", [None, "a-kind-whose-plugin-is-not-installed"], ids=["none", "unknown"]
)
def test_a_measurement_of_no_known_kind_is_not_sized(settings, kind):
    settings.TOPOBANK_ANALYSIS_MEMORY_BUDGET = 64 * GIB
    _completed_run(
        task_memory=sizing.DEFAULT_BASELINE + 200 * 8192 * 8192,
        resolution_x=8192,
        resolution_y=8192,
    )
    analysis = _pending_analysis(46000, 46000)
    Topography.objects.filter(pk=analysis.subject_topography_id).update(kind=kind)
    analysis.refresh_from_db()

    # It fails open, however large its resolution
    assert sizing.grid_points(analysis) is None
    assert sizing.check_memory_budget(analysis) is None

    surface = analysis.subject_topography.surface
    assert sizing.grid_points(_surface_analysis(surface)) is None
    _measurement(surface, 10, 10)
    assert sizing.grid_points(_surface_analysis(surface)) == 100


@pytest.mark.django_db
def test_a_map_without_its_second_resolution_is_not_sized():
    surface = SurfaceFactory()
    topography = _measurement(surface, 46000, kind=MAP)

    assert sizing.nb_data_points(topography) is None
    assert sizing.grid_points(_surface_analysis(surface)) is None


@pytest.mark.django_db
def test_coefficients_are_learned_with_the_equation_they_predict_with(settings):
    settings.TOPOBANK_ANALYSIS_MEMORY_MIN_POINTS = 1
    resolution = 4 * 1024**2
    true_coefficient = 100  # B/point
    # A nonuniform line scan holds twice its resolution
    _completed_run(
        task_memory=sizing.DEFAULT_BASELINE + true_coefficient * 2 * resolution,
        resolution_x=resolution,
        kind=NONUNIFORM,
    )

    coefficients = sizing.observed_bytes_per_point(use_cache=False)
    assert coefficients[WORKFLOW] == pytest.approx(true_coefficient)

    analysis = _pending_analysis(resolution, kind=NONUNIFORM)
    assert sizing.estimate_memory(analysis) == int(
        sizing.DEFAULT_BASELINE
        + 2 * resolution * true_coefficient * sizing.DEFAULT_SAFETY_FACTOR
    )


@pytest.mark.django_db
def test_measurements_of_no_known_kind_do_not_teach(settings):
    settings.TOPOBANK_ANALYSIS_MEMORY_MIN_POINTS = 1
    _completed_run(
        task_memory=sizing.DEFAULT_BASELINE + 100 * 8192 * 8192,
        resolution_x=8192,
        resolution_y=8192,
        kind="a-kind-whose-plugin-is-not-installed",
    )

    assert WORKFLOW not in sizing.observed_bytes_per_point(use_cache=False)


def test_a_kind_that_declares_no_equation_is_not_sized(monkeypatch):
    class Spectrum:
        data_point_fields = None
        data_point_factor = 1

    monkeypatch.setattr(sizing, "get_adapters", lambda: {"spectrum": Spectrum()})
    assert sizing._points_expression() is None


class _Equation:
    def __init__(self, fields, factor=1):
        self.data_point_fields = fields
        self.data_point_factor = factor


def test_the_cache_key_follows_the_equations(monkeypatch):
    """Coefficients learned under one equation are not read under another:
    doubling the data points of a kind would double its predictions."""
    monkeypatch.setattr(
        sizing, "get_adapters", lambda: {"scan": _Equation(("resolution_x",))}
    )
    before = sizing.cache_key()
    assert sizing.cache_key() == before
    monkeypatch.setattr(
        sizing, "get_adapters", lambda: {"scan": _Equation(("resolution_x",), 2)}
    )
    assert sizing.cache_key() != before


def test_the_cache_key_follows_the_learning_settings(settings):
    before = sizing.cache_key()
    settings.TOPOBANK_ANALYSIS_MEMORY_BASELINE = sizing.DEFAULT_BASELINE + 1
    assert sizing.cache_key() != before


@pytest.mark.django_db
def test_cached_coefficients_of_another_equation_are_not_used(monkeypatch):
    sizing.cache.set(sizing.cache_key(), {WORKFLOW: 1e9}, sizing.CACHE_SECONDS)
    monkeypatch.setattr(
        sizing,
        "get_adapters",
        lambda: {MAP: _Equation(("resolution_x", "resolution_y"), 3)},
    )
    assert WORKFLOW not in sizing.observed_bytes_per_point()
