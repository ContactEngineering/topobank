"""`inspect_datafile`: the compute half of processing a measurement.

It reads a data file and writes the derived files through a writer, without a
database and without Django. What it returns survives JSON, since the half that
records it (`Topography.apply_inspection`, in topobank) may run in another
process.
"""

import io
import json
import os
import subprocess
import sys
from unittest import mock

import pytest

from topobank_file_processing import inspection, kinds, schemas, steps

from fp_helpers import FIXTURE_DATA_DIR, LocalWriter
from fp_helpers import parameters as _parameters


def _files(result, step):
    """The names of the files `step` wrote, as an inspection `result` holds them."""
    return [item["filename"] for item in result.derived[step]["files"]]


def _thumbnail(result):
    (item,) = result.derived["thumbnail"]["files"]
    return item


def test_inspection_reads_through_the_adapter_of_the_kind(tmp_path):
    """An adapter decides how its kind is read; the steps get what it read."""
    adapter_class = type(kinds.get_adapter("topography-map"))
    real_read = adapter_class.read
    reads = []

    def read(self, reader, params, **kwargs):
        data = real_read(self, reader, params, **kwargs)
        reads.append(data)
        return data

    writer = LocalWriter(str(tmp_path))
    with mock.patch.object(adapter_class, "read", read):
        with open(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "rb") as source:
            result = inspection.inspect_datafile(source, _parameters(), writer)

    assert len(reads) == 1
    assert result.complete


class _SpectrumChannel:
    """A channel that holds no heights: zero-dimensional, with data in a unit
    of its own."""

    name = "spectrum"
    index = 0
    dim = 0
    unit = ("eV", "counts")
    physical_sizes = None
    height_scale_factor = None
    info = {}


class _SpectrumReader:
    channels = [_SpectrumChannel()]
    default_channel = channels[0]

    def format(self):
        return "test-spectrum"


def test_a_registered_adapter_decides_which_channels_are_imported(tmp_path):
    """A kind for another modality is asked before the checks that only heights
    pass; the height-specific fields are left alone for it."""
    read = []

    @kinds.register_adapter
    class Spectrum(kinds.MeasurementAdapter):
        class Meta:
            name = "test-spectrum"

        @classmethod
        def claims_channel(cls, channel):
            return channel.dim == 0

        def read(self, reader, params, apply_filters=True, with_instrument_info=True):
            read.append(params.kind)
            return object()

    try:
        writer = LocalWriter(str(tmp_path))
        with mock.patch.object(
            inspection, "get_topography_reader", return_value=_SpectrumReader()
        ):
            result = inspection.inspect_datafile(
                io.BytesIO(b""), _parameters(steps=()), writer
            )
    finally:
        kinds.unregister_adapter("test-spectrum")

    assert result.fields["kind"] == "test-spectrum"
    assert read == ["test-spectrum"]
    for name in ("unit", "unit_editable", "height_scale", "detrend_parameters"):
        assert name not in result.fields


def test_a_channel_no_adapter_claims_is_reported_as_before(tmp_path):
    writer = LocalWriter(str(tmp_path))
    with mock.patch.object(
        inspection, "get_topography_reader", return_value=_SpectrumReader()
    ):
        with pytest.raises(NotImplementedError, match="not height"):
            inspection.inspect_datafile(io.BytesIO(b""), _parameters(), writer)


def test_inspection_needs_no_database(tmp_path):
    """No `django_db` mark: any query would fail the test."""
    writer = LocalWriter(str(tmp_path))
    with open(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "rb") as source:
        result = inspection.inspect_datafile(source, _parameters(), writer)

    assert result.fields["resolution_x"] == 10
    assert result.fields["resolution_y"] == 10
    assert result.fields["kind"] == "topography-map"
    assert result.complete
    assert _files(result, "thumbnail") == ["thumbnail.jpeg"]
    assert _files(result, "squeezed") == ["squeezed.nc"]
    assert "dzi.json" in _files(result, "deepzoom")
    # The JPEG images only: the heights are the pyramid step's
    assert "pyramid.ozx" not in _files(result, "deepzoom")
    assert {name: entry["version"] for name, entry in result.derived.items()} == {
        "deepzoom": "2",
        "squeezed": steps.SqueezedStep.version,
        "thumbnail": "2",
    }
    for key in result.written_keys():
        assert os.path.getsize(os.path.join(str(tmp_path), key)) > 0


def test_only_the_squeezed_datafile_is_written_by_default(tmp_path):
    """Which images a measurement gets is for the deployment to say."""
    assert schemas.InspectionParameters.model_fields["steps"].default == (
        "squeezed",
    )
    writer = LocalWriter(str(tmp_path))
    with open(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "rb") as source:
        result = inspection.inspect_datafile(
            source, _parameters(steps=("squeezed",)), writer
        )

    assert list(result.derived) == ["squeezed"]
    assert writer.keys == ["squeezed.nc"]


