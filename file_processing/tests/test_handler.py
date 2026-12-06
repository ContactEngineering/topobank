"""`run(request, storage)`: what every runtime calls, and what it leaves behind."""

import json
import os
from unittest import mock

import pytest
from scipy.io import netcdf_file

from topobank_file_processing import handler, inspection, schemas, steps
from topobank_file_processing.s3 import S3Storage
from topobank_file_processing.storage import (
    FolderWriter,
    LocalStorage,
    clean_filename,
)

from fp_helpers import FIXTURE_DATA_DIR
from fp_helpers import parameters as _parameters

TARGET = "derived/7/run/attempt"


@pytest.fixture
def storage(tmp_path):
    return LocalStorage(str(tmp_path / "storage"))


def _request(storage, filename="10x10.txt", **values):
    storage.upload(os.path.join(FIXTURE_DATA_DIR, filename), f"raw/{filename}")
    return schemas.ProcessingRequest(
        source=f"raw/{filename}",
        target=TARGET,
        parameters=_parameters(filename=filename, **values),
        task_id="e3c1a3a2-55a7-4b0c-8f3e-0d8f6a3f6b11",
        measurement=7,
    )


def _stored(storage, folder=TARGET):
    root = os.path.join(storage.root, *folder.split("/"))
    return sorted(
        os.path.relpath(os.path.join(path, name), root).replace(os.sep, "/")
        for path, _, names in os.walk(root)
        for name in names
    )


def _read_json(storage, key):
    with open(os.path.join(storage.root, *key.split("/"))) as fobj:
        return json.load(fobj)


#
# The run
#


def test_a_run_writes_its_files_its_index_and_its_report(storage):
    request = _request(storage, steps=("squeezed", "thumbnail"))

    # As a runtime gets the request: from JSON
    report = handler.run(json.loads(json.dumps(request.model_dump(mode="json"))), storage)

    assert not report.failed and report.exception is None
    assert (report.task_id, report.measurement) == (request.task_id, 7)
    assert report.result.fields["resolution_x"] == 10
    assert _stored(storage) == [
        "index.json",
        "result.json",
        "squeezed.nc",
        "thumbnail.jpeg",
    ]
    # Every key is built by the run, in its folder
    assert sorted(report.result.written_keys()) == [
        f"{TARGET}/{name}" for name in _stored(storage)
    ]
    schemas.validate_report(report, request)

    # The stored report is the one handed back
    stored = schemas.RunReport.model_validate(_read_json(storage, f"{TARGET}/result.json"))
    schemas.validate_report(stored, request)
    assert stored.model_dump(mode="json") == report.model_dump(mode="json")

    index = schemas.DerivedIndex.model_validate(_read_json(storage, f"{TARGET}/index.json"))
    assert {item["filename"]: item["step"] for item in index.files} == {
        "squeezed.nc": "squeezed",
        "thumbnail.jpeg": "thumbnail",
    }
    assert index.steps == {
        "squeezed": {"version": steps.SqueezedStep.version, "required": False},
        "thumbnail": {"version": "1", "required": True},
    }
    # Of the measurement as it stands after the file was read: with the
    # channel and the kind the inspection determined
    assert index.parameters_digest == report.result.parameters_digest
    assert (
        index.parameters_digest
        == request.parameters.model_copy(
            update=dict(data_source=0, kind="topography-map")
        ).digest()
        != request.parameters.digest()
    )
    # A run of the measurement as it then stands is given those parameters
    again = request.model_copy(
        update=dict(
            target=f"{TARGET}2",
            parameters=request.parameters.model_copy(
                update=dict(data_source=0, kind="topography-map")
            ),
        )
    )
    assert handler.run(again, storage).result.parameters_digest == (
        index.parameters_digest
    )
    assert index.written_at.endswith("+00:00")


def test_a_run_without_complete_metadata_writes_only_its_report(storage):
    request = _request(storage, size_x=None, size_y=None)

    report = handler.run(request, storage)

    assert not report.failed
    assert report.result.derived == {}
    assert _stored(storage) == ["result.json"]
    schemas.validate_report(report, request)


