"""How a measurement's data was processed, as its data file says (GH 998):
`Topography.detected_data_history` and `Topography.data_processing_steps`,
which every inspection determines, and the user's `data_history`, which takes
the detected history where the user has not chosen one.

SurfaceTopography's readers report it as `channel.info["processing"]`; here
the readers are wrapped to report what a test needs.
"""

import contextlib
import json
import os
import tempfile
import zipfile
from unittest import mock

import pytest
from SurfaceTopography.IO import ReaderBase
from topobank_file_processing import inspection
from topobank_file_processing.data_history import DATA_HISTORIES

from topobank.manager.container_schema import DatafileMeta, TopographyMeta
from topobank.manager.export_zip import export_container_zip
from topobank.manager.import_zip import container_processing, import_container_zip
from topobank.manager.models import Topography, post_refresh_cache
from topobank.testing.factories import (
    Topography1DFactory,
    Topography2DFactory,
    UserFactory,
)

_ABSENT = object()

STEPS = [
    {
        "name": "plane fit",
        "applied_by": "software",
        "software": "Gwyddion",
        "parameters": {"order": 1},
    },
    {"name": "line leveling", "applied_by": "instrument"},
]


class _Channel:
    """A channel of a reader, with `processing` in its info."""

    def __init__(self, channel, processing):
        self._channel = channel
        self._processing = processing

    def __getattr__(self, name):
        return getattr(self._channel, name)

    @property
    def info(self):
        info = dict(self._channel.info)
        info.pop("processing", None)
        if self._processing is not _ABSENT:
            info["processing"] = self._processing
        return info


class _Reader:
    def __init__(self, reader, processing):
        self._reader = reader
        self.channels = [_Channel(c, processing) for c in reader.channels]
        self.default_channel = self.channels[reader.default_channel.index]

    def __getattr__(self, name):
        return getattr(self._reader, name)


# A reader to SurfaceTopography's `read_topography`, not a file to open
ReaderBase.register(_Reader)


@contextlib.contextmanager
def _file_says(processing):
    """The data files read say `processing` (`_ABSENT`: nothing)."""
    real = inspection.get_topography_reader

    def reader(*args, **kwargs):
        return _Reader(real(*args, **kwargs), processing)

    with mock.patch.object(inspection, "get_topography_reader", reader):
        yield


def _inspect(topo):
    topo = Topography.objects.get(pk=topo.pk)
    topo.refresh_cache()
    return Topography.objects.get(pk=topo.pk)


def test_the_histories_are_those_of_the_model():
    assert DATA_HISTORIES == tuple(
        value for value, _ in Topography.DATA_HISTORY_CHOICES
    )


@pytest.mark.django_db
def test_detected_processing_is_stored_and_taken_as_data_history():
    topo = Topography1DFactory()
    with _file_says({"history": "manually-processed", "steps": STEPS}):
        topo = _inspect(topo)
    assert topo.detected_data_history == Topography.DATA_HISTORY_MANUALLY_PROCESSED
    assert topo.data_processing_steps == STEPS
    assert topo.data_history == Topography.DATA_HISTORY_MANUALLY_PROCESSED


@pytest.mark.django_db
def test_detected_history_does_not_replace_the_users_choice():
    topo = Topography1DFactory()
    Topography.objects.filter(pk=topo.pk).update(
        data_history=Topography.DATA_HISTORY_RAW
    )
    with _file_says({"history": "instrument-processed", "steps": []}):
        topo = _inspect(topo)
    assert topo.detected_data_history == Topography.DATA_HISTORY_INSTRUMENT_PROCESSED
    assert topo.data_processing_steps == []
    assert topo.data_history == Topography.DATA_HISTORY_RAW


@pytest.mark.django_db
def test_a_choice_made_while_processing_stands():
    """The user's choice is read from the row as it is when recording, not from
    the instance that was loaded before."""
    topo = Topography.objects.get(pk=Topography1DFactory().pk)
    Topography.objects.filter(pk=topo.pk).update(
        data_history=Topography.DATA_HISTORY_RAW
    )
    assert topo.data_history is None
    with _file_says({"history": "manually-processed"}):
        topo.refresh_cache()
    topo = Topography.objects.get(pk=topo.pk)
    assert topo.data_history == Topography.DATA_HISTORY_RAW
    assert topo.detected_data_history == Topography.DATA_HISTORY_MANUALLY_PROCESSED


@pytest.mark.django_db
def test_a_measurement_inspected_before_gets_the_detected_history():
    """Detection on re-inspection: a measurement uploaded before it existed."""
    topo = Topography1DFactory()
    topo = _inspect(topo)
    assert topo.data_history is None
    assert topo.detected_data_history is None
    assert topo.data_processing_steps is None
    with _file_says({"history": "raw", "steps": []}):
        topo = _inspect(topo)
    assert topo.data_history == Topography.DATA_HISTORY_RAW