def test_the_pyramid_step_writes_the_heights_in_one_file(tmp_path):
    pytest.importorskip("zarr")
    writer = LocalWriter(str(tmp_path))
    with open(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "rb") as source:
        result = inspection.inspect_datafile(
            source, _parameters(steps=("pyramid",)), writer
        )

    # The squeezed datafile is written whatever is listed
    assert sorted(result.derived) == ["pyramid", "squeezed"]
    assert _files(result, "pyramid") == ["pyramid.ozx"]
    assert result.derived["pyramid"]["version"] == "2"
    with open(os.path.join(str(tmp_path), "pyramid.ozx"), "rb") as fobj:
        assert fobj.read(2) == b"PK"  # a ZIP


def test_the_metadata_step_keeps_the_header_of_the_file(tmp_path):
    writer = LocalWriter(str(tmp_path))
    with open(os.path.join(FIXTURE_DATA_DIR, "example3.di"), "rb") as source:
        result = inspection.inspect_datafile(
            source, _parameters(steps=("metadata",)), writer
        )

    assert _files(result, "metadata") == ["metadata.json"]
    with open(os.path.join(str(tmp_path), "metadata.json"), encoding="utf-8") as fobj:
        metadata = json.load(fobj)
    # The header as the reader reports it, nested
    assert isinstance(metadata, dict) and len(metadata) > 0
    assert all(isinstance(key, str) for key in metadata)


def test_the_metadata_step_writes_nothing_for_a_file_without_a_header(tmp_path):
    writer = LocalWriter(str(tmp_path))
    with open(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "rb") as source:
        result = inspection.inspect_datafile(
            source, _parameters(steps=("metadata",)), writer
        )

    assert "metadata.json" not in writer.keys
    assert _files(result, "metadata") == []


def test_the_pyramid_step_names_the_extra_it_needs():
    """Without zarr, listing the step fails before any file is read."""
    step = steps.BUILTIN_STEPS["pyramid"]
    steps._resolved.pop("pyramid", None)
    with mock.patch.dict(sys.modules, {"zarr": None}):
        with pytest.raises(ImportError, match=r"topobank-file-processing\[pyramid\]"):
            steps.resolve_steps(["pyramid"])
    assert "pyramid" not in steps._resolved
    assert step.applies_to(kinds.get_adapter("topography-map"))
    assert not step.applies_to(kinds.get_adapter("uniform-line-scan"))


@pytest.mark.parametrize(
    "filename", ["index.json", "result.json", "result$.json", "./index&.json"]
)
def test_a_step_may_not_write_a_file_of_the_run(tmp_path, filename):
    """`index.json` and `result.json` are the run's own, also under a name
    that only becomes one of them as a storage key."""

    class Greedy:
        name = "greedy"
        version = "1"

        def owns(self, filename):
            return True

        def write(self, data, adapter, params, options, save):
            save(filename, __file__)

    with pytest.raises(ValueError, match="a file of the run"):
        inspection.run_step(
            Greedy(), None, None, _parameters(), LocalWriter(str(tmp_path))
        )


def test_a_line_scan_has_no_deep_zoom_images(tmp_path):
    writer = LocalWriter(str(tmp_path))
    with open(os.path.join(FIXTURE_DATA_DIR, "line_scan_1.asc"), "rb") as source:
        result = inspection.inspect_datafile(
            source, _parameters(filename="line_scan_1.asc", size_y=None), writer
        )

    assert "deepzoom" not in result.derived
    assert result.fields["resolution_y"] is None
    # The fixture's positions are given explicitly
    assert result.fields["kind"] == "nonuniform-line-scan"


def test_incomplete_metadata_writes_no_derived_files(tmp_path):
    writer = LocalWriter(str(tmp_path))
    with open(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "rb") as source:
        result = inspection.inspect_datafile(
            source, _parameters(size_x=None, size_y=None), writer
        )

    assert result.derived == {}
    assert writer.keys == []
    assert result.fields["size_editable"] is True


def test_a_failed_inspection_carries_what_it_found(tmp_path):
    writer = LocalWriter(str(tmp_path))
    result = schemas.InspectionResult()
    with mock.patch.object(
        inspection, "undefined_data_fraction", side_effect=RuntimeError("broken")
    ):
        with open(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "rb") as source:
            with pytest.raises(RuntimeError, match="broken"):
                inspection.inspect_datafile(
                    source, _parameters(), writer, result=result
                )

    assert result.fields["resolution_x"] == 10


def test_the_deep_zoom_images_share_one_folder(tmp_path):
    """The descriptor and its tiles keep their relative layout in storage."""
    writer = LocalWriter(str(tmp_path))
    with open(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "rb") as source:
        result = inspection.inspect_datafile(source, _parameters(), writer)

    for item in result.derived["deepzoom"]["files"]:
        assert item["key"] == item["filename"]


def test_parameters_survive_json():
    params = _parameters(visualization_detrend_mode="height")

    restored = schemas.InspectionParameters.model_validate(
        json.loads(json.dumps(params.model_dump(mode="json")))
    )

    assert restored == params


