"""When processing a measurement finds that its data changed, which
increments its data version (and its dataset's) and so outdates its analyses
(#1469).

Processing a measurement again does not by itself change its data: e.g.
`reprocess_outdated` processes every measurement that lacks the files of a new
processing step. The data changes where a user changes what it is computed
from (`Topography.save`), where the inspection finds something else than the
one before, and where the squeezed datafile `read` serves is another one.
"""

from unittest import mock

import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.db.models import F
from django.utils import timezone
from topobank_file_processing.steps import SqueezedStep

from topobank.analysis.models import WorkflowResult
from topobank.manager.models import Surface, Topography
from topobank.taskapp.models import TaskStateModel
from topobank.testing.factories import (
    SurfaceFactory,
    Topography1DFactory,
    Topography2DFactory,
)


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


def _versions(topo):
    """The data versions of the measurement and of its dataset."""
    return (
        _fresh(topo).data_version,
        Surface.objects.get(pk=topo.surface_id).data_version,
    )


def _outdated(analysis):
    return WorkflowResult.objects.get(pk=analysis.pk).is_outdated


@pytest.mark.django_db
def test_a_new_measurement_changes_its_dataset_once():
    topo = Topography1DFactory()
    versions = _versions(topo)

    _fresh(topo).refresh_cache()

    assert _versions(topo) == versions


@pytest.mark.django_db
def test_processing_again_keeps_the_analyses(analysis_of):
    topo = Topography2DFactory(size_x=1, size_y=1)
    analysis = analysis_of(topo)

    _fresh(topo).refresh_cache()

    assert not _outdated(analysis)


@pytest.mark.django_db
def test_reprocessing_for_a_new_step_keeps_the_analyses(settings, analysis_of):
    settings.TOPOBANK_PROCESSING_STEPS = ["squeezed"]
    topo = Topography2DFactory(size_x=1, size_y=1)
    analysis = analysis_of(topo)
    versions = _versions(topo)
    settings.TOPOBANK_PROCESSING_STEPS = ["squeezed", "thumbnail", "pyramid"]

    with mock.patch(
        "topobank.manager.management.commands.reprocess_outdated.run_task",
        side_effect=lambda topo: topo.refresh_cache() or True,
    ):
        call_command("reprocess_outdated")

    assert _fresh(topo).derived.files.filter(filename="pyramid.ozx").exists()
    assert _versions(topo) == versions
    assert not _outdated(analysis)


@pytest.mark.django_db
def test_an_edit_changes_the_data_at_once(analysis_of):
    topo = Topography2DFactory(size_x=1, size_y=1)
    analysis = analysis_of(topo)
    version, surface_version = _versions(topo)

    # Changes the heights, but nothing an inspection records
    edited = _fresh(topo)
    edited.fill_undefined_data_mode = Topography.FILL_UNDEFINED_DATA_MODE_HARMONIC
    edited.save()

    assert _versions(topo) == (version + 1, surface_version + 1)
    assert _fresh(topo).data_changed_at is not None
    assert _outdated(analysis)

    # The inspection the edit dispatches finds nothing else
    _fresh(topo).refresh_cache()
    _fresh(topo).refresh_cache()
    assert _versions(topo) == (version + 1, surface_version + 1)
    assert _fresh(topo).derived_files_are_current()


def _surface_version(surface_id):
    return Surface.all_objects.get(pk=surface_id).data_version


@pytest.mark.django_db
@pytest.mark.parametrize("field", ["surface", "surface_id"])
def test_moving_a_measurement_with_a_partial_save_changes_both_datasets(field):
    topo = Topography2DFactory(size_x=1, size_y=1)
    old_surface_id = topo.surface_id
    new_surface = SurfaceFactory(created_by=topo.created_by)
    old_version = _surface_version(old_surface_id)
    new_version = _surface_version(new_surface.pk)

    moved = _fresh(topo)
    moved.surface = new_surface
    moved.save(update_fields=[field])

    assert _fresh(topo).surface_id == new_surface.pk
    assert _surface_version(old_surface_id) == old_version + 1
    assert _surface_version(new_surface.pk) == new_version + 1


