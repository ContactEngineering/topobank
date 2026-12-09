"""`Topography.refresh_cache` processes through `topobank_file_processing.run`,
with Django's file storage as the run's storage."""

import json
import os
from unittest import mock

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from topobank_file_processing import inspection

from topobank.files.models import Manifest
from topobank.manager import processing
from topobank.manager.models import Topography, processing_storage_prefix
from topobank.manager.steps import DEEPZOOM_FILENAME, SQUEEZED_FILENAME
from topobank.manager.storage import DjangoStorage, list_keys
from topobank.settings import defaults
from topobank.testing.factories import Topography1DFactory, Topography2DFactory


def _files(topo):
    return dict(topo.derived.files.values_list("filename", "file"))


def _run_keys(topo):
    """Everything stored under the measurement's processing folder."""
    return sorted(list_keys(default_storage, topo.processing_folder("").rstrip("/")))


@pytest.mark.django_db
def test_a_deployment_that_lists_no_steps_writes_the_squeezed_datafile_only(settings):
    assert defaults.TOPOBANK_PROCESSING_STEPS == ["squeezed"]
    assert defaults.TOPOBANK_PROCESSING_STORAGE_PREFIX == "derived"
    del settings.TOPOBANK_PROCESSING_STEPS

    topo = Topography2DFactory(size_x=1, size_y=1)

    assert sorted(_files(topo)) == ["index.json", "result.json", "squeezed.nc"]
    assert topo.derived_file(SQUEEZED_FILENAME) is not None
    assert topo.thumbnail_file() is None and topo.derived_file(DEEPZOOM_FILENAME) is None
    assert list(topo.processing_steps.values_list("name", flat=True)) == ["squeezed"]
    # Renewing the files of a step the deployment does not run does nothing
    with mock.patch.object(Topography, "read", side_effect=AssertionError("read")):
        # Nor is the data file read for it
        topo.make_deepzoom()
        topo.make_deepzoom(none_on_error=False)
        # The thumbnail is a built-in step, but not one this deployment runs
        topo.make_thumbnail()
        topo.make_thumbnail(none_on_error=False)
    assert sorted(_files(Topography.objects.get(pk=topo.pk))) == [
        "index.json",
        "result.json",
        "squeezed.nc",
    ]


@pytest.mark.django_db
def test_the_derived_folder_holds_the_index_and_the_report_of_its_run(
    django_capture_on_commit_callbacks,
):
    topo = Topography2DFactory(size_x=1, size_y=1)
    first = _files(topo)
    folder = os.path.dirname(first["squeezed.nc"])
    assert folder.startswith(f"{processing_storage_prefix()}/{topo.pk}/")
    # All files of a run lie in its folder, the run's own among them
    assert first["index.json"] == f"{folder}/index.json"
    assert first["result.json"] == f"{folder}/result.json"

    with default_storage.open(first["index.json"]) as fobj:
        index = processing.DerivedIndex.model_validate(json.load(fobj))
    assert {item["filename"]: item["key"] for item in index.files} == {
        name: key
        for name, key in first.items()
        if name not in processing.RUN_FILENAMES
    }
    assert set(index.steps) == set(
        topo.processing_steps.values_list("name", flat=True)
    )
    with default_storage.open(first["result.json"]) as fobj:
        report = processing.RunReport.model_validate(json.load(fobj))
    processing.validate_report(report)
    assert report.measurement == topo.pk
    assert report.target == folder
    assert sorted(report.result.written_keys()) == sorted(first.values())
    assert report.result.fields["resolution_x"] == topo.resolution_x

    # The next run replaces the folder as a whole, its index and report included
    with django_capture_on_commit_callbacks(execute=True):
        topo.refresh_cache()
    second = _files(Topography.objects.get(pk=topo.pk))
    assert set(second) == set(first)
    assert not set(second.values()) & set(first.values())
    assert _run_keys(topo) == sorted(second.values())


