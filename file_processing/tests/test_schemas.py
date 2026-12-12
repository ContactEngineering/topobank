"""The contract as pydantic models: what was written before is read unchanged,
and written back the same."""

import json
import os

import pytest

from topobank_file_processing import schemas

from fp_helpers import parameters as _parameters

#: JSON a run wrote before the contract became pydantic models
CONTRACT_DIR = os.path.join(os.path.dirname(__file__), "contract")


def _text(name):
    with open(os.path.join(CONTRACT_DIR, name)) as fobj:
        return fobj.read()


@pytest.mark.parametrize(
    "name, model",
    [
        ("request.json", schemas.ProcessingRequest),
        ("report.json", schemas.RunReport),
        ("report-failed.json", schemas.RunReport),
        ("index.json", schemas.DerivedIndex),
    ],
)
def test_what_was_written_before_is_read_and_written_unchanged(name, model):
    text = _text(name)

    read = model.model_validate_json(text)

    assert read.model_dump(mode="json") == json.loads(text)
    assert json.dumps(read.model_dump(mode="json"), indent=2, sort_keys=True) + (
        "\n"
    ) == text
    # From the dict JSON decodes to as well
    assert model.model_validate(json.loads(text)) == read


@pytest.mark.parametrize("name", ["report.json", "report-failed.json"])
def test_a_report_written_before_is_valid(name):
    schemas.validate_report(schemas.RunReport.model_validate_json(_text(name)))


def test_a_report_answers_the_request_written_before():
    request = schemas.ProcessingRequest.model_validate_json(_text("request.json"))
    report = schemas.RunReport.model_validate_json(_text("report.json"))

    schemas.validate_report(report, request)
    assert report.result.fields["measurement_date"] == "2014-12-15T13:33:51"
    assert isinstance(request.parameters.steps, tuple)


def test_the_digests_do_not_change():
    """Digests are stored: they must stay what they were before the contract
    became pydantic models."""
    params = _parameters()
    assert params.digest() == (
        "1e88821f8ae691edfa1eab0ce881cc742e45ec3973e4ddb6eff6ac8127e4bb2b"
    )
    request = schemas.ProcessingRequest.model_validate_json(_text("request.json"))
    assert request.parameters.digest() == (
        "d2f1fcd0e0091eef0678f5ba6d4d8754b56c1734810b71683c744fea90ab17f3"
    )


def test_a_measurement_date_is_written_as_iso_8601():
    import datetime

    date = datetime.datetime(2014, 12, 15, 13, 33, 51, tzinfo=datetime.timezone.utc)
    result = schemas.InspectionResult(
        fields={"measurement_date": date, "channel_names": [("Height", "nm")]}
    )

    assert result.model_dump(mode="json")["fields"] == {
        "measurement_date": "2014-12-15T13:33:51+00:00",
        "channel_names": [["Height", "nm"]],
    }


def test_the_exception_of_a_run_does_not_survive_json_nor_count():
    report = schemas.RunReport.model_validate_json(_text("report-failed.json"))
    same = schemas.RunReport.model_validate_json(_text("report-failed.json"))

    report.exception = RuntimeError("broken")

    assert isinstance(report.exception, RuntimeError)
    assert "exception" not in report.model_dump(mode="json")
    assert report == same


def _tampered(change):
    data = json.loads(_text("report.json"))
    change(data)
    return data


def _squeezed(data):
    return data["result"]["derived"]["squeezed"]["files"][0]


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda d: d.update(version=2), id="another version"),
        pytest.param(lambda d: d["result"].update(version=1), id="another result"),
        pytest.param(lambda d: d.update(target="../x"), id="no folder"),
        pytest.param(
            lambda d: _squeezed(d).update(key="derived/8/x/squeezed.nc"),
            id="key outside the folder",
        ),
        pytest.param(
            lambda d: _squeezed(d).update(filename="result.json"),
            id="a file of the run",
        ),
        pytest.param(lambda d: _squeezed(d).update(size=-1), id="negative size"),
        pytest.param(lambda d: _squeezed(d).update(size="1"), id="size as text"),
        pytest.param(
            lambda d: d["result"]["derived"]["squeezed"].update(error="failed"),
            id="files and an error",
        ),
        pytest.param(
            lambda d: d["result"]["derived"]["squeezed"].update(required="yes"),
            id="required as text",
        ),
        pytest.param(
            lambda d: d["result"]["derived"].update(
                {"Not A Step": d["result"]["derived"].pop("squeezed")}
            ),
            id="malformed step name",
        ),
        pytest.param(
            lambda d: d["result"]["fields"].update(creator_id=1), id="unknown field"
        ),
        pytest.param(
            lambda d: d["result"].update(run_files=d["result"]["run_files"][1:]),
            id="no index",
        ),
        pytest.param(
            lambda d: d.update(
                error={"exception_class_path": "E", "message": "m", "traceback": "t"}
            ),
            id="derived files of a failed run",
        ),
        pytest.param(
            lambda d: d.update(error={"message": "m"}), id="malformed error"
        ),
        pytest.param(lambda d: d.update(measurement="7"), id="measurement as text"),
    ],
)
def test_a_report_that_no_run_writes_cannot_be_read(change):
    with pytest.raises(ValueError):
        schemas.RunReport.model_validate(_tampered(change))


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d.update(version=2),
        lambda d: d["files"][0].update(step="Not A Step"),
        lambda d: d["files"][0].update(key="a\\b"),
        lambda d: d["steps"]["squeezed"].update(version=1),
    ],
)
def test_an_index_that_no_run_writes_cannot_be_read(change):
    data = json.loads(_text("index.json"))
    change(data)

    with pytest.raises(ValueError):
        schemas.DerivedIndex.model_validate(data)