def test_a_failed_run_reports_its_error_and_leaves_no_derived_files(storage):
    request = _request(storage)

    with mock.patch.object(
        inspection, "undefined_data_fraction", side_effect=RuntimeError("broken")
    ):
        report = handler.run(request, storage)

    assert report.failed
    assert report.error["exception_class_path"] == "builtins.RuntimeError"
    assert report.error["message"] == "broken"
    assert "undefined_data_fraction" in report.error["traceback"]
    # For a caller in the same process
    assert isinstance(report.exception, RuntimeError)
    # What was found up to then is kept; the report is written all the same
    assert report.result.fields["resolution_x"] == 10
    assert report.result.derived == {}
    assert _stored(storage) == ["result.json"]
    schemas.validate_report(report, request)
    stored = _read_json(storage, f"{TARGET}/result.json")
    assert stored["error"] == report.error
    assert "exception" not in stored


def test_a_failed_step_deletes_what_the_run_wrote_before(storage):
    """An error the caller wants raised (its time is up, say) fails the run,
    and the files of the steps that ran before are deleted."""

    class OutOfTime(Exception):
        pass

    request = _request(storage, steps=("squeezed", "thumbnail"))
    with mock.patch(
        "topobank_file_processing.steps.ThumbnailStep.write", side_effect=OutOfTime()
    ):
        report = handler.run(request, storage, reraise=(OutOfTime,))

    assert isinstance(report.exception, OutOfTime)
    assert _stored(storage) == ["result.json"]


def test_a_missing_data_file_fails_the_run(storage):
    request = _request(storage)
    storage.delete([request.source])

    report = handler.run(request, storage)

    assert isinstance(report.exception, FileNotFoundError)
    assert _stored(storage) == ["result.json"]


def test_a_report_that_cannot_be_stored_is_raised(storage):
    """Whoever records runs by their stored reports must see the run fail."""
    request = _request(storage, steps=("squeezed",))
    real_upload = storage.upload

    def upload(path, key):
        if key.endswith("result.json"):
            raise OSError("storage is full")
        return real_upload(path, key)

    with mock.patch.object(storage, "upload", upload):
        with pytest.raises(OSError, match="storage is full"):
            handler.run(request, storage)

    assert _stored(storage) == []


def test_a_report_of_a_failed_run_that_cannot_be_stored_is_raised(storage):
    """The error that failed the run is kept as the cause."""
    request = _request(storage).model_copy(update=dict(source="raw/missing.txt"))

    with mock.patch.object(storage, "upload", side_effect=OSError("storage is full")):
        with pytest.raises(OSError, match="storage is full") as raised:
            handler.run(request, storage)

    assert isinstance(raised.value.__cause__, FileNotFoundError)
    assert _stored(storage) == []


def test_a_step_that_cannot_run_fails_the_run_before_the_file_is_read(storage):
    """A step without what it needs (the `pyramid` step without zarr, say)."""
    request = _request(storage, steps=("squeezed", "no.such.Step"))

    with mock.patch.object(storage, "download") as download:
        report = handler.run(request, storage)

    assert not download.called
    assert isinstance(report.exception, ImportError)
    assert _stored(storage) == ["result.json"]


def test_a_run_deletes_what_a_failed_step_could_not(storage):
    """Part of a file whose upload failed, and whose deletion failed at first:
    the step is reported failed, and the run leaves no file nothing names."""
    request = _request(storage, steps=("squeezed", "thumbnail"))
    real_upload, real_delete = storage.upload, storage.delete
    refused = []

    def upload(path, key):
        size = real_upload(path, key)
        if "thumbnail" in key:
            raise OSError("connection reset")
        return size

    def delete(keys):
        keys = list(keys)
        if not refused and any("thumbnail" in key for key in keys):
            refused.append(keys)
            raise OSError("connection reset")
        real_delete(keys)

    with (
        mock.patch.object(storage, "upload", upload),
        mock.patch.object(storage, "delete", delete),
    ):
        report = handler.run(request, storage)

    assert refused
    assert report.error is None
    assert "error" in report.result.derived["thumbnail"]
    assert _stored(storage) == ["index.json", "result.json", "squeezed.nc"]


