from django.contrib import admin

from .models import Notification


@admin.action(description="Mark selected notifications as unread")
def mark_unread(modeladmin, request, queryset):
    queryset.update(unread=True)


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    raw_id_fields = (
        "recipient",
        "organization",
        "actor",
        "actor_organization",
        "surface",
    )
    list_display = ("recipient", "actor", "level", "description", "surface", "unread")
    list_filter = ("level", "unread", "timestamp")
    list_select_related = ("recipient", "actor", "surface")
    actions = [mark_unread]
