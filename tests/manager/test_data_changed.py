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
from topobank_file_processing.files import SQUEEZED_FILENAME
from topobank_file_processing.steps import SqueezedStep

from topobank.analysis.models import WorkflowResult
from topobank.manager.models import Topography, post_refresh_cache
from topobank.testing.factories import Topography1DFactory, Topography2DFactory
from topobank.testing.utils import squeezed_id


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
    settings.TOPOBANK_PROCESSING_STEPS = ["squeezed", "thumbnail", "pyramid"]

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


#
# A change that could not be announced, or whose file could not be written, is
# announced later
#


def _refuse(sender, instance, **kwargs):
    raise RuntimeError("analyses cannot be invalidated")


@pytest.mark.django_db(transaction=True)
def test_an_inspection_whose_change_cannot_be_announced_is_not_recorded():
    """Recording and announcing are one transaction: a receiver that fails
    leaves the change to be announced by the next inspection."""
    topo = Topography2DFactory(size_x=1, size_y=1)
    Topography.objects.filter(pk=topo.pk).update(data_changed=True)
    old = _fresh(topo)

    post_refresh_cache.connect(_refuse, sender=Topography)
    try:
        with pytest.raises(RuntimeError, match="cannot be invalidated"):
            _fresh(topo).refresh_cache()
    finally:
        post_refresh_cache.disconnect(_refuse, sender=Topography)

    stored = _fresh(topo)
    assert stored.data_changed
    assert (stored.derived_id, squeezed_id(stored)) == (
        old.derived_id,
        squeezed_id(old),
    )
    assert stored.derived_file(SQUEEZED_FILENAME).file.storage.exists(
        stored.derived_file(SQUEEZED_FILENAME).file.name
    )

    with _announcements() as announced:
        _fresh(topo).refresh_cache()
    assert announced == [topo.pk]
    assert not _fresh(topo).data_changed


@pytest.mark.django_db(transaction=True)
def test_what_a_run_found_but_could_not_announce_is_announced_by_the_next():
    """Within a run, what the inspection found is recorded although the run
    fails: the next inspection finds nothing else, and announces all the same."""
    from topobank.taskapp.utils import run_task, task_dispatch

    topo = Topography2DFactory(size_x=1, size_y=1)
    # The file is read differently than when it was inspected before
    Topography.objects.filter(pk=topo.pk).update(resolution_x=topo.resolution_x + 1)
    messages = []

    def apply_async(args=None, kwargs=None, task_id=None, **options):
        messages.append((list(args), task_id))

    with mock.patch.object(task_dispatch, "apply_async", side_effect=apply_async):
        assert run_task(_fresh(topo), force=True)
    (args, task_id), = messages

    post_refresh_cache.connect(_refuse, sender=Topography)
    try:
        task_dispatch.apply(args=args, task_id=task_id)
    finally:
        post_refresh_cache.disconnect(_refuse, sender=Topography)

    stored = _fresh(topo)
    assert stored.task_state == Topography.FAILURE
    assert stored.resolution_x == topo.resolution_x
    assert stored.data_changed

    with _announcements() as announced:
        _fresh(topo).refresh_cache()
    assert announced == [topo.pk]


@pytest.mark.django_db
def test_another_version_of_the_squeezed_step_that_failed_is_announced_with_its_file():
    """The failed step's record replaces the one of the version before, so the
    run that writes the file would find nothing to compare with."""
    from topobank_file_processing import steps

    topo = Topography2DFactory(size_x=1, size_y=1)
    topo.processing_steps.filter(name="squeezed").update(version="0")

    def fail(*args, **kwargs):
        raise OSError("storage unavailable")

    with _announcements() as announced:
        with mock.patch.object(steps.BUILTIN_STEPS["squeezed"], "write", fail):
            _fresh(topo).refresh_cache()
        assert announced == []
        record = topo.processing_steps.get(name="squeezed")
        assert (record.version, record.succeeded) == (SqueezedStep.version, False)
        assert _fresh(topo).data_changed

        _fresh(topo).refresh_cache()

    assert announced == [topo.pk]
    assert topo.processing_steps.get(name="squeezed").succeeded
    assert not _fresh(topo).data_changed


@pytest.mark.django_db
def test_a_squeezed_step_that_fails_again_leaves_the_change_for_its_file(analysis_of):
    """Failure, failure, success: analyses made in between are outdated by the
    run that writes the file of the new version."""
    from topobank_file_processing import steps

    topo = Topography2DFactory(size_x=1, size_y=1)
    topo.processing_steps.filter(name="squeezed").update(version="0")

    def fail(*args, **kwargs):
        raise OSError("storage unavailable")

    with mock.patch.object(steps.BUILTIN_STEPS["squeezed"], "write", fail):
        _fresh(topo).refresh_cache()
        assert _fresh(topo).data_changed
        _fresh(topo).refresh_cache()
        assert _fresh(topo).data_changed
    analysis = analysis_of(topo)

    with _announcements() as announced:
        _fresh(topo).refresh_cache()

    assert announced == [topo.pk]
    assert not _fresh(topo).data_changed
    assert WorkflowResult.objects.get(pk=analysis.pk).deprecation_time is not None


@pytest.mark.django_db
def test_while_the_squeezed_step_keeps_failing_a_noted_change_stays_noted():
    """A change noted while the step is failing cannot be told from one that
    waits for the step's file, so it is announced at once and stays noted until
    the file is written. The measurement's analyses are outdated once more
    than needed, rather than once too few."""
    from topobank_file_processing import steps

    topo = Topography2DFactory(size_x=1, size_y=1)

    def fail(*args, **kwargs):
        raise OSError("storage unavailable")

    with _announcements() as announced:
        with mock.patch.object(steps.BUILTIN_STEPS["squeezed"], "write", fail):
            _fresh(topo).refresh_cache()
            assert announced == []
            # A user changes what the data is computed from
            Topography.objects.filter(pk=topo.pk).update(data_changed=True)
            _fresh(topo).refresh_cache()
            assert announced == [topo.pk]
            assert _fresh(topo).data_changed

        _fresh(topo).refresh_cache()
        assert announced == [topo.pk, topo.pk]
        assert not _fresh(topo).data_changed

        _fresh(topo).refresh_cache()
    assert announced == [topo.pk, topo.pk]
