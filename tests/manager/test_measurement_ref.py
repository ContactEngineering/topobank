"""A measurement reference lets a reader without database access read a
measurement as topobank does: the raw data file with the user's parameters."""

import io

import numpy as np
import pydantic
import pytest
from SurfaceTopography import open_topography
from topobank_file_processing.schemas import MeasurementRef

from topobank.manager.models import Topography
from topobank.testing.factories import Topography1DFactory, Topography2DFactory

from .test_confirm_and_dispatch import _unprocessed_measurement, broker  # noqa: F401


def _contents(topo):
    """The data file as a runner gets it: a stream of its bytes."""
    field = topo.datafile.file
    with field.storage.open(field.name, "rb") as file:
        return io.BytesIO(file.read())


def _read(ref, file):
    """Read the measurement `ref` describes the way a runner does: from the
    reference alone, after a trip through JSON."""
    return MeasurementRef.model_validate_json(ref.model_dump_json()).read(file)


@pytest.mark.django_db
def test_the_reference_names_the_data_file_and_the_parameters():
    topo = Topography2DFactory()

    ref = topo.measurement_ref()

    assert ref.id == str(topo.pk)
    assert ref.ref == topo.datafile.url
    assert ref.name == topo.name
    assert ref.datafile_format == topo.datafile_format
    assert ref.with_instrument_info is True
    assert ref.parameters == topo.inspection_parameters(
        filename=topo.datafile.filename
    )
    # As a runner is handed it
    data = ref.model_dump(mode="json")
    assert data["parameters"] == ref.parameters.model_dump(mode="json")
    assert MeasurementRef.model_validate(data) == ref


@pytest.mark.django_db
def test_the_caller_chooses_the_label_and_the_location():
    topo = Topography2DFactory()

    ref = topo.measurement_ref(id=topo.surface.pk, ref="s3://bucket/raw/10x10.txt")

    assert ref.id == str(topo.surface.pk)
    assert ref.ref == "s3://bucket/raw/10x10.txt"


@pytest.mark.django_db
def test_a_reader_of_the_reference_sees_the_edited_measurement():
    topo = Topography2DFactory()
    # The user edits the measurement after its upload; the squeezed datafile is
    # out of date until it is processed again
    Topography.objects.filter(pk=topo.pk).update(
        detrend_mode="curvature",
        height_scale=2.5,
        fill_undefined_data_mode="harmonic",
    )
    topo = Topography.objects.get(pk=topo.pk)

    from_ref = _read(topo.measurement_ref(), _contents(topo))
    expected = topo.read(allow_squeezed=False)
    # The file has no size; the reader needs one
    raw = open_topography(_contents(topo)).topography(
        physical_sizes=expected.physical_sizes
    )

    np.testing.assert_allclose(from_ref.heights(), expected.heights())
    assert from_ref.physical_sizes == expected.physical_sizes
    assert from_ref.unit == expected.unit
    # Not what the file holds
    assert not np.allclose(from_ref.heights(), raw.heights())


@pytest.mark.django_db
def test_an_unprocessed_measurement_is_read_with_the_instrument_data_of_its_file():
    topo = Topography1DFactory(filename="dektak-1.csv")
    Topography.objects.filter(pk=topo.pk).update(
        data_source=None,
        instrument_name="",
        instrument_type=Topography.INSTRUMENT_TYPE_UNDEFINED,
        instrument_parameters={},
    )
    topo = Topography.objects.get(pk=topo.pk)

    ref = topo.measurement_ref()
    from_ref = _read(ref, _contents(topo))

    assert ref.with_instrument_info is False
    assert from_ref.short_reliability_cutoff() is not None
    assert (
        from_ref.short_reliability_cutoff()
        == topo.read(allow_squeezed=False).short_reliability_cutoff()
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("broker")
def test_a_measurement_whose_upload_has_not_arrived_has_no_reference():
    topo = _unprocessed_measurement(uploaded=False)

    with pytest.raises(ValueError, match="no data file"):
        topo.measurement_ref()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("broker")
def test_an_upload_that_arrived_unconfirmed_is_confirmed_for_its_reference():
    """Before its notification: confirmed, as `read` would, without waiting for
    the processing that starts."""
    topo = _unprocessed_measurement()

    ref = topo.measurement_ref(ref="s3://bucket/raw")

    assert ref.ref == "s3://bucket/raw"
    assert Topography.objects.get(pk=topo.pk).datafile.confirmed_at is not None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [
        {"ref": None},
        {"with_instrument_info": "sometimes"},
        {"unknown": 1},
        {"parameters": {"size_x": 1.0}},
    ],
    ids=["no location", "not a flag", "unknown field", "not parameters"],
)
def test_what_is_not_a_reference_is_refused_by_its_reader(change):
    data = Topography2DFactory().measurement_ref().model_dump(mode="json")
    data.update(change)

    with pytest.raises(pydantic.ValidationError):
        MeasurementRef.model_validate(data)


def test_the_reference_has_a_json_schema():
    schema = MeasurementRef.model_json_schema()

    assert set(schema["required"]) == {
        "id",
        "ref",
        "name",
        "datafile_format",
        "with_instrument_info",
        "parameters",
    }
    assert schema["additionalProperties"] is False
