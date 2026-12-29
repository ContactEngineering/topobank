"""The URLs of the notifications, see the package's docstring."""

from django.urls import path

from .views import unread_list

app_name = "notifications"

urlpatterns = [
    path("api/unread_list/", unread_list, name="live_unread_notification_list"),
]
