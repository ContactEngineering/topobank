"""Tests of the notification layer in topobank.notifications"""

import subprocess
import sys

import pytest
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import include, path, reverse

from topobank.notifications import NOTIFICATIONS_APP, notify
from topobank.notifications.models import Notification
from topobank.testing.factories import OrganizationFactory, SurfaceFactory, UserFactory

urlpatterns = [
    path("inbox/", include("topobank.notifications.urls", namespace="notifications")),
    path("admin/", admin.site.urls),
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
    assert notification.surface == surface
    assert notification.organization is None
    assert notification.actor_organization is None
    assert notification.verb == "dataset"
    assert notification.level == "info"
    assert notification.unread


@pytest.mark.django_db
def test_notify_many_users_with_one_insert(django_assert_num_queries):
    users = [UserFactory() for _ in range(3)]
    other = UserFactory()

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
def test_notify_without_an_actor():
    notify(UserFactory(), "announcement", "Hello")
    assert Notification.objects.get().actor is None


@pytest.mark.django_db
def test_notify_within_organizations():
    ours, theirs = OrganizationFactory(), OrganizationFactory()
    notify(
        UserFactory(),
        "dataset",
        "Hello",
        actor=UserFactory(),
        actor_organization=theirs,
        organization=ours,
    )

    notification = Notification.objects.get()
    assert notification.organization == ours
    assert notification.actor_organization == theirs

    # The notification is kept without them
    ours.delete()
    theirs.delete()
    notification.refresh_from_db()
    assert notification.organization is None
    assert notification.actor_organization is None


@pytest.mark.django_db
def test_deleting_the_dataset_deletes_its_notifications():
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    notify(user, "dataset", "About it", surface=surface)
    notify(user, "dataset", "About another", surface=SurfaceFactory(created_by=user))

    surface.delete()

    assert [n.description for n in Notification.objects.all()] == ["About another"]


@pytest.mark.django_db
def test_deleting_the_actor_keeps_the_notification():
    actor = UserFactory()
    notify(UserFactory(), "dataset", "Hello", actor=actor)
    notify(actor, "dataset", "For the actor")

    actor.delete()

    notification = Notification.objects.get()
    assert (notification.description, notification.actor) == ("Hello", None)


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
def test_context_has_no_field_yet():
    with pytest.raises(NotImplementedError, match="'context'"):
        notify(UserFactory(), "workflow", "Hello", context={"workflow": "a"})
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


@pytest.mark.django_db
@override_settings(ROOT_URLCONF=__name__)
def test_unread_list_holds_the_newest(client):
    user = UserFactory()
    for i in range(12):
        notify(user, "dataset", f"Number {i}")
    client.force_login(user)
    url = reverse("notifications:live_unread_notification_list")

    data = client.get(url, {"mark_as_read": "true"}).json()

    assert [n["description"] for n in data["unread_list"]] == [
        f"Number {i}" for i in range(11, 1, -1)
    ]
    # Only the listed ones are marked as read
    assert data["unread_count"] == 2
    assert client.get(url).json()["unread_count"] == 2


@pytest.mark.django_db
@override_settings(ROOT_URLCONF=__name__)
def test_unread_list_of_a_visitor(client):
    data = client.get(reverse("notifications:live_unread_notification_list")).json()
    assert data == {"unread_count": 0, "unread_list": []}


@pytest.mark.django_db
@override_settings(ROOT_URLCONF=__name__)
def test_admin(client):
    admin_user = UserFactory(is_staff=True, is_superuser=True)
    (notification,) = notify(admin_user, "dataset", "Hello", actor=admin_user)
    Notification.objects.update(unread=False)
    client.force_login(admin_user)
    url = reverse("admin:notifications_notification_changelist")

    assert "Hello" in client.get(url).content.decode()
    assert client.get(f"{url}{notification.pk}/change/").status_code == 200
    client.post(url, {"action": "mark_unread", "_selected_action": [notification.pk]})

    assert Notification.objects.get().unread