@pytest.mark.django_db
def test_a_partial_edit_from_a_stale_instance_changes_the_current_dataset():
    topo = Topography2DFactory(size_x=1, size_y=1)
    old_surface_id = topo.surface_id
    new_surface = SurfaceFactory(created_by=topo.created_by)
    stale = _fresh(topo)
    moved = _fresh(topo)
    moved.surface = new_surface
    moved.save()
    old_version = _surface_version(old_surface_id)
    new_version = _surface_version(new_surface.pk)

    # Still thinks it is in the old dataset, but does not write the dataset
    stale.fill_undefined_data_mode = Topography.FILL_UNDEFINED_DATA_MODE_HARMONIC
    stale.save(update_fields=["fill_undefined_data_mode"])

    assert _fresh(topo).surface_id == new_surface.pk
    assert _surface_version(old_surface_id) == old_version
    assert _surface_version(new_surface.pk) == new_version + 1


@pytest.mark.django_db
def test_an_edit_that_leaves_the_data_alone_keeps_the_version():
    topo = Topography2DFactory(size_x=1, size_y=1)
    versions = _versions(topo)

    edited = _fresh(topo)
    edited.description = "Another description"
    edited.save()

    assert _versions(topo) == versions


@pytest.mark.django_db
def test_a_stale_save_does_not_take_the_version_back():
    topo = Topography2DFactory(size_x=1, size_y=1)
    stale = _fresh(topo)
    stale_surface = Surface.objects.get(pk=topo.surface_id)
    # A change of the data since the instances were loaded
    Topography.objects.filter(pk=topo.pk).update(data_version=F("data_version") + 1)
    Surface.bump_data_version(topo.surface_id)
    versions = _versions(topo)

    stale.description = "Saved from an instance loaded before the edit"
    stale.save()
    stale_surface.description = "Saved from an instance loaded before the edit"
    stale_surface.save()

    assert _versions(topo) == versions


@pytest.mark.django_db
def test_an_inspection_that_finds_something_else_changes_the_data(analysis_of):
    """E.g. after a fix to the reader of the file format."""
    topo = Topography2DFactory(size_x=1, size_y=1)
    analysis = analysis_of(topo)
    Topography.objects.filter(pk=topo.pk).update(resolution_x=topo.resolution_x + 1)
    version, surface_version = _versions(topo)

    _fresh(topo).refresh_cache()

    assert _versions(topo) == (version + 1, surface_version + 1)
    assert _outdated(analysis)
    # The files the run wrote are of what it found
    assert _fresh(topo).derived_files_are_current()


@pytest.mark.django_db
def test_other_undefined_points_change_the_data(analysis_of):
    """The fraction is that of the raw data, whatever the parameters: another
    one means that the file is read otherwise, e.g. by a fixed reader."""
    topo = Topography2DFactory(size_x=1, size_y=1)
    analysis = analysis_of(topo)
    Topography.objects.filter(pk=topo.pk).update(undefined_data_fraction=0.25)
    version, surface_version = _versions(topo)

    _fresh(topo).refresh_cache()

    assert _fresh(topo).undefined_data_fraction == 0
    assert _versions(topo) == (version + 1, surface_version + 1)
    assert _outdated(analysis)


@pytest.mark.django_db
def test_a_value_found_for_the_first_time_is_not_a_change():
    """A measurement inspected before a column existed gets its value."""
    topo = Topography2DFactory(size_x=1, size_y=1)
    assert topo.undefined_data_fraction is not None
    Topography.objects.filter(pk=topo.pk).update(undefined_data_fraction=None)
    versions = _versions(topo)

    _fresh(topo).refresh_cache()

    assert _fresh(topo).undefined_data_fraction is not None
    assert _versions(topo) == versions


@pytest.mark.django_db
@pytest.mark.parametrize("step,changes", [("squeezed", True), ("thumbnail", False)])
def test_only_another_version_of_the_squeezed_step_changes_the_data(
    settings, step, changes
):
    settings.TOPOBANK_PROCESSING_STEPS = ["squeezed", "thumbnail"]
    topo = Topography2DFactory(size_x=1, size_y=1)
    topo.processing_steps.filter(name=step).update(version="0")
    version, _ = _versions(topo)

    _fresh(topo).refresh_cache()

    assert _fresh(topo).data_version == version + (1 if changes else 0)
    assert _fresh(topo).derived_files_are_current()


@pytest.mark.django_db
def test_another_version_of_the_squeezed_step_written_alone_changes_the_data(
    analysis_of,
):
    """`make_squeezed` reruns the step on its own, outside a full run."""
    topo = Topography2DFactory(size_x=1, size_y=1)
    topo.processing_steps.filter(name="squeezed").update(version="0")
    analysis = analysis_of(topo)
    version, surface_version = _versions(topo)

    _fresh(topo).make_squeezed()

    assert topo.processing_steps.get(name="squeezed").version == SqueezedStep.version
    assert _versions(topo) == (version + 1, surface_version + 1)
    assert _outdated(analysis)
    # Its version is recorded, so a full run finds nothing else
    _fresh(topo).refresh_cache()
    assert _versions(topo) == (version + 1, surface_version + 1)
    assert _fresh(topo).derived_files_are_current()


