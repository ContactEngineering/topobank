"""Tests for topobank.analysis.exceptions."""

from topobank.analysis.exceptions import SubjectNotReadyException


def test_subject_not_ready_exception_message():
    exc = SubjectNotReadyException("my-subject")
    assert isinstance(exc, Exception)
    message = str(exc)
    assert "my-subject" in message
    assert "not in SUCCESS state" in message


def test_subject_not_ready_exception_is_raisable():
    import pytest

    with pytest.raises(SubjectNotReadyException):
        raise SubjectNotReadyException(42)


def test_measurement_not_readable_survives_pickling():
    """Celery pickles and copies exceptions, which rebuilds them from their
    arguments: the name, not the measurement"""
    import copy
    import pickle
    from types import SimpleNamespace

    from topobank.analysis.exceptions import MeasurementNotReadableError

    exc = MeasurementNotReadableError(SimpleNamespace(name="scan.txt"))
    for clone in (pickle.loads(pickle.dumps(exc)), copy.deepcopy(exc)):
        assert str(clone) == str(exc)
        assert "'scan.txt'" in str(clone)
