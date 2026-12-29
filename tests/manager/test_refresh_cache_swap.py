"""Tests for how `refresh_cache` replaces derived files and saves its results.

Reprocessing writes the new squeezed file, thumbnail and deep zoom images first
(`inspect_datafile`), saves the new references, and deletes the old
files only once that save has been committed (`Topography.apply_inspection`). It
writes only the fields it changed, and nothing at all once a newer dispatch has
taken the measurement over; the files it wrote are then deleted.
"""

import contextlib
import json
import threading
import time
import uuid
from unittest import mock

import pytest
from django.contrib.contenttypes.models import ContentType
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.db.models import JSONField
from topobank_file_processing import inspection, steps
from topobank_file_processing.files import RUN_FILENAMES, SQUEEZED_FILENAME
from topobank_file_processing.storage import FolderWriter

from topobank.files.models import Manifest, ManifestSet
from topobank.manager import storage as derived_storage
from topobank.manager.models import Topography, processing_storage_prefix
from topobank.taskapp.models import TaskRun, TaskStateModel
from topobank.taskapp.utils import run_task, task_dispatch
from topobank.testing.factories import Topography1DFactory, Topography2DFactory
from topobank.testing.steps import DeepZoomStep
from topobank.testing.utils import deepzoom_id, squeezed_id, thumbnail_id


@pytest.fixture
def broker():
    """Messages sent to Celery, as ``(args, task_id)`` tuples."""
    messages = []
    lock = threading.Lock()

    def apply_async(args=None, kwargs=None, task_id=None, **options):
        with lock:
            messages.append((list(args), task_id))

    with mock.patch.object(task_dispatch, "apply_async", side_effect=apply_async):
        yield messages


@pytest.fixture
def written():
    """Storage keys of every derived file an inspection writes."""
    keys = []
    real_save = FolderWriter.save

    def save(self, name, path):
        info = real_save(self, name, path)
        keys.append(info["key"])
        return info

    with mock.patch.object(FolderWriter, "save", save):
        yield keys


def _derived_ids(topo):
    return thumbnail_id(topo), deepzoom_id(topo), squeezed_id(topo)


def _all_gone(keys):
    return keys and not any(default_storage.exists(key) for key in keys)


def _step(name):
    """The step `name` of the test settings: a shipped one, or the deep zoom
    step as a deployment adds it (its class, whose `write` is then patched)."""
    return steps.BUILTIN_STEPS.get(name) or {"deepzoom": DeepZoomStep}[name]


@contextlib.contextmanager
def _after_writing(name, hook):
    """Call `hook(None)` once the processing step `name` has written its files."""
    step = _step(name)
    write = step.write

    def write_then_hook(*args, **kwargs):
        write(*args, **kwargs)
        hook(None)

    with mock.patch.object(step, "write", write_then_hook):
        yield


@contextlib.contextmanager
def _failing_to_write(name, exc):
    def fail(*args, **kwargs):
        raise exc

    with mock.patch.object(_step(name), "write", fail):
        yield


@pytest.mark.django_db(transaction=True)
def test_old_derived_files_are_deleted_only_after_commit(broker):
    topo = Topography2DFactory(size_x=1, size_y=1)
    old_thumbnail, old_deepzoom, old_squeezed = _derived_ids(topo)
    assert None not in (old_thumbnail, old_deepzoom, old_squeezed)

    with transaction.atomic():
        topo.refresh_cache()
        # The new references are in place...
        assert None not in _derived_ids(topo)
        assert old_squeezed != squeezed_id(topo)
        # ...but until the commit the old files are still there to be read
        assert Manifest.objects.filter(pk=old_squeezed).exists()
        assert Manifest.objects.filter(pk=old_thumbnail).exists()
        assert ManifestSet.objects.filter(pk=old_deepzoom).exists()

    assert not Manifest.objects.filter(pk=old_squeezed).exists()
    assert not Manifest.objects.filter(pk=old_thumbnail).exists()
    assert not ManifestSet.objects.filter(pk=old_deepzoom).exists()
    stored = Topography.objects.get(pk=topo.pk)
    assert _derived_ids(stored) == _derived_ids(topo)