@pytest.mark.django_db
def test_the_same_squeezed_step_written_alone_keeps_the_version():
    topo = Topography2DFactory(size_x=1, size_y=1)
    versions = _versions(topo)

    _fresh(topo).make_squeezed()

    assert _versions(topo) == versions
    assert _fresh(topo).squeezed_datafile_is_current()


#
# A squeezed step that fails
#


def _fail(*args, **kwargs):
    raise OSError("storage unavailable")


@pytest.mark.django_db
def test_another_version_of_the_squeezed_step_changes_the_data_also_if_it_fails(
    analysis_of,
):
    """Without the file of the new version, `read` takes the raw file: the
    data changes when the step fails, and again when its file is written."""
    from topobank_file_processing import steps

    topo = Topography2DFactory(size_x=1, size_y=1)
    topo.processing_steps.filter(name="squeezed").update(version="0")
    version, _ = _versions(topo)

    with mock.patch.object(steps.BUILTIN_STEPS["squeezed"], "write", _fail):
        _fresh(topo).refresh_cache()
    record = topo.processing_steps.get(name="squeezed")
    assert (record.version, record.succeeded) == (SqueezedStep.version, False)
    assert _fresh(topo).data_version == version + 1
    analysis = analysis_of(topo)

    _fresh(topo).refresh_cache()

    assert topo.processing_steps.get(name="squeezed").succeeded
    assert _fresh(topo).data_version == version + 2
    assert _outdated(analysis)


@pytest.mark.django_db
def test_a_squeezed_step_that_fails_again_leaves_the_change_for_its_file(analysis_of):
    """Failure, failure, success: analyses made in between are outdated by the
    run that writes the file of the new version."""
    from topobank_file_processing import steps

    topo = Topography2DFactory(size_x=1, size_y=1)
    topo.processing_steps.filter(name="squeezed").update(version="0")

    with mock.patch.object(steps.BUILTIN_STEPS["squeezed"], "write", _fail):
        _fresh(topo).refresh_cache()
        version, _ = _versions(topo)
        _fresh(topo).refresh_cache()
        assert _fresh(topo).data_version == version
    analysis = analysis_of(topo)

    _fresh(topo).refresh_cache()

    assert _fresh(topo).data_version == version + 1
    assert _outdated(analysis)


@pytest.mark.django_db(transaction=True)
def test_what_a_failed_run_found_changes_the_data():
    """Within a run, what the inspection found is recorded although the run
    fails, and so is the new version of the data."""
    from topobank.taskapp.utils import run_task, task_dispatch

    topo = Topography2DFactory(size_x=1, size_y=1)
    # The file is read differently than when it was inspected before
    Topography.objects.filter(pk=topo.pk).update(resolution_x=topo.resolution_x + 1)
    version, surface_version = _versions(topo)
    messages = []

    def apply_async(args=None, kwargs=None, task_id=None, **options):
        messages.append((list(args), task_id))

    with mock.patch.object(task_dispatch, "apply_async", side_effect=apply_async):
        assert run_task(_fresh(topo), force=True)
    (args, task_id), = messages

    # Recording the result fails; what the run found is recorded without it
    with mock.patch.object(
        Topography, "_record_steps", side_effect=[RuntimeError("refused"), None]
    ):
        task_dispatch.apply(args=args, task_id=task_id)

    stored = _fresh(topo)
    assert stored.task_state == Topography.FAILURE
    assert stored.resolution_x == topo.resolution_x
    assert _versions(topo) == (version + 1, surface_version + 1)


@pytest.mark.django_db
def test_the_first_files_of_a_measurement_change_its_dataset(user_alice):
    """Analyses of the dataset submitted before a new measurement was processed
    are outdated once it is."""
    from topobank.testing.factories import SurfaceFactory

    surface = SurfaceFactory(created_by=user_alice)
    topo = Topography2DFactory(size_x=1, size_y=1, surface=surface)
    Topography.objects.filter(pk=topo.pk).update(derived=None)
    version, surface_version = _versions(topo)

    _fresh(topo).refresh_cache()

    assert _versions(topo) == (version, surface_version + 1)


#
# Datasets and measurements as the row has them, not as an instance does
#


