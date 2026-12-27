"""The management command `make_pyramids`: the height pyramid for measurements
that have none, written from the heights `read` returns, so also where the
original data file is gone."""

from io import StringIO
from unittest import mock
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.utils import timezone
from topobank_file_processing.files import SQUEEZED_FILENAME

from topobank.files.models import Manifest
from topobank.manager.management.commands.make_pyramids import (
    measurements_without_pyramid,
)
from topobank.manager.models import (
    ProcessingStepRecord,
    PyramidGenerationException,
    Topography,
)
from topobank.taskapp.models import TaskRun
from topobank.testing.factories import (
    SurfaceFactory,
    Topography1DFactory,
    Topography2DFactory,
)

PYRAMID = "pyramid.ozx"


def _fresh(topo):
    return Topography.objects.get(pk=topo.pk)


def _derived(topo, filename):
    return Manifest.objects.filter(
        folder_id=_fresh(topo).derived_id, filename=filename
    ).first()


def _without_pyramid(**kwargs):
    """A map as it is after a deployment starts to write pyramids: processed,
    but without the file and without a record of the step."""
    topo = Topography2DFactory(**kwargs)
    assert _derived(topo, PYRAMID) is not None
    _derived(topo, PYRAMID).delete()
    ProcessingStepRecord.objects.filter(topography=topo, name="pyramid").delete()
    return topo


def _run(*args):
    out, err = StringIO(), StringIO()
    call_command("make_pyramids", *args, stdout=out, stderr=err)
    return out.getvalue(), err.getvalue()


@pytest.mark.django_db
def test_writes_the_pyramid_and_keeps_the_other_files():
    topo = _without_pyramid()
    done = Topography2DFactory()
    squeezed = _derived(topo, SQUEEZED_FILENAME).file.name
    untouched = _derived(done, PYRAMID).file.name
    assert list(measurements_without_pyramid()) == [topo]

    out, err = _run()

    assert "1 measurement(s) have no current pyramid" in out
    assert "Wrote 1 pyramid(s); 0 skipped; 0 failed." in out
    assert err == ""
    assert _derived(topo, PYRAMID) is not None
    assert _derived(topo, SQUEEZED_FILENAME).file.name == squeezed
    assert _derived(done, PYRAMID).file.name == untouched
    record = ProcessingStepRecord.objects.get(topography=topo, name="pyramid")
    assert record.succeeded
    # Still current, so analyses keep reading the squeezed datafile
    assert _fresh(topo).squeezed_datafile_is_current()
    assert not measurements_without_pyramid().exists()


@pytest.mark.django_db
def test_needs_no_data_file_where_the_squeezed_datafile_is_current():
    topo = _without_pyramid()
    # The data file is gone from storage
    _fresh(topo).datafile.file.delete(save=False)

    def no_raw_file(*args, **kwargs):
        raise AssertionError("The original data file was read")

    with mock.patch.object(Topography, "_read", no_raw_file):
        out, _ = _run()

    assert "Wrote 1 pyramid(s)" in out
    assert _derived(topo, PYRAMID) is not None


@pytest.mark.django_db
def test_a_pyramid_that_was_lost_is_written_again():
    """The step is recorded as done, but the file is not there."""
    topo = Topography2DFactory()
    _derived(topo, PYRAMID).delete()
    assert ProcessingStepRecord.objects.filter(
        topography=topo, name="pyramid", succeeded=True
    ).exists()

    out, _ = _run()

    assert "Wrote 1 pyramid(s)" in out
    assert _derived(topo, PYRAMID) is not None


@pytest.mark.django_db
def test_a_pyramid_that_is_gone_from_storage_is_found_on_request():
    """The step is recorded as done and the folder lists the file, but storage
    does not have it."""
    topo = Topography2DFactory()
    kept = Topography2DFactory()
    untouched = _derived(kept, PYRAMID).file.name
    manifest = _derived(topo, PYRAMID)
    manifest.file.storage.delete(manifest.file.name)

    out, _ = _run()
    assert "Wrote 0 pyramid(s)" in out

    out, _ = _run("--check-storage", "--dry-run")
    assert "0 measurement(s) have no current pyramid" in out
    assert "1 more have a pyramid that is not in storage" in out

    out, _ = _run("--check-storage")
    assert "Wrote 1 pyramid(s)" in out
    written = _derived(topo, PYRAMID)
    assert written.file.storage.exists(written.file.name)
    assert _derived(kept, PYRAMID).file.name == untouched


@pytest.mark.django_db
def test_a_pyramid_is_discarded_if_processing_was_dispatched_meanwhile():
    """Not swapped in over the files of the later processing, and not counted
    as written."""
    topo = _without_pyramid()
    write = Topography._write_derived

    def dispatched_while_writing(self, name, st_topo):
        written = write(self, name, st_topo)
        # As a dispatch does: another task id for the row
        Topography.objects.filter(pk=self.pk).update(task_id=uuid4())
        return written

    with mock.patch.object(Topography, "_write_derived", dispatched_while_writing):
        instance = _fresh(topo)
        assert instance.make_pyramid() is False
        assert instance._task_run is None
        out, _ = _run()

    assert "Wrote 0 pyramid(s); 1 skipped; 0 failed." in out
    assert _derived(topo, PYRAMID) is None
    # Without a dispatch in between it is written
    assert _fresh(topo).make_pyramid() is True