@pytest.mark.django_db(transaction=True)
def test_reader_survives_reprocessing_mid_read(broker):
    topo = Topography1DFactory()
    expected = Topography.objects.get(pk=topo.pk).read().heights()
    # A reader loaded the measurement, including its squeezed file reference...
    reader = Topography.objects.get(pk=topo.pk)
    old_squeezed = squeezed_id(reader)
    old_folder = reader.derived_id

    # ...and reprocessing replaced (and deleted) that file before it got to read
    Topography.objects.get(pk=topo.pk).refresh_cache()
    assert not Manifest.objects.filter(pk=old_squeezed).exists()

    heights = reader.read().heights()
    assert (heights == expected).all()
    # It followed the new reference without taking it over
    assert reader.derived_id == old_folder


@pytest.mark.django_db(transaction=True)
def test_reader_falls_back_to_the_raw_file(broker):
    topo = Topography1DFactory()
    expected = Topography.objects.get(pk=topo.pk).read().heights()
    reader = Topography.objects.get(pk=topo.pk)

    # The squeezed file is gone and nothing replaced it
    Manifest.objects.filter(pk=squeezed_id(reader)).delete()

    assert (reader.read().heights() == expected).all()


@pytest.mark.django_db(transaction=True)
def test_superseded_refresh_discards_its_files(broker, written):
    topo = Topography2DFactory(size_x=1, size_y=1)
    broker.clear()
    old_ids = _derived_ids(topo)
    assert run_task(topo)
    task_id = topo.task_id
    written.clear()

    def get_superseded(_):
        assert run_task(Topography.objects.get(pk=topo.pk), force=True)

    ct = ContentType.objects.get_for_model(Topography)
    with _after_writing("squeezed", get_superseded):
        task_dispatch.apply(args=[ct.id, topo.pk], task_id=str(task_id)).get()

    stored = Topography.objects.get(pk=topo.pk)
    # The references and files of the previous processing are untouched...
    assert _derived_ids(stored) == old_ids
    assert Manifest.objects.filter(pk=old_ids[0]).exists()
    assert ManifestSet.objects.filter(pk=old_ids[1]).exists()
    assert Manifest.objects.filter(pk=old_ids[2]).exists()
    # ...the files the superseded run wrote are gone...
    assert _all_gone(written)
    # ...and the successor's claim stands
    assert stored.task_state == TaskStateModel.PENDING
    assert stored.task_id != task_id


@pytest.mark.django_db(transaction=True)
def test_failed_refresh_keeps_the_previous_derived_files(broker, written):
    topo = Topography2DFactory(size_x=1, size_y=1)
    old_ids = _derived_ids(topo)
    written.clear()
    real_inspect = inspection._inspect

    def inspect_then_fail(*args):
        real_inspect(*args)
        raise RuntimeError("worker lost")

    with mock.patch.object(inspection, "_inspect", inspect_then_fail):
        with pytest.raises(RuntimeError):
            topo.refresh_cache()

    assert _derived_ids(topo) == old_ids
    assert _derived_ids(Topography.objects.get(pk=topo.pk)) == old_ids
    assert Manifest.objects.filter(pk=old_ids[0]).exists()
    assert ManifestSet.objects.filter(pk=old_ids[1]).exists()
    assert _all_gone(written)


@pytest.mark.django_db(transaction=True)
def test_edits_made_during_processing_survive(broker):
    topo = Topography1DFactory()
    Topography.objects.filter(pk=topo.pk).update(data_source=None, resolution_x=None)
    topo.refresh_from_db()

    def user_edits(_):
        Topography.objects.filter(pk=topo.pk).update(
            name="renamed meanwhile", description="edited meanwhile"
        )

    with _after_writing("thumbnail", user_edits):
        topo.refresh_cache()

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.name == "renamed meanwhile"
    assert stored.description == "edited meanwhile"
    # ...while what the processing found was saved
    assert stored.data_source is not None
    assert stored.resolution_x is not None


@pytest.mark.django_db(transaction=True)
def test_a_stale_full_save_keeps_what_a_refresh_wrote(broker):
    topo = Topography1DFactory()
    # A request loaded the measurement before it was reprocessed...
    stale = Topography.objects.get(pk=topo.pk)
    old_squeezed = squeezed_id(stale)
    Topography.objects.get(pk=topo.pk).refresh_cache()
    processed = Topography.objects.get(pk=topo.pk)
    assert squeezed_id(processed) != old_squeezed
    assert not Manifest.objects.filter(pk=old_squeezed).exists()

    # ...and saves it in full afterwards, e.g. a rename
    stale.name = "renamed"
    stale.save()

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.name == "renamed"
    # The reference to the deleted file did not come back
    assert _derived_ids(stored) == _derived_ids(processed)