@pytest.mark.django_db
def test_a_dataset_deleted_for_good_outdates_the_sets_it_was_in(
    test_workflow, user_alice
):
    a = SurfaceFactory(created_by=user_alice)
    b = SurfaceFactory(created_by=user_alice)
    result = WorkflowResult.objects.create(
        workflow_name=test_workflow.name,
        kwargs=test_workflow.clean_kwargs(None),
        created_by=user_alice,
        task_state=WorkflowResult.SUCCESS,
        task_start_time=timezone.now(),
    )
    result.surfaces.set([a, b])
    assert not _outdated(result)

    Surface.all_objects.get(pk=a.pk).delete()

    assert _outdated(result)


def _moved(topo):
    """Moves `topo` to a new dataset through another instance, and returns the
    new dataset."""
    new_surface = SurfaceFactory(created_by=topo.created_by)
    moved = _fresh(topo)
    moved.surface = new_surface
    moved.save()
    return new_surface


@pytest.mark.django_db
def test_deleting_a_stale_instance_changes_the_current_dataset():
    topo = Topography2DFactory(size_x=1, size_y=1)
    old_surface_id = topo.surface_id
    stale = _fresh(topo)
    stale.surface  # cached
    new_surface = _moved(topo)
    old_version = _surface_version(old_surface_id)
    new_version = _surface_version(new_surface.pk)

    stale.lazy_delete()

    assert _surface_version(old_surface_id) == old_version
    assert _surface_version(new_surface.pk) == new_version + 1


@pytest.mark.django_db
def test_deleting_a_stale_instance_for_good_changes_the_current_dataset():
    topo = Topography2DFactory(size_x=1, size_y=1)
    old_surface_id = topo.surface_id
    stale = _fresh(topo)
    stale.surface  # cached
    new_surface = _moved(topo)
    old_version = _surface_version(old_surface_id)
    new_version = _surface_version(new_surface.pk)

    stale.delete()

    assert _surface_version(old_surface_id) == old_version
    assert _surface_version(new_surface.pk) == new_version + 1


