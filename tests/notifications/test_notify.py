"""Tests of the notification layer in topobank.notifications"""

import subprocess
import sys

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django.test import override_settings
from django.urls import include, path, reverse

from topobank.notifications import NOTIFICATIONS_APP, notify
from topobank.notifications.models import Notification
from topobank.testing.factories import OrganizationFactory, SurfaceFactory, UserFactory

urlpatterns = [
    path("inbox/", include("topobank.notifications.urls", namespace="notifications")),
]


def test_app_is_installed():
    assert NOTIFICATIONS_APP in settings.INSTALLED_APPS


def test_settings_can_import_the_layer():
    """Settings modules import the app name before Django is configured."""
    code = (
        "import sys, topobank.notifications; "
        "assert not any(m.split('.')[0] == 'django' for m in sys.modules)"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


@pytest.mark.django_db
def test_notify_one_user():
    user, actor = UserFactory(), UserFactory()
    surface = SurfaceFactory(created_by=actor)

    created = notify(
        user, "dataset", "Something happened", actor=actor, surface=surface
    )

    notification = Notification.objects.get()
    assert [n.pk for n in created] == [notification.pk]
    assert notification.recipient == user
    assert notification.description == "Something happened"
    assert notification.actor == actor
    assert notification.target == surface
    assert notification.verb == "dataset"
    assert notification.level == "info"
    assert notification.unread


@pytest.mark.django_db
def test_notify_many_users_with_one_insert(django_assert_num_queries):
    users = [UserFactory() for _ in range(3)]
    other = UserFactory()
    notify(users[0], "announcement", "Fills the cache of content types")
    Notification.objects.all().delete()

    with django_assert_num_queries(1):
        notify(users + users, "announcement", "Maintenance tonight")

    recipients = Notification.objects.values_list("recipient_id", flat=True)
    assert sorted(recipients) == sorted(u.pk for u in users)
    assert other.pk not in recipients


@pytest.mark.django_db
def test_notify_queryset():
    users = [UserFactory(), UserFactory()]
    queryset = get_user_model().objects.filter(pk__in=[u.pk for u in users])
    assert len(notify(queryset, "announcement", "Hello")) == 2


@pytest.mark.django_db
def test_notify_nobody():
    assert notify([], "announcement", "Hello") == []


@pytest.mark.django_db
def test_site_stands_in_for_a_missing_actor():
    notify(UserFactory(), "announcement", "Hello")
    assert Notification.objects.get().actor == Site.objects.get_current()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "category, description, kwargs",
    [
        ("unknown", "Hello", {}),
        ("dataset", "", {}),
        ("dataset", "Hello", {"level": "loud"}),
    ],
)
def test_invalid_values_are_refused(category, description, kwargs):
    with pytest.raises(ValueError):
        notify(UserFactory(), category, description, **kwargs)
    assert Notification.objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("name", ["actor_organization", "organization", "context"])
def test_values_without_a_field_are_refused(name):
    value = {"workflow": "a"} if name == "context" else OrganizationFactory()
    with pytest.raises(NotImplementedError, match=f"'{name}'"):
        notify(UserFactory(), "dataset", "Hello", **{name: value})
    assert Notification.objects.count() == 0


@pytest.mark.django_db
@override_settings(ROOT_URLCONF=__name__)
def test_unread_list(client):
    """The one endpoint the notification panel uses."""
    user, other = UserFactory(), UserFactory()
    notify(user, "dataset", "For the user", actor=other)
    notify(other, "dataset", "For somebody else", actor=user)
    client.force_login(user)

    url = reverse("notifications:live_unread_notification_list")
    assert url == "/inbox/api/unread_list/"
    data = client.get(url).json()
    assert data["unread_count"] == 1
    assert [n["description"] for n in data["unread_list"]] == ["For the user"]

    client.get(url, {"mark_as_read": "true"})
    assert client.get(url).json()["unread_count"] == 0
