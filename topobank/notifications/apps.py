from django.apps import AppConfig


class NotificationsAppConfig(AppConfig):
    name = "topobank.notifications"
    # The label of django-notifications-hq, whose table and migration history
    # this app has taken over
    label = "notifications"
    verbose_name = "Notifications"
    # Changing the type of the primary key would rewrite the table
    default_auto_field = "django.db.models.AutoField"