def test_an_upload_that_fails_leaves_no_part_of_the_file(tmp_path):
    storage = LocalStorage(str(tmp_path / "root"))
    source = tmp_path / "file"
    source.write_bytes(b"abc")
    writer = FolderWriter(storage, "derived/1/run")
    writer.save("kept.nc", str(source))
    real_upload = storage.upload

    def upload(path, key):
        real_upload(path, key)
        raise OSError("connection reset")

    with mock.patch.object(storage, "upload", upload):
        with pytest.raises(OSError, match="connection reset"):
            writer.save("partial.nc", str(source))

    assert _stored(storage, "derived/1/run") == ["kept.nc"]
    assert writer.keys == ["derived/1/run/kept.nc"]


def test_the_data_file_is_read_under_its_own_name(storage):
    """A reader may tell the format by the name."""
    request = _request(storage)
    names = []
    real = inspection.get_topography_reader

    def reader(source, *args, **kwargs):
        names.append(os.path.basename(source.name))
        return real(source, *args, **kwargs)

    with mock.patch.object(inspection, "get_topography_reader", reader):
        handler.run(request, storage)

    assert names == ["10x10.txt"]


#
# The contract
#


def test_a_request_survives_json():
    request = schemas.ProcessingRequest(
        source="raw/a.txt", target=TARGET, parameters=_parameters(), task_id="t"
    )

    assert (
        schemas.ProcessingRequest.model_validate(json.loads(json.dumps(request.model_dump(mode="json"))))
        == request
    )


def test_a_request_of_another_version_is_refused():
    data = schemas.ProcessingRequest(
        source="raw/a.txt", target=TARGET, parameters=_parameters()
    ).model_dump(mode="json")
    data["version"] = schemas.REQUEST_VERSION + 1

    with pytest.raises(ValueError, match="version"):
        schemas.ProcessingRequest.model_validate(data)
    # Built directly as well, which is the other form `run` takes
    with pytest.raises(ValueError, match="version"):
        schemas.ProcessingRequest(
            source="raw/a.txt",
            target=TARGET,
            parameters=_parameters(),
            version=schemas.REQUEST_VERSION + 1,
        )


@pytest.mark.parametrize(
    "target", ["", "/derived/7", "derived/../7", "derived\\7", "derived/7/", "..", "."]
)
def test_a_request_writes_to_a_folder_only(target):
    with pytest.raises(ValueError, match="folder"):
        schemas.ProcessingRequest(
            source="raw/a.txt", target=target, parameters=_parameters()
        )


def test_the_digest_covers_every_parameter():
    params = _parameters()

    assert params.digest() == _parameters().digest()
    # As the database hands a value back, or JSON
    assert _parameters(size_x=1, steps=list(params.steps)).digest() == params.digest()
    # A number is no periodicity: refused, rather than hashed as one
    with pytest.raises(ValueError):
        _parameters(is_periodic=1)
    for change in (
        {"detrend_mode": "height"},
        {"name": "another"},
        {"steps": ("squeezed",)},
        {"step_options": {"thumbnail": {"size": 1}}},
        {"instrument_parameters": {"tip_radius": {"value": 1, "unit": "nm"}}},
    ):
        assert _parameters(**change).digest() != params.digest(), change


def _report(storage):
    request = _request(storage, steps=("squeezed", "thumbnail"))
    return request, handler.run(request, storage)


def _key_outside(report):
    report.result.derived["squeezed"]["files"][0]["key"] = "derived/8/run/squeezed.nc"


def _key_above(report):
    report.result.derived["squeezed"]["files"][0]["key"] = f"{TARGET}/../x/squeezed.nc"


def _name_of_the_run(report):
    report.result.derived["squeezed"]["files"][0]["filename"] = "index.json"


def _name_twice(report):
    report.result.derived["thumbnail"]["files"][0]["filename"] = "squeezed.nc"


def _unknown_field(report):
    report.result.fields["creator_id"] = 1


def _no_report_file(report):
    report.result.run_files = report.result.run_files[:1]


def _foreign_run_file(report):
    report.result.run_files[0]["filename"] = "squeezed2.nc"


def _files_and_error(report):
    report.result.derived["squeezed"]["error"] = "failed"


def _derived_of_a_failed_run(report):
    report.error = {"exception_class_path": "E", "message": "m", "traceback": "t"}


def _another_run(report):
    report.task_id = "another"


