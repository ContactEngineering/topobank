"""
Tests for the data history of a measurement: whether its data is a raw
measurement or has been post-processed (GH 998)
"""

import json
import os
import tempfile
import zipfile

import pytest
from django.core.exceptions import ValidationError

from topobank.manager.container_schema import DatafileMeta, TopographyMeta
from topobank.manager.export_zip import export_container_zip
from topobank.manager.import_zip import container_data_history, import_container_zip
from topobank.manager.models import Topography
from topobank.testing.factories import Topography1DFactory, UserFactory


def _all_fields_but(name):
    return [f.name for f in Topography._meta.get_fields() if f.name != name]


@pytest.mark.django_db
def test_data_history_is_unknown_by_default():
    topo = Topography1DFactory()
    topo.refresh_from_db()
    assert topo.data_history is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "value",
    [
        Topography.DATA_HISTORY_RAW,
        Topography.DATA_HISTORY_INSTRUMENT_PROCESSED,
        Topography.DATA_HISTORY_MANUALLY_PROCESSED,
    ],
)
def test_data_history_choices(value):
    topo = Topography1DFactory()
    topo.data_history = value
    topo.full_clean(exclude=_all_fields_but("data_history"))
    topo.save()
    topo.refresh_from_db()
    assert topo.data_history == value


@pytest.mark.django_db
def test_data_history_rejects_unknown_value():
    topo = Topography1DFactory()
    topo.data_history = "cooked"
    with pytest.raises(ValidationError) as excinfo:
        topo.full_clean(exclude=_all_fields_but("data_history"))
    assert "data_history" in excinfo.value.message_dict


@pytest.mark.django_db
def test_changing_data_history_does_not_change_the_data():
    """The data history is information about the data, not a parameter it is
    computed from: setting it is not a new version of the data."""
    topo = Topography1DFactory()
    topo.refresh_from_db()
    data_version = topo.data_version
    topo.data_history = Topography.DATA_HISTORY_MANUALLY_PROCESSED
    topo.save()
    topo.refresh_from_db()
    assert topo.data_version == data_version


@pytest.mark.django_db
@pytest.mark.parametrize(
    "value", [None, Topography.DATA_HISTORY_INSTRUMENT_PROCESSED]
)
def test_data_history_container_roundtrip(value):
    topo = Topography1DFactory(data_history=value)

    outfile = tempfile.NamedTemporaryFile(mode="wb", delete=False)
    export_container_zip(outfile, [topo.surface])
    outfile.close()

    try:
        with zipfile.ZipFile(outfile.name, mode="r") as zf:
            meta = json.load(zf.open("index.json"))
            (topo_meta,) = meta["surfaces"][0]["topographies"]
            if value is None:
                # Unknown is not written (`exclude_none`)
                assert "data_history" not in topo_meta
            else:
                assert topo_meta["data_history"] == value
            (surface,) = import_container_zip(zf, UserFactory())
    finally:
        os.remove(outfile.name)

    (imported,) = surface.topography_set.all()
    assert imported.data_history == value


def _topography_meta(**kwargs):
    return TopographyMeta(
        name="example.txt",
        datafile=DatafileMeta(original="example.txt"),
        size=[1.0],
        **kwargs,
    )


def test_container_data_history_of_old_container_is_unknown():
    assert container_data_history(_topography_meta()) is None


def test_container_data_history_unknown_value_is_dropped():
    assert container_data_history(_topography_meta(data_history="cooked")) is None


def test_container_data_history_known_value():
    meta = _topography_meta(data_history=Topography.DATA_HISTORY_RAW)
    assert container_data_history(meta) == Topography.DATA_HISTORY_RAW