@pytest.mark.django_db(transaction=True)
def test_refresh_cache_persists_everything_it_changed(broker):
    topo = Topography2DFactory(size_x=1, size_y=1)
    Topography.objects.filter(pk=topo.pk).update(
        data_source=None,
        datafile_format=None,
        channel_names=[],
        resolution_x=None,
        resolution_y=None,
        bandwidth_lower=None,
        bandwidth_upper=None,
        detrend_parameters=None,
    )
    topo.refresh_from_db()

    topo.refresh_cache()

    stored = Topography.objects.get(pk=topo.pk)
    for field in Topography._meta.concrete_fields:
        if field.name in Topography._TASK_FIELDS or field.name == "updated_at":
            continue
        in_memory, saved = getattr(topo, field.attname), getattr(stored, field.attname)
        if isinstance(field, JSONField):
            # Tuples come back from the database as lists
            in_memory = json.loads(json.dumps(in_memory))
        assert saved == in_memory, field.name


@pytest.mark.django_db(transaction=True)
def test_task_run_records_success(broker):
    """End to end through the worker: claimed, processed, recorded once."""
    topo = Topography1DFactory()
    broker.clear()
    Topography.objects.filter(pk=topo.pk).update(
        task_state=TaskStateModel.SUCCESS, task_id=uuid.uuid4()
    )
    topo.refresh_from_db()
    assert run_task(topo, force=True)
    (args, task_id), = broker

    task_dispatch.apply(args=args, task_id=task_id).get()

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.SUCCESS
    assert str(stored.task_id) == task_id
    assert squeezed_id(stored) is not None


def test_only_missing_objects_count_as_vanished_files():
    from botocore.exceptions import ClientError

    from topobank.manager.models import _is_missing_file_error

    def client_error(code):
        return ClientError({"Error": {"Code": code}}, "GetObject")

    assert _is_missing_file_error(client_error("404"))
    assert _is_missing_file_error(client_error("NoSuchKey"))
    # Anything else is a real storage problem and must not be papered over
    assert not _is_missing_file_error(client_error("AccessDenied"))
    assert not _is_missing_file_error(client_error("SlowDown"))
    assert _is_missing_file_error(FileNotFoundError())
    assert not _is_missing_file_error(ValueError())


@pytest.mark.django_db(transaction=True)
def test_processing_a_copy_leaves_the_original_deep_zoom_alone(broker):
    from topobank.testing.factories import SurfaceFactory

    original = Topography2DFactory(size_x=1, size_y=1)
    original_folder = deepzoom_id(original)
    assert original_folder is not None

    copy = original.deepcopy(SurfaceFactory(created_by=original.created_by))
    assert deepzoom_id(copy) is None
    copy.refresh_cache()

    assert deepzoom_id(copy) not in (None, original_folder)
    assert ManifestSet.objects.filter(pk=original_folder).exists()
    assert deepzoom_id(Topography.objects.get(pk=original.pk)) == original_folder


@pytest.mark.django_db(transaction=True)
def test_a_failing_cleanup_does_not_mask_the_error(broker):
    topo = Topography1DFactory()
    error = ValueError("the real one")

    with mock.patch(
        "topobank_file_processing.handler.inspect_datafile", side_effect=error
    ), mock.patch.object(
        Topography, "record_failed_inspection", side_effect=RuntimeError("cleanup")
    ):
        with pytest.raises(ValueError, match="the real one"):
            topo.refresh_cache()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("step", ["squeezed", "thumbnail", "pyramid", "deepzoom"])