def _another_version(report):
    report.version = schemas.REPORT_VERSION + 1


def _step_version_too_long(report):
    """Longer than a step's record holds."""
    report.result.derived["squeezed"]["version"] = "1+" + "0" * 63


@pytest.mark.parametrize(
    "tamper",
    [
        _key_outside,
        _key_above,
        _name_of_the_run,
        _name_twice,
        _unknown_field,
        _no_report_file,
        _foreign_run_file,
        _files_and_error,
        _derived_of_a_failed_run,
        _another_run,
        _another_version,
        _step_version_too_long,
    ],
)
def test_a_report_that_no_run_writes_is_refused(storage, tamper):
    request, report = _report(storage)
    schemas.validate_report(report, request)

    tamper(report)

    with pytest.raises(ValueError):
        schemas.validate_report(report, request)


#
# Storage
#


@pytest.mark.parametrize(
    "name, cleaned",
    [
        ("squeezed.nc", "squeezed.nc"),
        ("dzi_files/0/0_0.jpg", "dzi_files/0/0_0.jpg"),
        ("mesh maps/a b.nc", "mesh_maps/a_b.nc"),
        ("a\\b.nc", "a/b.nc"),
        ("./a//b.nc", "a/b.nc"),
        ("höhe.nc", "höhe.nc"),
        ("a;b$.nc", "ab.nc"),
    ],
)
def test_clean_filename(name, cleaned):
    assert clean_filename(name) == cleaned


@pytest.mark.parametrize("name", ["", ".", "..", "../a.nc", "/a.nc", "a/../../b", "$/a"])
def test_clean_filename_keeps_a_file_in_its_folder(name):
    with pytest.raises(ValueError):
        clean_filename(name)


def test_local_storage_keeps_to_its_directory(tmp_path):
    storage = LocalStorage(str(tmp_path / "root"))
    source = tmp_path / "file"
    source.write_bytes(b"abc")

    assert storage.upload(str(source), "a/b/file") == 3
    storage.download("a/b/file", str(tmp_path / "copy"))
    assert (tmp_path / "copy").read_bytes() == b"abc"
    for key in ("../file", "a/../../file", ""):
        with pytest.raises(ValueError):
            storage.upload(str(source), key)
    with pytest.raises(FileNotFoundError):
        storage.download("a/b/none", str(tmp_path / "copy"))
    # A key that is not stored is skipped
    storage.delete(["a/b/file", "a/b/none"])
    assert not (tmp_path / "root" / "a" / "b" / "file").exists()


def test_local_storage_does_not_follow_links_out_of_its_directory(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "result.json").write_bytes(b"kept")
    (tmp_path / "root").mkdir()
    (tmp_path / "root" / "derived").symlink_to(outside)
    (tmp_path / "root" / "file").symlink_to(outside / "result.json")
    storage = LocalStorage(str(tmp_path / "root"))
    source = tmp_path / "file"
    source.write_bytes(b"abc")

    for key in ("derived/result.json", "derived/new.json", "file"):
        with pytest.raises(ValueError):
            storage.upload(str(source), key)
        with pytest.raises(ValueError):
            storage.delete([key])
    assert (outside / "result.json").read_bytes() == b"kept"
    assert not (outside / "new.json").exists()


def test_local_storage_may_be_reached_through_a_link(tmp_path):
    (tmp_path / "root").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "root")
    storage = LocalStorage(str(tmp_path / "link"))
    source = tmp_path / "file"
    source.write_bytes(b"abc")

    storage.upload(str(source), "a/file")
    assert (tmp_path / "root" / "a" / "file").read_bytes() == b"abc"


def test_a_writer_builds_the_keys_and_deletes_what_it_wrote(tmp_path):
    storage = LocalStorage(str(tmp_path / "root"))
    source = tmp_path / "file"
    source.write_bytes(b"abc")
    writer = FolderWriter(storage, "derived/1/run/")

    assert writer.save("mesh maps/a.nc", str(source)) == {
        "key": "derived/1/run/mesh_maps/a.nc",
        "size": 3,
    }
    with pytest.raises(ValueError, match="written before"):
        writer.save("mesh_maps/a.nc", str(source))
    writer.save("b.nc", str(source))
    writer.delete(["derived/1/run/b.nc"])
    assert writer.keys == ["derived/1/run/mesh_maps/a.nc"]
    writer.delete()
    assert writer.keys == []
    assert not (tmp_path / "root" / "derived" / "1" / "run" / "mesh_maps" / "a.nc").exists()


