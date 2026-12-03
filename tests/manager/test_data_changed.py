"""When processing a measurement announces a change of its data
(`post_refresh_cache`), which outdates its analyses.

Processing a measurement again does not by itself change its data: e.g.
`reprocess_outdated` processes every measurement that lacks the files of a new
processing step. The change is announced where a user changed what the data is
computed from (`Topography.data_changed`), where the inspection found something
else than the one before, and where the squeezed datafile is of another version
of its step.
"""

import contextlib
from unittest import mock

import pytest
from django.core.management import call_command
from django.utils import timezone

from topobank.analysis.models import WorkflowResult
from topobank.manager.models import Topography, post_refresh_cache
from topobank.testing.factories import Topography1DFactory, Topography2DFactory


@contextlib.contextmanager
def _announcements():
    announced = []

    def receiver(sender, instance, **kwargs):
        announced.append(instance.pk)

    post_refresh_cache.connect(receiver, sender=Topography)
    try:
        yield announced
    finally:
        post_refresh_cache.disconnect(receiver, sender=Topography)


@pytest.fixture
def analysis_of(test_workflow, user_alice):
    """Creates a finished analysis of a measurement."""

    def create(topo):
        return WorkflowResult.objects.create(
            workflow_name=test_workflow.name,
            subject_topography=topo,
            kwargs=test_workflow.clean_kwargs(None),
            created_by=user_alice,
            task_state=WorkflowResult.SUCCESS,
            task_start_time=timezone.now(),
        )

    return create


def _fresh(topo):
    return Topography.objects.get(pk=topo.pk)


@pytest.mark.django_db
def test_a_new_measurement_is_announced_once():
    with _announcements() as announced:
        topo = Topography1DFactory()
        assert announced == [topo.pk]
        assert not _fresh(topo).data_changed

        _fresh(topo).refresh_cache()
    assert announced == [topo.pk]


@pytest.mark.django_db
def test_processing_again_keeps_the_analyses(analysis_of):
    topo = Topography2DFactory(size_x=1, size_y=1)
    analysis = analysis_of(topo)

    _fresh(topo).refresh_cache()

    assert WorkflowResult.objects.get(pk=analysis.pk).deprecation_time is None


@pytest.mark.django_db
def test_reprocessing_for_a_new_step_keeps_the_analyses(settings, analysis_of):
    settings.TOPOBANK_PROCESSING_STEPS = ["squeezed"]
    topo = Topography2DFactory(size_x=1, size_y=1)
    analysis = analysis_of(topo)
    settings.TOPOBANK_PROCESSING_STEPS = ["squeezed", "thumbnail", "deepzoom"]

    with _announcements() as announced:
        with mock.patch(
            "topobank.manager.management.commands.reprocess_outdated.run_task",
            side_effect=lambda topo: topo.refresh_cache() or True,
        ):
            call_command("reprocess_outdated")

    assert _fresh(topo).derived.files.filter(filename="pyramid.ozx").exists()
    assert announced == []
    assert WorkflowResult.objects.get(pk=analysis.pk).deprecation_time is None


@pytest.mark.django_db
def test_an_edit_is_announced_by_the_inspection_it_dispatches(analysis_of):
    topo = Topography2DFactory(size_x=1, size_y=1)
    analysis = analysis_of(topo)
    before = timezone.now()

    # Changes the heights, but nothing an inspection records
    edited = _fresh(topo)
    edited.fill_undefined_data_mode = Topography.FILL_UNDEFINED_DATA_MODE_HARMONIC
    edited.save()
    assert _fresh(topo).data_changed
    # Not announced before the inspection is recorded
    assert WorkflowResult.objects.get(pk=analysis.pk).deprecation_time is None

    with _announcements() as announced:
        _fresh(topo).refresh_cache()
        _fresh(topo).refresh_cache()

    assert announced == [topo.pk]
    assert not _fresh(topo).data_changed
    assert WorkflowResult.objects.get(pk=analysis.pk).deprecation_time >= before


@pytest.mark.django_db
def test_an_edit_that_leaves_the_data_alone_is_not_flagged():
    topo = Topography2DFactory(size_x=1, size_y=1)

    edited = _fresh(topo)
    edited.description = "Another description"
    edited.save()

    assert not _fresh(topo).data_changed


@pytest.mark.django_db
def test_a_stale_save_does_not_take_the_flag_back():
    topo = Topography2DFactory(size_x=1, size_y=1)
    stale = _fresh(topo)
    Topography.objects.filter(pk=topo.pk).update(data_changed=True)

    stale.description = "Saved from an instance loaded before the edit"
    stale.save()

    assert _fresh(topo).data_changed


@pytest.mark.django_db
def test_an_inspection_that_finds_something_else_is_announced():
    """E.g. after a fix to the reader of the file format."""
    topo = Topography2DFactory(size_x=1, size_y=1)
    Topography.objects.filter(pk=topo.pk).update(resolution_x=topo.resolution_x + 1)

    with _announcements() as announced:
        _fresh(topo).refresh_cache()

    assert announced == [topo.pk]


@pytest.mark.django_db
def test_a_value_found_for_the_first_time_is_not_a_change():
    """A measurement inspected before a column existed gets its value."""
    topo = Topography2DFactory(size_x=1, size_y=1)
    assert topo.undefined_data_fraction is not None
    Topography.objects.filter(pk=topo.pk).update(undefined_data_fraction=None)

    with _announcements() as announced:
        _fresh(topo).refresh_cache()

    assert _fresh(topo).undefined_data_fraction is not None
    assert announced == []


@pytest.mark.django_db
@pytest.mark.parametrize("step,is_announced", [("squeezed", True), ("thumbnail", False)])
def test_only_another_version_of_the_squeezed_step_changes_the_data(
    settings, step, is_announced
):
    settings.TOPOBANK_PROCESSING_STEPS = ["squeezed", "thumbnail"]
    topo = Topography2DFactory(size_x=1, size_y=1)
    topo.processing_steps.filter(name=step).update(version="0")

    with _announcements() as announced:
        _fresh(topo).refresh_cache()

    assert announced == ([topo.pk] if is_announced else [])
