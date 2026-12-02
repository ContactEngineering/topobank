"""Tests for ``topobank.taskapp.utils.delete_tolerating_restrict``.

topobank itself has no RESTRICT or PROTECT foreign keys; downstream plugins
add them (sds-api: RESTRICT; topobank-publication: PROTECT). A ``pre_delete``
receiver that raises ``RestrictedError`` (or ``ProtectedError``) for chosen
rows stands in for such a guard: like the real thing, it aborts a bulk delete
as a whole and only the guarded row's own delete.
"""

import time
from contextlib import contextmanager

import pytest
from django.db.models import ProtectedError, RestrictedError
from django.db.models.signals import pre_delete

from topobank.manager.models import Surface
from topobank.taskapp import utils
from topobank.taskapp.utils import delete_tolerating_restrict
from topobank.testing.factories import SurfaceFactory


@contextmanager
def restricted(*protected_pks, probes=None, error=RestrictedError):
    """Make deleting any Surface in *protected_pks* raise *error*."""

    def guard(sender, instance, **kwargs):
        if instance.pk in protected_pks:
            if probes is not None:
                probes.append(instance.pk)
            raise error("protected", set())

    pre_delete.connect(guard, sender=Surface, weak=False)
    try:
        yield
    finally:
        pre_delete.disconnect(guard, sender=Surface)


def _surfaces(n):
    return [SurfaceFactory() for _ in range(n)]


@pytest.mark.django_db
def test_bulk_deletes_when_nothing_is_protected():
    surfaces = _surfaces(3)
    outcome = delete_tolerating_restrict(Surface.all_objects.all(), "datasets")
    assert outcome.deleted == 3
    assert outcome.protected == outcome.known_protected == outcome.deferred == 0
    assert not Surface.all_objects.filter(pk__in=[s.pk for s in surfaces]).exists()


@pytest.mark.django_db
def test_skips_protected_rows_and_deletes_the_rest():
    a, b, c, d = _surfaces(4)
    with restricted(b.pk):
        outcome = delete_tolerating_restrict(
            Surface.all_objects.all(), "datasets", batch_size=2
        )
    assert outcome.deleted == 3
    assert outcome.protected == 1
    assert list(Surface.all_objects.values_list("pk", flat=True)) == [b.pk]


@pytest.mark.django_db
def test_skips_rows_protected_by_a_protect_foreign_key():
    # topobank-publication guards a published dataset with on_delete=PROTECT.
    a, b, c = _surfaces(3)
    with restricted(b.pk, error=ProtectedError):
        outcome = delete_tolerating_restrict(
            Surface.all_objects.all(), "datasets", batch_size=2
        )
    assert outcome.deleted == 2
    assert outcome.protected == 1
    assert list(Surface.all_objects.values_list("pk", flat=True)) == [b.pk]


@pytest.mark.django_db
def test_known_protected_rows_are_not_probed_again():
    a, b = _surfaces(2)
    probes = []
    with restricted(a.pk, b.pk, probes=probes):
        first = delete_tolerating_restrict(Surface.all_objects.all(), "datasets")
        probes_after_first = len(probes)
        second = delete_tolerating_restrict(Surface.all_objects.all(), "datasets")
    assert first.protected == 2
    assert second.protected == 0
    assert second.known_protected == 2
    assert len(probes) == probes_after_first  # second call probed nothing


@pytest.mark.django_db
def test_disjoint_purges_keep_each_others_protected_rows():
    # The custodians purge disjoint querysets of one model in turn (e.g.
    # deprecated and soft-deleted analyses); they share the cache.
    a, b = _surfaces(2)
    only_a = Surface.all_objects.filter(pk=a.pk)
    only_b = Surface.all_objects.filter(pk=b.pk)
    probes = []
    with restricted(a.pk, b.pk, probes=probes):
        delete_tolerating_restrict(only_a, "datasets")
        delete_tolerating_restrict(only_b, "datasets")
        probes_after_first = len(probes)
        first = delete_tolerating_restrict(only_a, "datasets")
        second = delete_tolerating_restrict(only_b, "datasets")
    assert first.known_protected == second.known_protected == 1
    assert len(probes) == probes_after_first  # neither row probed again


