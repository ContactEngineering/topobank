"""
Notifications to users.

The app has taken over the table of the package ``django-notifications-hq``, and
with it the app label ``notifications``. An application uses:

* ``notify`` sends a notification.
* ``NOTIFICATIONS_APP`` is the entry for ``INSTALLED_APPS``.
* ``topobank.notifications.models`` holds the ``Notification`` model.

The API for reading notifications is in ``topobank-rest-api``.

Settings modules import from here, so nothing in this module may need the app
registry at import time.
"""

#: The app to list in ``INSTALLED_APPS``.
NOTIFICATIONS_APP = "topobank.notifications"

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
        The organization the actor acted in.
    organization : Organization, optional
        The organization the recipient receives it in. None means all of them.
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
        If `context` is given, which the model has no field for yet.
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
    if context is not None:
        raise NotImplementedError("Notifications cannot store 'context' yet.")

    from django.db import models

    from .models import Notification

    if isinstance(recipients, models.Model):
        recipients = [recipients]

    return Notification.objects.bulk_create(
        [
            Notification(
                recipient_id=pk,
                organization=organization,
                actor=actor,
                actor_organization=actor_organization,
                surface=surface,
                # Holds the category, for which there is no field yet
                verb=category,
                description=description,
                level=level,
            )
            for pk in dict.fromkeys(user.pk for user in recipients)
        ],
        batch_size=_BATCH_SIZE,
    )