def test_a_request_holds_only_what_it_knows():
    data = json.loads(_text("request.json"))
    data["parameters"]["colour"] = "red"

    with pytest.raises(ValueError, match="colour"):
        schemas.ProcessingRequest.model_validate(data)


def test_what_was_written_before_the_data_version_is_read():
    """By runners from before it was handed back: the version is unknown."""
    request = json.loads(_text("request.json"))
    del request["data_version"]
    report = json.loads(_text("report.json"))
    del report["result"]["data_version"]

    assert schemas.ProcessingRequest.model_validate(request).data_version is None
    assert schemas.RunReport.model_validate(report).result.data_version is None


@pytest.mark.parametrize("report", [None, 7, "result.json", ["a"]])
def test_a_malformed_report_checked_against_a_request_raises_value_error(report):
    request = schemas.ProcessingRequest.model_validate_json(_text("request.json"))

    with pytest.raises(ValueError):
        schemas.validate_report(report, request)


def test_a_result_flag_as_text_is_refused():
    data = json.loads(_text("report.json"))
    data["result"]["complete"] = "false"

    with pytest.raises(ValueError, match="complete"):
        schemas.RunReport.model_validate(data)


def _without_version(name, where):
    data = json.loads(_text(name))
    del where(data)["version"]
    return data


@pytest.mark.parametrize(
    "model, name, where",
    [
        pytest.param(schemas.ProcessingRequest, "request.json", lambda d: d, id="request"),
        pytest.param(schemas.RunReport, "report.json", lambda d: d, id="report"),
        pytest.param(
            schemas.RunReport, "report.json", lambda d: d["result"], id="result"
        ),
        pytest.param(schemas.DerivedIndex, "index.json", lambda d: d, id="index"),
    ],
)
def test_what_is_read_must_say_its_version(model, name, where):
    data = _without_version(name, where)

    with pytest.raises(ValueError, match="version"):
        model.model_validate(data)
    with pytest.raises(ValueError, match="version"):
        model.model_validate_json(json.dumps(data))


def test_what_is_built_in_python_is_of_the_current_version():
    assert schemas.InspectionResult().version == schemas.RESULT_VERSION
    assert schemas.RunReport(target="t", task_id="x", measurement=1).version == (
        schemas.REPORT_VERSION
    )


#
# Reading arguments
#


def test_reading_arguments_map_the_parameters_onto_read_measurement():
    params = _parameters(
        data_source=2,
        size_x=3.0,
        size_y=4.0,
        unit="µm",
        height_scale=0.5,
        is_periodic=True,
        fill_undefined_data_mode="harmonic",
        detrend_mode="curvature",
        instrument_name="AFM",
        instrument_parameters={"tip_radius": {"value": 10, "unit": "nm"}},
    )
    assert params.reading_arguments() == dict(
        channel_index=2,
        physical_sizes=(3.0, 4.0),
        unit="µm",
        height_scale_factor=0.5,
        periodic=True,
        instrument={
            "name": "AFM",
            "parameters": {"tip_radius": {"value": 10, "unit": "nm"}},
        },
        fill_undefined_data_mode="harmonic",
        detrend_mode="curvature",
    )


def test_reading_arguments_of_a_line_scan_without_sizes_and_filters():
    params = _parameters(
        size_x=None, size_y=None, height_scale=0.0, fill_undefined_data_mode="harmonic"
    )
    arguments = params.reading_arguments(apply_filters=False, with_instrument_info=False)
    assert arguments["physical_sizes"] is None
    # A height scale of zero has always been read as not set
    assert arguments["height_scale_factor"] is None
    assert arguments["instrument"] is None
    assert arguments["fill_undefined_data_mode"] is None
    assert arguments["detrend_mode"] is None
    assert _parameters(size_y=None).reading_arguments()["physical_sizes"] == (1.0,)


def test_reading_arguments_do_not_fill_is_none():
    assert _parameters().reading_arguments()["fill_undefined_data_mode"] is None


def test_measurement_ref_reading_arguments_follow_with_instrument_info():
    ref = schemas.MeasurementRef(
        id="1",
        ref="s3://bucket/file",
        name="m",
        datafile_format=None,
        with_instrument_info=False,
        parameters=_parameters(),
    )
    assert ref.reading_arguments()["instrument"] is None