@pytest.mark.django_db
def test_the_index_holds_the_digest_of_the_parameters_of_its_run():
    """Of the measurement as the inspection left it, so that the files can be
    told to be current for as long as nothing they depend on is changed."""
    topo = Topography2DFactory(size_x=1, size_y=1)

    with default_storage.open(_files(topo)["index.json"]) as fobj:
        index = json.load(fobj)

    stored = Topography.objects.get(pk=topo.pk)
    digest = stored.inspection_parameters(filename=stored.datafile.filename).digest()
    assert index["parameters_digest"] == digest
    stored.detrend_mode = "curvature"
    assert (
        stored.inspection_parameters(filename=stored.datafile.filename).digest()
        != digest
    )


@pytest.mark.django_db
def test_a_measurement_without_complete_metadata_keeps_no_report(
    django_capture_on_commit_callbacks,
):
    topo = Topography2DFactory(size_x=1, size_y=1)
    Topography.objects.filter(pk=topo.pk).update(
        size_x=None, size_y=None, size_editable=True
    )
    topo = Topography.objects.get(pk=topo.pk)
    before = _files(topo)

    with mock.patch.object(
        type(processing.get_adapter("topography-map")),
        "channel_fields",
        return_value={"size_editable": True},
    ):
        with django_capture_on_commit_callbacks(execute=True):
            topo.refresh_cache()

    # No step ran: the derived folder is the one it was, and the run left
    # nothing in storage
    assert _files(Topography.objects.get(pk=topo.pk)) == before
    assert _run_keys(topo) == sorted(before.values())


@pytest.mark.django_db
def test_a_failed_run_raises_its_own_error_and_leaves_nothing_in_storage(
    django_capture_on_commit_callbacks,
):
    topo = Topography1DFactory()
    before = _files(topo)

    error = RuntimeError("broken reader")
    with mock.patch.object(inspection, "undefined_data_fraction", side_effect=error):
        with django_capture_on_commit_callbacks(execute=True):
            with pytest.raises(RuntimeError) as raised:
                topo.refresh_cache()

    # The error itself, not an account of it
    assert raised.value is error
    assert _files(Topography.objects.get(pk=topo.pk)) == before
    assert _run_keys(topo) == sorted(before.values())


@pytest.mark.django_db
def test_a_step_cannot_claim_a_file_of_the_run():
    topo = Topography1DFactory()
    result = processing.InspectionResult(
        derived={
            "squeezed": {
                "version": "1",
                "required": True,
                "files": [
                    {
                        "filename": "squeezed.nc",
                        "key": f"{topo.processing_folder('x')}/index.json",
                        "size": 1,
                    }
                ],
            }
        },
        complete=True,
    )
    # Not built so: changed after
    result.derived["squeezed"]["files"][0]["filename"] = "index.json"

    with pytest.raises(ValueError, match="a file of the run"):
        topo.apply_inspection(result, prefix=topo.processing_folder("x"))


@pytest.mark.django_db
def test_a_result_changed_after_it_was_built_is_refused_not_coerced():
    """`"false"` would validate as False, but is a truthy string to whatever
    records the result unchecked: the steps a whole run did not rerun would
    lose their files and records."""
    topo = Topography1DFactory()
    steps = sorted(topo.processing_steps.values_list("name", "version"))
    result = processing.InspectionResult(complete=False)
    # Not built so: changed after
    result.complete = "false"

    with pytest.raises(ValueError, match="complete"):
        topo.apply_inspection(result, prefix=topo.processing_folder("x"))

    assert sorted(topo.processing_steps.values_list("name", "version")) == steps


@pytest.mark.django_db
def test_the_files_of_a_run_are_confined_to_its_folder():
    topo = Topography1DFactory()
    result = processing.InspectionResult(
        run_files=[{"filename": "result.json", "key": "derived/other/result.json"}]
    )

    with pytest.raises(ValueError, match="not under"):
        topo.apply_inspection(result, prefix=topo.processing_folder("x"))
    result.run_files = [{"filename": "squeezed.nc", "key": "x"}]
    with pytest.raises(ValueError, match="malformed files of the run"):
        topo.apply_inspection(result, prefix=topo.processing_folder("x"))