@pytest.mark.django_db
def test_locking_a_measurement_that_moves_meanwhile_locks_its_new_dataset():
    # `_lock_with_dataset` reads the dataset, locks it, then the measurement;
    # a move in between is retried (in a savepoint that releases the first
    # attempt's locks) and the new dataset is locked and returned
    topo = Topography2DFactory(size_x=1, size_y=1)
    new_surface = SurfaceFactory(created_by=topo.created_by)
    reads = []

    def move_after_first_read(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if (
            not reads
            and sql.startswith('SELECT "manager_topography"."surface_id"')
            and "FOR UPDATE" not in sql
        ):
            reads.append(sql)
            # On the database connection, past this wrapper, in the same
            # transaction but outside the savepoint of the locking attempt
            context["connection"].connection.cursor().execute(
                'UPDATE "manager_topography" SET "surface_id" = %s WHERE "id" = %s',
                [new_surface.pk, topo.pk],
            )
        return result

    with transaction.atomic(), connection.execute_wrapper(move_after_first_read):
        locked = _fresh(topo)._lock_with_dataset()

    assert reads
    assert locked.pk == new_surface.pk


@pytest.mark.django_db
def test_the_task_machinery_locks_the_dataset_before_the_measurement():
    # Recording a run's result locks the measurement through `_lock_row`,
    # and then may increment its dataset's version or save it, which locks
    # the dataset: the dataset is locked first, as everywhere else
    topo = Topography2DFactory(size_x=1, size_y=1)
    order = []
    lock_with_dataset = Topography._lock_with_dataset

    def record(self, *also):
        order.append("dataset")
        return lock_with_dataset(self, *also)

    lock_row = TaskStateModel._lock_row

    def record_row(self, *fields):
        order.append("measurement")
        return lock_row(self, *fields)

    with transaction.atomic(), mock.patch.object(
        Topography, "_lock_with_dataset", record
    ), mock.patch.object(TaskStateModel, "_lock_row", record_row):
        assert _fresh(topo)._lock_row("surface_id")["surface_id"] == topo.surface_id

    assert order == ["dataset", "measurement"]


@pytest.mark.django_db
def test_restoring_a_stale_instance_changes_the_current_dataset():
    topo = Topography2DFactory(size_x=1, size_y=1)
    old_surface_id = topo.surface_id
    stale = _fresh(topo)
    stale.surface  # cached
    new_surface = _moved(topo)
    Topography.all_objects.get(pk=topo.pk).lazy_delete()
    old_version = _surface_version(old_surface_id)
    new_version = _surface_version(new_surface.pk)

    # The old dataset being deleted is no reason to refuse
    Surface.all_objects.get(pk=old_surface_id).lazy_delete()
    stale.restore()

    assert Topography.objects.filter(pk=topo.pk, surface=new_surface).exists()
    assert _surface_version(old_surface_id) == old_version
    assert _surface_version(new_surface.pk) == new_version + 1


@pytest.mark.django_db
@pytest.mark.parametrize("via_queryset", [False, True])
def test_deleting_for_good_locks_the_dataset_before_touching_the_measurement(
    via_queryset,
):
    # Removing the files sets the measurement's file references to NULL,
    # which locks its row: the dataset must be locked before that
    topo = Topography2DFactory(size_x=1, size_y=1)
    order = []
    lock_with_dataset = Topography._lock_with_dataset
    remove_files = Topography.remove_files

    def record_lock(self, *also):
        order.append("dataset")
        return lock_with_dataset(self, *also)

    def record_remove(self):
        order.append("files")
        return remove_files(self)

    with mock.patch.object(
        Topography, "_lock_with_dataset", record_lock
    ), mock.patch.object(Topography, "remove_files", record_remove):
        if via_queryset:
            Topography.all_objects.filter(pk=topo.pk).delete()
        else:
            _fresh(topo).delete()

    assert order[:2] == ["dataset", "files"]
    assert not Topography.all_objects.filter(pk=topo.pk).exists()


def _indexed_surfaces(order):
    """Records the datasets whose search document is written."""
    update = Surface.update_search_vector

    def record(self):
        order.append(self.pk)
        return update(self)

    return mock.patch.object(Surface, "update_search_vector", record)


@pytest.mark.django_db
@pytest.mark.parametrize("operation", ["delete", "describe"])
def test_a_stale_instance_indexes_the_dataset_the_row_is_in(operation):
    topo = Topography2DFactory(size_x=1, size_y=1)
    old_surface_id = topo.surface_id
    stale = _fresh(topo)
    stale.surface  # cached
    new_surface = _moved(topo)
    indexed = []

    with _indexed_surfaces(indexed):
        if operation == "delete":
            stale.delete()
        else:
            stale.description = "Searchable words"
            stale.save(update_fields=["description"])

    assert indexed and set(indexed) == {new_surface.pk}
    assert old_surface_id not in indexed


@pytest.mark.django_db
def test_bulk_deletion_locks_the_datasets_in_order_of_id():
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    from topobank.taskapp.utils import delete_tolerating_restrict

    surfaces = sorted(
        (SurfaceFactory() for _ in range(2)), key=lambda surface: surface.pk
    )
    # Measurements whose ids run against the ids of their datasets
    topos = [
        Topography2DFactory(size_x=1, size_y=1, surface=surface)
        for surface in reversed(surfaces)
    ]
    calls = []
    lock = Topography.lock_for_deletion

    def record(queryset):
        calls.append(sorted(queryset.values_list("pk", flat=True)))
        with CaptureQueriesContext(connection) as queries:
            lock(queryset)
        calls.append([q["sql"] for q in queries.captured_queries])

    with mock.patch.object(Topography, "lock_for_deletion", record):
        delete_tolerating_restrict(
            Topography.all_objects.filter(pk__in=[t.pk for t in topos]),
            "test",
        )

    assert calls[0] == sorted(t.pk for t in topos)
    (sql,) = [sql for sql in calls[1] if "FOR UPDATE" in sql]
    assert "ORDER BY" in sql
    assert not Topography.all_objects.filter(pk__in=[t.pk for t in topos]).exists()


@pytest.mark.django_db
def test_bulk_deletion_locks_again_if_a_measurement_moved_meanwhile():
    # A measurement moves to another dataset while the batch takes its locks:
    # the locks are taken again, for the datasets the measurements are in now
    a, b, c = (SurfaceFactory() for _ in range(3))
    topo = Topography2DFactory(size_x=1, size_y=1, surface=a)
    other = Topography2DFactory(size_x=1, size_y=1, surface=b)
    queryset = Topography.all_objects.filter(pk__in=[topo.pk, other.pk])
    locked = []
    select_for_update = type(Surface.all_objects.all()).select_for_update

    def record(self, *args, **kwargs):
        if not locked:
            # Moved by a concurrent request after the datasets were read
            Topography.all_objects.filter(pk=topo.pk).update(surface=c)
        locked.append(True)
        return select_for_update(self, *args, **kwargs)

    with transaction.atomic(), mock.patch.object(
        type(Surface.all_objects.all()), "select_for_update", record
    ):
        Topography.lock_for_deletion(queryset)

    assert len(locked) == 2