def test_running_out_of_time_fails_the_refresh_and_deletes_its_files(
    broker, written, step
):
    """The soft time limit is no problem with the file being generated: it is not
    caught like one, and the files the refresh wrote so far are deleted rather
    than left behind unreferenced."""
    from celery.exceptions import SoftTimeLimitExceeded

    topo = Topography2DFactory(size_x=1, size_y=1)
    old_ids = _derived_ids(topo)
    written.clear()

    def run_out_of_time(_):
        raise SoftTimeLimitExceeded()

    with _after_writing(step, run_out_of_time):
        with pytest.raises(SoftTimeLimitExceeded):
            topo.refresh_cache()

    assert _all_gone(written)
    assert _derived_ids(Topography.objects.get(pk=topo.pk)) == old_ids
    assert Manifest.objects.filter(pk__in=[old_ids[0], old_ids[2]]).count() == 2
    assert ManifestSet.objects.filter(pk=old_ids[1]).exists()


@pytest.mark.django_db(transaction=True)
def test_an_inline_refresh_racing_a_run_leaks_no_files(broker):
    topo = Topography1DFactory()
    broker.clear()
    first_ids = _derived_ids(topo)
    assert run_task(topo)
    inline_ids = []

    def an_inline_refresh_lands(_):
        if not inline_ids:
            inline_ids.append(None)  # only once: the inline refresh comes here too
            inline = Topography.objects.get(pk=topo.pk)
            inline.refresh_cache()
            inline_ids[:] = [thumbnail_id(inline), squeezed_id(inline)]

    ct = ContentType.objects.get_for_model(Topography)
    with _after_writing("squeezed", an_inline_refresh_lands):
        task_dispatch.apply(args=[ct.id, topo.pk], task_id=str(topo.task_id)).get()

    assert None not in inline_ids
    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.SUCCESS
    live = {thumbnail_id(stored), squeezed_id(stored)}
    replaced = {first_ids[0], first_ids[2], *inline_ids} - live
    assert len(replaced) == 4
    # Every file that is no longer referenced is gone, the inline refresh's too
    assert not Manifest.objects.filter(pk__in=replaced).exists()
    assert Manifest.objects.filter(pk__in=live).count() == 2


@pytest.mark.django_db(transaction=True)
def test_an_inline_refresh_dispatches_no_processing(broker):
    """`refresh_cache` is the processing: neither reading the data file nor
    saving what it found may queue another run."""
    topo = Topography1DFactory()
    Topography.objects.filter(pk=topo.pk).update(
        task_state=TaskStateModel.NOTRUN, task_id=None, resolution_x=None
    )
    topo.refresh_from_db()
    broker.clear()

    topo.refresh_cache()

    assert broker == []
    stored = Topography.objects.get(pk=topo.pk)
    assert stored.resolution_x is not None
    assert stored.task_state == TaskStateModel.NOTRUN

    # The same for a processed measurement whose file now reads differently
    Topography.objects.filter(pk=topo.pk).update(
        task_state=TaskStateModel.SUCCESS, size_x=topo.size_x * 2
    )
    Topography.objects.get(pk=topo.pk).refresh_cache()

    assert broker == []


@pytest.mark.django_db(transaction=True)
def test_a_failed_save_of_the_results_leaks_no_files(broker, written):
    topo = Topography1DFactory()
    old_ids = _derived_ids(topo)
    written.clear()

    with mock.patch.object(
        Topography, "apply_inspection", side_effect=RuntimeError("lock wait timeout")
    ):
        with pytest.raises(RuntimeError, match="lock wait timeout"):
            topo.refresh_cache()

    assert _all_gone(written)
    assert _derived_ids(Topography.objects.get(pk=topo.pk)) == old_ids


