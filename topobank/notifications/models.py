"""
The notification model, see the package's docstring.

The table is that of django-notifications-hq, see the file LICENSE.
"""

from django.conf import settings
from django.db import models
from django.utils import timezone


class NotificationQuerySet(models.QuerySet):
    def unread(self):
        return self.filter(unread=True)


class Notification(models.Model):
    """
    A message to one user.

    Every link is a foreign key that the database enforces, including what
    happens when the other side is deleted (``ON DELETE``, see the migration
    `0002`): a previous version of the code, which does not know these columns,
    may still serve during a deployment or after a rollback.
    """

    LEVELS = [
        ("success", "success"),
        ("info", "info"),
        ("warning", "warning"),
        ("error", "error"),
    ]

    # Who receives it, and in which organization. Without one, it is received
    # in all of them.
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    organization = models.ForeignKey(
        getattr(settings, "TOPOBANK_ORGANIZATION_MODEL", "organizations.Organization"),
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
        blank=True,
    )

    # Who caused it, and in which organization. Empty if no user did.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
        blank=True,
    )
    actor_organization = models.ForeignKey(
        getattr(settings, "TOPOBANK_ORGANIZATION_MODEL", "organizations.Organization"),
        on_delete=models.SET_NULL,
        related_name="+",
        null=True,
        blank=True,
    )

    # The dataset it links to; it is of no use without that
    surface = models.ForeignKey(
        "manager.Surface",
        on_delete=models.CASCADE,
        related_name="+",
        null=True,
        blank=True,
    )

    # Holds the category, for which there is no field yet
    verb = models.CharField(max_length=255)
    description = models.TextField(null=True, blank=True)
    level = models.CharField(max_length=20, choices=LEVELS, default="info")

    timestamp = models.DateTimeField(default=timezone.now, db_index=True)
    unread = models.BooleanField(default=True, db_index=True)

    objects = NotificationQuerySet.as_manager()

    class Meta:
        ordering = ("-timestamp",)
        indexes = [
            models.Index(
                fields=["recipient", "unread"], name="notificatio_recipie_8bedf2_idx"
            ),
        ]

    def __str__(self):
        return f"{self.description or self.verb} (to {self.recipient})"