@pytest.mark.django_db
def test_a_measurement_that_is_being_processed_is_left_to_that():
    topo = _without_pyramid()
    Topography.objects.filter(pk=topo.pk).update(task_state=Topography.STARTED)

    assert _fresh(topo).make_pyramid() is False
    assert _derived(topo, PYRAMID) is None


@pytest.mark.django_db
def test_the_run_that_has_the_measurement_writes_its_pyramid():
    """A run is started when its worker is called (`run_task`): the state does
    not keep it from writing the pyramid under its own token."""
    topo = _without_pyramid()
    Topography.objects.filter(pk=topo.pk).update(
        task_state=Topography.STARTED, task_id=uuid4(), task_start_time=timezone.now()
    )
    instance = _fresh(topo)
    run = TaskRun(str(instance.task_id), instance.task_start_time)
    instance._task_run = run

    assert instance.make_pyramid() is True
    assert instance._task_run is run
    assert _derived(topo, PYRAMID) is not None


@pytest.mark.django_db
def test_a_negative_limit_is_refused():
    topo = _without_pyramid()

    with pytest.raises(CommandError, match="--limit"):
        _run("--limit", "-1")
    assert _derived(topo, PYRAMID) is None


@pytest.mark.django_db
def test_line_scans_have_no_pyramid_to_write():
    Topography1DFactory()

    assert not measurements_without_pyramid().exists()
    assert not measurements_without_pyramid(force=True).exists()


@pytest.mark.django_db
def test_a_dry_run_writes_nothing():
    topo = _without_pyramid()

    out, _ = _run("--dry-run")

    assert "1 measurement(s) have no current pyramid" in out
    assert "Wrote" not in out
    assert _derived(topo, PYRAMID) is None


@pytest.mark.django_db
def test_can_be_limited_to_datasets_and_to_a_number():
    first, second = SurfaceFactory(), SurfaceFactory()
    wanted = _without_pyramid(surface=first)
    other = _without_pyramid(surface=second)

    _run("--surface", str(first.pk))

    assert _derived(wanted, PYRAMID) is not None
    assert _derived(other, PYRAMID) is None

    more = _without_pyramid(surface=second)
    out, _ = _run("--limit", "1")

    assert "2 measurement(s) have no current pyramid" in out
    assert "Wrote 1 pyramid(s)" in out
    # In the order of their ids
    assert _derived(other, PYRAMID) is not None
    assert _derived(more, PYRAMID) is None


@pytest.mark.django_db
def test_force_writes_pyramids_that_are_there():
    topo = Topography2DFactory()
    before = _derived(topo, PYRAMID).file.name

    out, _ = _run()
    assert "Wrote 0 pyramid(s)" in out
    assert _derived(topo, PYRAMID).file.name == before

    out, _ = _run("--force")
    assert "Wrote 1 pyramid(s)" in out
    assert _derived(topo, PYRAMID).file.name != before


@pytest.mark.django_db
def test_a_failure_is_reported_and_the_others_go_on():
    broken = _without_pyramid()
    fine = _without_pyramid()
    squeezed = _derived(broken, SQUEEZED_FILENAME).file.name
    write = Topography._write_derived

    def fail_for_one(self, name, st_topo):
        if self.pk == broken.pk:
            raise RuntimeError("no heights")
        return write(self, name, st_topo)

    with mock.patch.object(Topography, "_write_derived", fail_for_one):
        out, err = _run()

    assert "Wrote 1 pyramid(s); 0 skipped; 1 failed." in out
    assert f"Failed: {broken.pk}" in out
    assert f"Measurement {broken.pk}" in err and "no heights" in err
    assert _derived(fine, PYRAMID) is not None
    # As it was: no pyramid, and its other files
    assert _derived(broken, PYRAMID) is None
    assert _derived(broken, SQUEEZED_FILENAME).file.name == squeezed
    assert list(measurements_without_pyramid()) == [broken]


@pytest.mark.django_db
def test_make_pyramid_raises_and_tells_whether_it_wrote(settings):
    topo = _without_pyramid()

    with mock.patch.object(Topography, "read", side_effect=RuntimeError("gone")):
        with pytest.raises(PyramidGenerationException, match="gone"):
            _fresh(topo).make_pyramid()
    assert _fresh(topo).make_pyramid() is True
    assert _fresh(Topography1DFactory()).make_pyramid() is False

    settings.TOPOBANK_PROCESSING_STEPS = ["squeezed"]
    assert _fresh(topo).make_pyramid() is False


@pytest.mark.django_db
def test_a_deployment_without_the_step_is_told_so(settings):
    settings.TOPOBANK_PROCESSING_STEPS = ["squeezed", "thumbnail"]

    with pytest.raises(CommandError, match="TOPOBANK_PROCESSING_STEPS"):
        _run()


@pytest.mark.django_db
def test_published_needs_the_publication_plugin():
    from django.apps import apps

    if apps.is_installed("topobank_publication"):
        pytest.skip("The publication plugin is installed")
    with pytest.raises(CommandError, match="publication plugin"):
        _run("--published")