@pytest.mark.django_db(transaction=True)
def test_a_measurement_deleted_during_an_inline_refresh_leaks_no_files(
    broker, written
):
    topo = Topography1DFactory()
    written.clear()

    def get_deleted(_):
        Topography.objects.filter(pk=topo.pk).delete()

    with _after_writing("squeezed", get_deleted):
        topo.refresh_cache()

    assert _all_gone(written)
    assert not Topography.objects.filter(pk=topo.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_a_failed_replacement_retires_the_old_file_once(broker, caplog):
    topo = Topography1DFactory()
    old_squeezed = squeezed_id(topo)

    with _failing_to_write("squeezed", OSError("storage unavailable")):
        topo.refresh_cache()

    assert squeezed_id(Topography.objects.get(pk=topo.pk)) is None
    assert not Manifest.objects.filter(pk=old_squeezed).exists()
    assert "Could not delete derived file" not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_a_run_whose_results_fail_to_save_still_records_what_it_found(broker):
    topo = Topography1DFactory()
    broker.clear()
    Topography.objects.filter(pk=topo.pk).update(
        task_state=TaskStateModel.SUCCESS, task_id=uuid.uuid4(), resolution_x=None
    )
    topo.refresh_from_db()
    assert run_task(topo, force=True)
    (args, task_id), = broker

    with mock.patch.object(
        Topography, "apply_inspection", side_effect=RuntimeError("lock wait timeout")
    ):
        task_dispatch.apply(args=args, task_id=task_id)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.resolution_x is not None


@pytest.mark.django_db(transaction=True)
def test_a_failed_refresh_deletes_each_of_its_files_once(broker, written):
    topo = Topography2DFactory(size_x=1, size_y=1)
    written.clear()
    real_inspect = inspection._inspect
    real_delete_keys = derived_storage.delete_keys
    deleted = []

    def inspect_then_fail(*args):
        real_inspect(*args)
        raise RuntimeError("worker lost")

    def delete_keys(storage, keys):
        keys = list(keys)
        deleted.extend(keys)
        return real_delete_keys(storage, keys)

    # Whichever path deletes (the writer, or `_discard`), and on whichever
    # storage (one key at a time, or a batch)
    with mock.patch.object(inspection, "_inspect", inspect_then_fail), \
            mock.patch.object(derived_storage, "delete_keys", delete_keys), \
            mock.patch("topobank.manager.models.delete_keys", delete_keys):
        with pytest.raises(RuntimeError):
            topo.refresh_cache()

    assert sorted(deleted) == sorted(written)
    assert _all_gone(written)


@pytest.mark.django_db(transaction=True)
def test_a_derived_file_that_fails_partway_leaves_no_files(broker, written):
    topo = Topography2DFactory(size_x=1, size_y=1)
    written.clear()

    def descriptor_fails(_):
        raise RuntimeError("could not write dzi.json")

    with _after_writing("deepzoom", descriptor_fails):
        topo.refresh_cache()

    stored = Topography.objects.get(pk=topo.pk)
    assert deepzoom_id(stored) is None
    in_use = set(stored.derived.files.values_list("file", flat=True))
    assert {
        stored.thumbnail_file().file.name,
        stored.derived_file(SQUEEZED_FILENAME).file.name,
    } < in_use
    tiles = [key for key in written if key not in in_use]
    assert tiles
    assert _all_gone(tiles)


@pytest.mark.django_db(transaction=True)
def test_a_rolled_back_save_records_what_was_found_without_its_files(broker):
    topo = Topography1DFactory()
    old_ids = _derived_ids(topo)
    broker.clear()
    Topography.objects.filter(pk=topo.pk).update(
        task_state=TaskStateModel.SUCCESS, task_id=uuid.uuid4(), resolution_x=None
    )
    topo.refresh_from_db()
    assert run_task(topo, force=True)
    (args, task_id), = broker
    real_save = Topography._save_inspection
    calls = []

    def deadlock_once(self, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError("deadlock detected")
        return real_save(self, **kwargs)

    with mock.patch.object(Topography, "_save_inspection", deadlock_once):
        task_dispatch.apply(args=args, task_id=task_id)

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.task_state == TaskStateModel.FAILURE
    assert stored.resolution_x is not None
    assert _derived_ids(stored) == old_ids


@pytest.mark.django_db(transaction=True)
def test_unreadable_instrument_parameters_do_not_stop_an_incomplete_inspection(
    broker,
):
    topo = Topography2DFactory(size_x=1, size_y=1)
    Topography.objects.filter(pk=topo.pk).update(
        size_x=None, size_y=None, channel_names=[], datafile_format=None,
        instrument_parameters={"resolution": {"value": "not a number"}},
    )
    topo.refresh_from_db()

    topo.refresh_cache()

    stored = Topography.objects.get(pk=topo.pk)
    assert stored.datafile_format is not None
    assert stored.channel_names


@pytest.mark.django_db(transaction=True)
def test_a_single_derived_file_is_written_like_an_inspection_writes_it(broker):
    topo = Topography1DFactory()
    old = squeezed_id(topo)

    topo.make_squeezed()

    stored = Topography.objects.get(pk=topo.pk)
    assert squeezed_id(stored) != old
    assert stored.derived_file(SQUEEZED_FILENAME).file.name.startswith(
        f"{processing_storage_prefix()}/"
    )
    squeezed = stored.derived_file(SQUEEZED_FILENAME)
    assert squeezed.size_bytes == squeezed.file.size
    assert not Manifest.objects.filter(pk=old).exists()


@pytest.mark.django_db(transaction=True)
def test_a_single_derived_file_is_saved_without_a_save_of_the_measurement(broker):
    topo = Topography1DFactory()
    old = thumbnail_id(topo)

    topo.make_thumbnail()

    stored = Topography.objects.get(pk=topo.pk)
    assert thumbnail_id(stored) == thumbnail_id(topo)
    assert thumbnail_id(stored) not in (None, old)
    assert not Manifest.objects.filter(pk=old).exists()


def _derived_files(topo):
    """File name -> storage key of the files in the measurement's derived folder."""
    return dict(
        Manifest.objects.filter(folder_id=topo.derived_id).values_list(
            "filename", "file"
        )
    )


@pytest.mark.django_db(transaction=True)
def test_a_step_rerun_on_a_stale_instance_keeps_the_other_steps_files(broker):
    # Two instances of one measurement, loaded before either reruns a step. The
    # first rerun replaces the derived folder and deletes the old one, which
    # the second instance still references.
    pk = Topography2DFactory().pk
    first = Topography.objects.get(pk=pk)
    second = Topography.objects.get(pk=pk)
    original = first.derived_id
    before = _derived_files(first)
    assert {"squeezed.nc", "dzi.json"} <= set(before)

    first.make_thumbnail()
    second.make_thumbnail()

    stored = Topography.objects.get(pk=pk)
    after = _derived_files(stored)
    # But for the index and the report of the run that wrote the first folder,
    # which describe a folder that is no more
    assert set(RUN_FILENAMES) <= set(before)
    assert set(after) == set(before) - set(RUN_FILENAMES)
    for filename in RUN_FILENAMES:
        assert not default_storage.exists(before.pop(filename))
    # The other steps' files are the ones written before, and still there
    for filename, key in before.items():
        if not filename.startswith("thumbnail."):
            assert after[filename] == key
            assert default_storage.exists(key)
    assert stored.derived_file(SQUEEZED_FILENAME).folder_id == stored.derived_id
    assert deepzoom_id(stored) == stored.derived_id
    assert thumbnail_id(stored) == thumbnail_id(second)
    assert default_storage.exists(stored.thumbnail_file().file.name)
    # Each rerun retired the folder it replaced
    assert stored.derived_id == second.derived_id
    assert not ManifestSet.objects.filter(pk__in=[original, first.derived_id]).exists()


@pytest.mark.django_db(transaction=True)
def test_a_step_rerun_on_a_deleted_measurement_leaks_no_files(broker, written):
    topo = Topography2DFactory()
    written.clear()

    def get_deleted(_):
        Topography.objects.filter(pk=topo.pk).delete()

    with _after_writing("thumbnail", get_deleted):
        topo.make_thumbnail()

    assert _all_gone(written)
    assert not Topography.objects.filter(pk=topo.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_a_step_rerun_by_a_superseded_run_discards_its_files(broker, written):
    topo = Topography2DFactory()
    assert run_task(topo)
    # As inside the run that was just dispatched...
    topo._task_run = TaskRun(str(topo.task_id), topo.task_start_time)
    # ...which a newer dispatch takes over
    assert run_task(Topography.objects.get(pk=topo.pk), force=True)
    stored_ids = _derived_ids(Topography.objects.get(pk=topo.pk))
    files = _derived_files(topo)
    written.clear()

    topo.make_thumbnail()

    assert written and _all_gone(written)
    stored = Topography.objects.get(pk=topo.pk)
    assert _derived_ids(stored) == stored_ids
    assert _derived_files(stored) == files
    assert _derived_ids(topo) == stored_ids


@pytest.mark.django_db(transaction=True)
def test_a_derived_file_that_fails_to_be_saved_leaves_the_measurement_as_it_was(
    broker, written
):
    topo = Topography1DFactory()
    old = squeezed_id(topo)
    count = Manifest.objects.count()
    written.clear()

    with mock.patch(
        "django.db.models.Model.save", side_effect=RuntimeError("lock wait timeout")
    ):
        # A failure to save is not swallowed as a failure to generate would be
        with pytest.raises(RuntimeError, match="lock wait timeout"):
            topo.make_squeezed()

    assert squeezed_id(topo) == old
    assert squeezed_id(Topography.objects.get(pk=topo.pk)) == old
    assert Manifest.objects.get(pk=old).file.size > 0
    assert Manifest.objects.count() == count
    assert _all_gone(written)


@pytest.mark.django_db(transaction=True)
def test_a_failed_file_whose_old_one_cannot_be_deleted_still_clears_the_field(
    broker, caplog
):
    topo = Topography1DFactory()
    old = thumbnail_id(topo)

    with mock.patch.object(
        Topography, "_make_thumbnail", side_effect=OSError("render")
    ), mock.patch.object(ManifestSet, "delete", side_effect=OSError("storage")):
        # The old derived folder is retired as a whole
        topo.make_thumbnail()  # none_on_error: must not raise

    assert thumbnail_id(Topography.objects.get(pk=topo.pk)) is None
    assert Manifest.objects.filter(pk=old).exists()
    assert "Could not delete derived file" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_a_run_writes_its_files_under_its_task_id(broker):
    topo = Topography1DFactory()
    broker.clear()
    assert run_task(Topography.objects.get(pk=topo.pk), force=True)
    (args, task_id), = broker

    task_dispatch.apply(args=args, task_id=task_id).get()

    stored = Topography.objects.get(pk=topo.pk)
    folder = stored.processing_folder(task_id)
    assert stored.derived_file(SQUEEZED_FILENAME).file.name.startswith(f"{folder}/")
    assert stored.thumbnail_file().file.name.startswith(f"{folder}/")


@pytest.mark.django_db(transaction=True)
def test_deleting_a_derived_folder_races_a_partial_refresh(broker):
    """Rerunning one step locks the measurement and then moves the files of the
    other steps. Deleting the folder locks the measurement first as well: it
    waits for the refresh without holding the files the refresh moves, and
    then deletes what is left in the folder, not the files that were moved."""
    topo = Topography2DFactory(size_x=1, size_y=1)
    old_folder = topo.derived_id
    old_thumbnail = thumbnail_id(topo)
    squeezed = Manifest.objects.get(pk=squeezed_id(topo))
    locked, release = threading.Event(), threading.Event()
    attach = Topography._attach_derived
    errors = []

    def attach_once_released(self, result, row):
        # The measurement is locked here, its files not yet
        locked.set()
        assert release.wait(timeout=30)
        return attach(self, result, row)

    def run(target):
        def guarded():
            try:
                target()
            except Exception as exc:  # surfaced below
                errors.append(exc)
            finally:
                connection.close()

        thread = threading.Thread(target=guarded)
        thread.start()
        return thread

    def deletion_waits():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE wait_event_type = 'Lock' "
                    "AND datname = current_database() AND pid <> pg_backend_pid()"
                )
                if cursor.fetchone()[0]:
                    return True
            time.sleep(0.05)
        return False

    with mock.patch.object(Topography, "_attach_derived", attach_once_released):
        refresh = run(
            lambda: Topography.objects.get(pk=topo.pk).make_thumbnail(
                none_on_error=False
            )
        )
        deletion = None
        try:
            assert locked.wait(timeout=30)
            deletion = run(lambda: ManifestSet.objects.get(pk=old_folder).delete())
            waited = deletion_waits()
        finally:
            release.set()
            refresh.join(timeout=30)
            if deletion is not None:
                deletion.join(timeout=30)
    assert waited
    # A deadlock is an OperationalError in one of the two
    assert not errors, errors
    assert not ManifestSet.objects.filter(pk=old_folder).exists()
    stored = Topography.objects.get(pk=topo.pk)
    assert stored.derived_id not in (None, old_folder)
    assert thumbnail_id(stored) not in (None, old_thumbnail)
    assert not Manifest.objects.filter(pk=old_thumbnail).exists()
    # The file of the step that did not run was moved, and survives
    assert squeezed_id(stored) == squeezed.pk
    assert default_storage.exists(squeezed.file.name)
    assert stored.read().heights() is not None
