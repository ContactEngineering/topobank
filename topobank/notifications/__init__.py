"""
Notifications to users.

This is the only place that knows which package stores notifications. At the
moment that is ``django-notifications-hq``, which is no longer maintained and
will be replaced by a model of our own in this package. Code that sends or lists
notifications, and the settings and URLs of an application, therefore refer to
this package and never to ``notifications`` directly:

* ``notify`` sends a notification.
* ``NOTIFICATIONS_APP`` is the entry for ``INSTALLED_APPS``.
* ``topobank.notifications.urls`` holds the URLs to include.
* ``topobank.notifications.models`` holds the ``Notification`` model.

Settings modules import from here, so nothing in this module may need the app
registry at import time.
"""

#: The app to list in ``INSTALLED_APPS``.
NOTIFICATIONS_APP = "notifications"

#: What a notification can be about.
CATEGORIES = ("dataset", "workflow", "announcement")

LEVELS = ("success", "info", "warning", "error")

_BATCH_SIZE = 1000


def notify(
    recipients,
    category,
    description,
    actor=None,
    actor_organization=None,
    organization=None,
    surface=None,
    level="info",
    context=None,
):
    """
    Send a notification to one or more users.

    Parameters
    ----------
    recipients : User or iterable of User
        Who receives it. A user listed twice receives it once.
    category : str
        What it is about, one of ``CATEGORIES``.
    description : str
        The text shown to the recipient.
    actor : User, optional
        The user who caused it. None if no user did, as for an announcement.
    actor_organization : Organization, optional
        The organization the actor acted in. Not supported yet.
    organization : Organization, optional
        The organization the recipient receives it in. Not supported yet.
    surface : Surface, optional
        The dataset it links to. It is deleted along with the dataset.
    level : str, optional
        One of ``LEVELS``. (Default: "info")
    context : dict, optional
        Details for a link to something other than a dataset. Not supported yet.

    Returns
    -------
    notifications : list of Notification
        The notifications that were created.

    Raises
    ------
    NotImplementedError
        If a parameter is given that the current model has no field for.
    """
    if category not in CATEGORIES:
        raise ValueError(
            f"Unknown category '{category}', must be one of {', '.join(CATEGORIES)}."
        )
    if level not in LEVELS:
        raise ValueError(
            f"Unknown level '{level}', must be one of {', '.join(LEVELS)}."
        )
    if not description:
        raise ValueError("A notification needs a description.")
    for name, value in (
        ("actor_organization", actor_organization),
        ("organization", organization),
        ("context", context),
    ):
        if value is not None:
            raise NotImplementedError(f"Notifications cannot store '{name}' yet.")

    from django.conf import settings
    from django.contrib.contenttypes.models import ContentType
    from django.contrib.sites.models import Site
    from django.db import models

    from .models import Notification

    if isinstance(recipients, models.Model):
        recipients = [recipients]

    # The current model requires an actor and a verb. The site stands in for a
    # missing actor. The verb holds the category, which has no field yet.
    if actor is None:
        actor_type = ContentType.objects.get_for_model(Site)
        actor_id = getattr(settings, "SITE_ID", 1)
    else:
        actor_type = ContentType.objects.get_for_model(actor)
        actor_id = actor.pk
    fields = {
        "actor_content_type": actor_type,
        "actor_object_id": str(actor_id),
        "verb": category,
        "description": description,
        "level": level,
    }
    if surface is not None:
        fields["target_content_type"] = ContentType.objects.get_for_model(surface)
        fields["target_object_id"] = str(surface.pk)

    return Notification.objects.bulk_create(
        [
            Notification(recipient_id=pk, **fields)
            for pk in dict.fromkeys(user.pk for user in recipients)
        ],
        batch_size=_BATCH_SIZE,
    )