class _Client:
    """What `S3Storage` uses of a boto3 S3 client."""

    def __init__(self):
        self.objects = {}
        self.deletions = []

    def upload_file(self, path, bucket, key):
        with open(path, "rb") as fobj:
            self.objects[bucket, key] = fobj.read()

    def download_file(self, bucket, key, path):
        if (bucket, key) not in self.objects:
            error = Exception("An error occurred (404)")
            error.response = {"Error": {"Code": "404"}}
            raise error
        with open(path, "wb") as fobj:
            fobj.write(self.objects[bucket, key])

    def delete_objects(self, Bucket, Delete):
        self.deletions.append(len(Delete["Objects"]))
        for item in Delete["Objects"]:
            self.objects.pop((Bucket, item["Key"]), None)
        return {}


def test_s3_storage(tmp_path):
    client = _Client()
    storage = S3Storage("bucket", client=client, location="/media/")
    source = tmp_path / "file"
    source.write_bytes(b"abc")

    assert storage.upload(str(source), "derived/1/a.nc") == 3
    assert client.objects == {("bucket", "media/derived/1/a.nc"): b"abc"}
    storage.download("derived/1/a.nc", str(tmp_path / "copy"))
    assert (tmp_path / "copy").read_bytes() == b"abc"
    with pytest.raises(FileNotFoundError):
        storage.download("derived/1/none", str(tmp_path / "copy"))
    # In batches of what S3 deletes in one request
    storage.delete(["derived/1/a.nc"] + [f"derived/1/{i}" for i in range(1000)])
    assert client.objects == {}
    assert client.deletions == [1000, 1]


def test_a_run_through_s3_storage(tmp_path):
    client = _Client()
    storage = S3Storage("bucket", client=client)
    storage.upload(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "raw/10x10.txt")
    request = schemas.ProcessingRequest(
        source="raw/10x10.txt", target=TARGET, parameters=_parameters(steps=())
    )

    report = handler.run(request, storage)

    assert not report.failed
    assert sorted(key for _, key in client.objects) == [
        f"{TARGET}/index.json",
        f"{TARGET}/result.json",
        f"{TARGET}/squeezed.nc",
        "raw/10x10.txt",
    ]


#
# The squeezed datafile
#


def _squeezed(storage, filename, **values):
    request = _request(storage, filename, steps=("squeezed",), **values)
    report = handler.run(request, storage)
    assert not report.failed, report.error
    path = os.path.join(storage.root, *TARGET.split("/"), "squeezed.nc")
    with open(path, "rb") as fobj:
        magic = fobj.read(4)
    return magic, netcdf_file(path, mmap=False)


def test_the_layout_of_a_squeezed_line_scan_is_fixed(storage):
    """Frontends read this file in the browser: a NetCDF-3 file with the
    positions `x` and the `heights` along one dimension, as float64. A new
    version of the step may change the values, never the layout."""
    magic, data = _squeezed(storage, "line_scan_1.asc", size_y=None)

    # NetCDF-3: classic or 64-bit offset
    assert magic in (b"CDF\x01", b"CDF\x02")
    assert set(data.variables) == {"x", "heights"}
    x, heights = data.variables["x"], data.variables["heights"]
    assert x.dimensions == heights.dimensions and len(x.dimensions) == 1
    assert x.data.dtype == heights.data.dtype == ">f8"
    assert x.data.shape == heights.data.shape == (11,)
    assert x.unit == b"nm"


def test_the_layout_of_a_squeezed_map_is_fixed(storage):
    magic, data = _squeezed(storage, "10x10.txt")

    assert magic in (b"CDF\x01", b"CDF\x02")
    assert {"heights"} <= set(data.variables)
    heights = data.variables["heights"]
    assert heights.dimensions == ("x", "y")
    assert heights.data.dtype == ">f8"
    assert heights.data.shape == (10, 10)
    assert heights.unit == b"nm"