@pytest.mark.django_db
def test_reinspection_refreshes_and_clears_the_detected_fields():
    topo = Topography1DFactory()
    with _file_says({"history": "manually-processed", "steps": STEPS}):
        topo = _inspect(topo)
    with _file_says({"history": "instrument-processed", "steps": STEPS[1:]}):
        topo = _inspect(topo)
    assert topo.detected_data_history == Topography.DATA_HISTORY_INSTRUMENT_PROCESSED
    assert topo.data_processing_steps == STEPS[1:]
    # Was taken from the first inspection, and is the user's now
    assert topo.data_history == Topography.DATA_HISTORY_MANUALLY_PROCESSED
    with _file_says(_ABSENT):
        topo = _inspect(topo)
    assert topo.detected_data_history is None
    assert topo.data_processing_steps is None
    assert topo.data_history == Topography.DATA_HISTORY_MANUALLY_PROCESSED


@pytest.mark.django_db
@pytest.mark.parametrize(
    "processing",
    [
        "raw",
        ["raw"],
        {"history": "cooked", "steps": "plane fit"},
        {"history": 3, "steps": [None, 1, {"applied_by": "software"}]},
    ],
)
def test_malformed_processing_is_nothing_detected(processing):
    topo = Topography1DFactory()
    with _file_says(processing):
        topo = _inspect(topo)
    assert topo.detected_data_history is None
    assert topo.data_processing_steps in (None, [])
    assert topo.data_history is None


@pytest.mark.django_db
def test_malformed_steps_are_cleaned():
    topo = Topography1DFactory()
    steps = [
        {
            "name": "filter",
            "applied_by": "the cat",
            "software": 7,
            "parameters": {"cutoff": float("nan"), "order": 2, 3: "x"},
            "unknown": "dropped",
        },
        "not a step",
    ]
    with _file_says({"history": "instrument-processed", "steps": steps}):
        topo = _inspect(topo)
    # A number that is not finite is kept as None, which JSON holds
    assert topo.data_processing_steps == [
        {"name": "filter", "parameters": {"cutoff": None, "order": 2}}
    ]


@pytest.mark.django_db
def test_detected_processing_does_not_change_the_data():
    """Neither a detected history nor other steps found by a later inspection
    are a new version of the data, nor are they announced as a change of it
    (which would outdate the analyses)."""
    topo = Topography1DFactory()
    topo = _inspect(topo)
    data_version = topo.data_version
    announced = []

    def receiver(sender, instance, **kwargs):
        announced.append(instance.pk)

    post_refresh_cache.connect(receiver, sender=Topography)
    try:
        with _file_says({"history": "raw", "steps": STEPS}):
            topo = _inspect(topo)
        with _file_says({"history": "manually-processed", "steps": STEPS[:1]}):
            topo = _inspect(topo)
    finally:
        post_refresh_cache.disconnect(receiver, sender=Topography)
    assert announced == []
    assert topo.data_version == data_version
    assert not topo.data_changed


@pytest.mark.django_db
def test_detected_processing_container_roundtrip():
    topo = Topography1DFactory()
    Topography.objects.filter(pk=topo.pk).update(
        detected_data_history=Topography.DATA_HISTORY_INSTRUMENT_PROCESSED,
        data_processing_steps=STEPS,
    )
    topo = Topography.objects.get(pk=topo.pk)
    assert topo.to_dict()["data_processing_steps"] == STEPS

    outfile = tempfile.NamedTemporaryFile(mode="wb", delete=False)
    export_container_zip(outfile, [topo.surface])
    outfile.close()
    try:
        with zipfile.ZipFile(outfile.name, mode="r") as zf:
            meta = json.load(zf.open("index.json"))
            (topo_meta,) = meta["surfaces"][0]["topographies"]
            assert topo_meta["detected_data_history"] == "instrument-processed"
            assert topo_meta["data_processing_steps"] == STEPS
            with mock.patch.object(Topography, "refresh_cache"):
                # Not inspected, which determines them from the file anew
                (surface,) = import_container_zip(zf, UserFactory())
    finally:
        os.remove(outfile.name)

    (imported,) = surface.topography_set.all()
    imported = Topography.objects.get(pk=imported.pk)
    assert imported.detected_data_history == "instrument-processed"
    assert imported.data_processing_steps == STEPS


def _topography_meta(**kwargs):
    return TopographyMeta(
        name="example.txt",
        datafile=DatafileMeta(original="example.txt"),
        size=[1.0],
        **kwargs,
    )


def test_container_processing_of_old_container_is_unknown():
    assert container_processing(_topography_meta()) == {
        "detected_data_history": None,
        "data_processing_steps": None,
    }


def test_container_processing_drops_what_is_not_known():
    meta = _topography_meta(
        detected_data_history="cooked", data_processing_steps=[{"no": "name"}]
    )
    assert container_processing(meta) == {
        "detected_data_history": None,
        "data_processing_steps": [],
    }


@pytest.mark.django_db
def test_processing_reported_by_a_real_file_is_stored():
    """A Bruker Vision64 file that says the instrument low-pass filtered the
    data, read without wrapping the reader."""
    topo = _inspect(Topography2DFactory(filename="opdx-3.opdx"))
    assert topo.detected_data_history == Topography.DATA_HISTORY_INSTRUMENT_PROCESSED
    assert topo.data_history == Topography.DATA_HISTORY_INSTRUMENT_PROCESSED
    assert [step["name"] for step in topo.data_processing_steps] == ["filter"]
    assert topo.data_processing_steps[0]["applied_by"] == "instrument"