#
# Django's file storage as the storage of a run
#


def test_django_storage_moves_whole_files(tmp_path):
    storage = DjangoStorage(default_storage)
    source = tmp_path / "file"
    source.write_bytes(b"abc")
    key = f"derived/test-django-storage/{tmp_path.name}/a.nc"

    assert storage.upload(str(source), key) == 3
    storage.download(key, str(tmp_path / "copy"))
    assert (tmp_path / "copy").read_bytes() == b"abc"
    storage.delete([key, f"{key}.none"])
    assert not default_storage.exists(key)
    with pytest.raises(FileNotFoundError):
        storage.download(key, str(tmp_path / "copy"))


def test_django_storage_reports_a_missing_object_as_a_missing_file(tmp_path):
    """An object store raises its client's error, and only when the file is
    read."""

    class ClientError(Exception):
        response = {"Error": {"Code": "NoSuchKey"}}

    backend = mock.MagicMock()
    backend.open.return_value.__enter__.side_effect = ClientError()
    with pytest.raises(FileNotFoundError):
        DjangoStorage(backend).download("a/b", str(tmp_path / "copy"))
    # Any other error is the client's own
    ClientError.response = {"Error": {"Code": "AccessDenied"}}
    with pytest.raises(ClientError):
        DjangoStorage(backend).download("a/b", str(tmp_path / "copy"))


def test_django_storage_refuses_a_key_the_backend_would_change(tmp_path):
    """A run records the keys it built: the file must be there, not elsewhere."""
    source = tmp_path / "file"
    source.write_bytes(b"abc")
    key = f"derived/test-django-storage/{tmp_path.name}/a.nc"
    backend = mock.Mock(wraps=default_storage)
    backend.save = lambda name, fobj: default_storage.save(f"{name}.other", fobj)
    # No bucket: deleted a key at a time, through the backend
    backend.bucket = None

    with pytest.raises(OSError, match="under its key"):
        DjangoStorage(backend).upload(str(source), key)

    assert not default_storage.exists(f"{key}.other")


def test_the_writer_of_old_writes_through_django_storage(tmp_path):
    """`StorageWriter(storage, prefix)`, as code written before `run` calls it."""
    source = tmp_path / "file"
    source.write_bytes(b"abc")
    prefix = f"derived/test-django-storage/{tmp_path.name}"

    writer = processing.StorageWriter(default_storage, prefix)
    written = writer.save("mesh maps/a.nc", str(source))

    assert written == {"key": f"{prefix}/mesh_maps/a.nc", "size": 3}
    assert default_storage.exists(written["key"])
    writer.delete()
    assert not default_storage.exists(written["key"])
    assert writer.keys == []


@pytest.mark.django_db
def test_a_run_reads_the_data_file_from_storage():
    """Not from the instance: what the request names is all a run has."""
    topo = Topography1DFactory()
    request = topo.processing_request(topo.processing_folder("run"), task_id=None)

    assert request.source == topo.datafile.file.name
    assert request.measurement == topo.pk
    assert json.loads(json.dumps(request.model_dump(mode="json")))["parameters"]["name"] == topo.name
    # A data file that is gone fails the run with the error the missing-file
    # report is made from
    Manifest.objects.filter(pk=topo.datafile.pk).update(file="uploads/none.txt")
    topo = Topography.objects.get(pk=topo.pk)
    assert not default_storage.exists("uploads/none.txt")
    with pytest.raises(FileNotFoundError):
        topo.refresh_cache()
    default_storage.save("uploads/none.txt", ContentFile(b""))
    default_storage.delete("uploads/none.txt")


def test_a_step_version_a_report_may_hold_fits_its_record():
    from topobank_file_processing import schemas

    from topobank.manager.models import ProcessingStepRecord

    assert schemas.MAX_STEP_VERSION_LENGTH == ProcessingStepRecord.VERSION_LENGTH