def test_the_package_imports_neither_django_nor_topobank():
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    loaded = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, topobank_file_processing.inspection; "
            "print(sorted(m for m in ('celery', 'django', 'topobank') "
            "if m in sys.modules))",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert loaded.stdout.strip() == "[]"


def test_a_first_inspection_reads_with_the_instrument_of_the_file(tmp_path):
    """The tip radius the file gives determines the reliability cutoff."""
    writer = LocalWriter(str(tmp_path))
    params = _parameters(
        filename="dektak-1.csv", data_source=None, size_x=None, size_y=None,
        unit=None,
    )
    with open(os.path.join(FIXTURE_DATA_DIR, "dektak-1.csv"), "rb") as source:
        result = inspection.inspect_datafile(source, params, writer)

    assert result.fields["instrument_type"] == "contact-based"
    assert result.fields["short_reliability_cutoff"] is not None


def test_a_stream_that_was_read_already_is_read_from_the_start(tmp_path):
    writer = LocalWriter(str(tmp_path))
    with open(os.path.join(FIXTURE_DATA_DIR, "10x10.txt"), "rb") as source:
        source.read()
        result = inspection.inspect_datafile(source, _parameters(), writer)

    assert result.fields["resolution_x"] == 10


class _Spy:
    """A step that keeps the data it is handed."""

    name = "spy"
    version = "1"
    required = False
    seen = []

    def applies_to(self, adapter):
        return True

    def owns(self, filename):
        return False

    def write(self, data, adapter, params, options, save):
        type(self).seen.append(data)


def _inspect_example(tmp_path, monkeypatch=None, evaluate=True, **values):
    writer = LocalWriter(str(tmp_path))
    if not evaluate:
        # The steps are handed the data as read: a pipeline
        monkeypatch.setattr(
            kinds.SurfaceTopographyAdapter, "evaluated", lambda self, data: data
        )
    with open(os.path.join(FIXTURE_DATA_DIR, "example.opd"), "rb") as source:
        return inspection.inspect_datafile(source, _parameters(**values), writer)


def test_the_steps_share_the_evaluated_heights(tmp_path):
    """
    As read, the measurement is a pipeline that applies its filters anew, on a
    copy of the heights, whenever they are asked for. The steps are handed one
    object that owns the filtered heights instead.
    """
    _Spy.seen.clear()
    _inspect_example(
        tmp_path,
        detrend_mode="height",
        steps=("squeezed", "test_inspection._Spy"),
    )
    (first,) = _Spy.seen
    # It owns its heights: asking for them twice yields the same array
    assert first.heights() is first.heights()
    assert not hasattr(first, "parent_topography")
    # With the filters applied: no tilt is left
    assert abs(first.rms_gradient() - first.detrend("height").rms_gradient()) < 1e-12 * (
        first.rms_gradient()
    )


@pytest.mark.parametrize("detrend_mode", ["center", "height", "curvature", "scan-line-x"])
def test_the_evaluated_heights_write_the_same_files(tmp_path, monkeypatch, detrend_mode):
    """Squeezed datafile and thumbnail are, byte for byte, what the pipeline
    wrote."""
    evaluated = tmp_path / "evaluated"
    pipeline = tmp_path / "pipeline"
    values = dict(detrend_mode=detrend_mode, steps=("squeezed", "thumbnail"))
    a = _inspect_example(str(evaluated), **values)
    b = _inspect_example(str(pipeline), monkeypatch, evaluate=False, **values)
    assert a.fields == b.fields
    for name in ("squeezed.nc", "thumbnail.jpeg"):
        assert (evaluated / name).read_bytes() == (pipeline / name).read_bytes()


def _pyramid_detrend(tmp_path, **values):
    zarr = pytest.importorskip("zarr")
    _inspect_example(tmp_path, steps=("pyramid",), **values)
    with zarr.storage.ZipStore(os.path.join(str(tmp_path), "pyramid.ozx"), mode="r") as store:
        return zarr.open_group(store, mode="r").attrs["zoomdata"].get("detrend")


@pytest.mark.parametrize(
    "detrend_mode,visualization_detrend_mode,recorded",
    [
        ("center", None, "center"),
        ("height", None, "height"),
        ("curvature", None, "curvature"),
        # Aligned scan lines, then centered
        ("scan-line-x", None, "center"),
        # The pyramid shows the map as its visualization detrends it
        ("center", "height", "height"),
        ("curvature", "height", "curvature"),
    ],
)
def test_the_pyramid_records_how_the_heights_were_detrended(
    tmp_path, detrend_mode, visualization_detrend_mode, recorded
):
    """The data the step is handed does not tell, so the step does."""
    assert (
        _pyramid_detrend(
            tmp_path,
            detrend_mode=detrend_mode,
            visualization_detrend_mode=visualization_detrend_mode,
        )
        == recorded
    )