@pytest.mark.django_db
def test_protected_rows_are_retried_after_the_ttl(settings):
    (a,) = _surfaces(1)
    with restricted(a.pk):
        delete_tolerating_restrict(Surface.all_objects.all(), "datasets")
    # The guard is gone, but the row is still remembered as protected ...
    outcome = delete_tolerating_restrict(Surface.all_objects.all(), "datasets")
    assert outcome.known_protected == 1
    assert Surface.all_objects.filter(pk=a.pk).exists()
    # ... until the TTL has passed.
    settings.TOPOBANK_CUSTODIAN_PROTECTED_TTL = 0
    time.sleep(0.01)
    outcome = delete_tolerating_restrict(Surface.all_objects.all(), "datasets")
    assert outcome.deleted == 1
    assert not Surface.all_objects.filter(pk=a.pk).exists()


@pytest.mark.django_db
def test_stops_at_the_deadline_and_defers_the_rest():
    _surfaces(5)
    outcome = delete_tolerating_restrict(
        Surface.all_objects.all(),
        "datasets",
        deadline=time.monotonic() - 1,
        batch_size=2,
    )
    assert outcome.deleted == 0
    assert outcome.deferred == 5
    assert Surface.all_objects.count() == 5


@pytest.mark.django_db
def test_deadline_inside_the_per_row_fallback(monkeypatch):
    import types

    a, b, c = _surfaces(3)
    # Checked before the batch and before each row after the first: out of
    # time after one row
    clock = iter([0.0, 10.0, 10.0])
    # Patch the helper's view of the clock only, not `time.monotonic` itself
    monkeypatch.setattr(
        utils,
        "time",
        types.SimpleNamespace(monotonic=lambda: next(clock), time=time.time),
    )
    with restricted(c.pk):
        outcome = delete_tolerating_restrict(
            Surface.all_objects.all(), "datasets", deadline=5.0, batch_size=3
        )
    assert outcome.deleted == 1
    assert outcome.deferred == 2
    assert Surface.all_objects.count() == 2


@pytest.mark.django_db
def test_probes_one_row_even_when_the_bulk_attempt_used_up_the_time(monkeypatch):
    import types

    a, b, c = _surfaces(3)
    # In time for the batch, out of time from then on
    clock = iter([0.0])
    monkeypatch.setattr(
        utils,
        "time",
        types.SimpleNamespace(monotonic=lambda: next(clock, 10.0), time=time.time),
    )
    with restricted(a.pk):
        first = delete_tolerating_restrict(
            Surface.all_objects.all(), "datasets", deadline=5.0, batch_size=3
        )
        second = delete_tolerating_restrict(Surface.all_objects.all(), "datasets")
    # The first run found `a` protected, so the next one gets past it
    assert first.protected == 1
    assert first.deferred == 2
    assert second.known_protected == 1
    assert second.deleted == 2


@pytest.mark.django_db(transaction=True)
def test_skips_protected_rows_outside_a_transaction():
    # Without the test transaction each attempt is a transaction of its own
    a, b, c, d = _surfaces(4)
    with restricted(b.pk):
        outcome = delete_tolerating_restrict(
            Surface.all_objects.all(), "datasets", batch_size=2
        )
    assert outcome.deleted == 3
    assert outcome.protected == 1
    assert list(Surface.all_objects.values_list("pk", flat=True)) == [b.pk]


@pytest.mark.django_db(transaction=True)
def test_completed_batches_stay_deleted_when_a_later_one_fails():
    # The purge used to run in one transaction, so a failure (or the Celery
    # time limit) late in the run rolled back everything deleted before it
    a, b, c, d = _surfaces(4)
    with restricted(c.pk, error=RuntimeError), pytest.raises(RuntimeError):
        delete_tolerating_restrict(Surface.all_objects.all(), "datasets", batch_size=2)
    assert sorted(Surface.all_objects.values_list("pk", flat=True)) == [c.pk, d.pk]


@pytest.mark.django_db
def test_works_without_a_cache(monkeypatch):
    a, b = _surfaces(2)

    def broken(*args, **kwargs):
        raise ConnectionError("cache down")

    monkeypatch.setattr(utils.cache, "get", broken)
    monkeypatch.setattr(utils.cache, "set", broken)
    with restricted(a.pk):
        outcome = delete_tolerating_restrict(Surface.all_objects.all(), "datasets")
    assert outcome.deleted == 1
    assert outcome.protected == 1
