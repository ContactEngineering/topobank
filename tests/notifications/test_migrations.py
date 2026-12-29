"""Tests of taking over the table of django-notifications-hq"""

import pytest
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from topobank.notifications import notify
from topobank.notifications.models import Notification
from topobank.testing.factories import (
    SurfaceFactory,
    Topography1DFactory,
    UserFactory,
)

SQUASHED = ("notifications", "0001_squashed")
FILLED = ("notifications", "0003_fill_links")


def _migrate(target):
    executor = MigrationExecutor(connection)
    executor.migrate([target])
    return MigrationExecutor(connection).loader.project_state([target]).apps


@pytest.fixture
def old_model(transactional_db):
    """The model with the table as django-notifications-hq left it."""
    yield _migrate(SQUASHED).get_model("notifications", "Notification")
    _migrate(FILLED)


def test_links_are_filled_from_the_generic_relations(old_model):
    user, actor = UserFactory(), UserFactory()
    surface = SurfaceFactory(created_by=user)
    topography = Topography1DFactory(surface=surface)
    removed = ContentType.objects.create(app_label="analysis", model="removed")

    def relation(name, instance=None, content_type=None, pk=None):
        if instance is not None:
            content_type = ContentType.objects.get_for_model(instance)
            pk = instance.pk
        return {
            f"{name}_content_type_id": content_type.pk,
            f"{name}_object_id": str(pk),
        }

    by_actor = relation("actor", actor)
    user_type = ContentType.objects.get_for_model(user)
    cases = {
        "dataset": by_actor | relation("target", surface),
        "measurement": by_actor | relation("target", topography),
        "deleted dataset": by_actor
        | relation(
            "target",
            content_type=ContentType.objects.get_for_model(surface),
            pk=surface.pk + 1000,
        ),
        "no target": by_actor,
        "deleted actor": relation("actor", content_type=user_type, pk=actor.pk + 1000),
        "no number": relation("actor", content_type=user_type, pk="abc"),
        "removed model": relation("actor", content_type=removed, pk=actor.pk),
    }
    for description, fields in cases.items():
        old_model.objects.create(
            recipient_id=user.pk, verb="create", description=description, **fields
        )

    Notification = _migrate(FILLED).get_model("notifications", "Notification")

    assert {
        n.description: (n.actor_id, n.surface_id) for n in Notification.objects.all()
    } == {
        "dataset": (actor.pk, surface.pk),
        "measurement": (actor.pk, surface.pk),
        "deleted dataset": (actor.pk, None),
        "no target": (actor.pk, None),
        "deleted actor": (None, None),
        "no number": (None, None),
        "removed model": (None, None),
    }


def test_generic_relations_are_filled_when_reversed(transactional_db):
    """The old model cannot do without an actor."""
    user, actor = UserFactory(), UserFactory()
    surface = SurfaceFactory(created_by=user)
    notify(user, "dataset", "Dataset", actor=actor, surface=surface)
    notify(user, "announcement", "Announcement")

    try:
        old_model = _migrate(SQUASHED).get_model("notifications", "Notification")
        rows = {
            n.description: (
                n.actor_content_type.model,
                n.actor_object_id,
                n.target_content_type and n.target_content_type.model,
                n.target_object_id,
            )
            for n in old_model.objects.all()
        }
    finally:
        _migrate(FILLED)

    assert rows == {
        "Dataset": ("user", str(actor.pk), "surface", str(surface.pk)),
        "Announcement": ("site", "1", None, None),
    }
    notification = Notification.objects.get(description="Dataset")
    assert (notification.actor, notification.surface) == (actor, surface)


@pytest.mark.django_db
def test_database_applies_deletions():
    """The version before this one does not know the new foreign keys, and this
    one not the generic relations: Django alone would not handle them."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT a.attname, c.confdeltype FROM pg_constraint c "
            "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
            "WHERE c.conrelid = 'notifications_notification'::regclass "
            "AND c.contype = 'f'"
        )
        rules = dict(cursor.fetchall())
    cascade, set_null = "c", "n"
    assert rules == {
        "recipient_id": cascade,
        "surface_id": cascade,
        "actor_id": set_null,
        "organization_id": set_null,
        "actor_organization_id": set_null,
        "actor_content_type_id": set_null,
        "target_content_type_id": set_null,
        "action_object_content_type_id": set_null,
    }
