"""The endpoint of the notification panel."""

from django.http import JsonResponse
from django.views.decorators.cache import never_cache

#: How many notifications the panel lists
NB_LISTED = 10


@never_cache
def unread_list(request):
    """
    The number of unread notifications of the user, and the newest of them.

    With the parameter `mark_as_read`, the listed ones are marked as read; the
    response is as before that, except for the number.
    """
    if not request.user.is_authenticated:
        return JsonResponse({"unread_count": 0, "unread_list": []})

    unread = request.user.notifications.unread()
    notifications = list(
        unread.values("id", "level", "unread", "description", "timestamp")[:NB_LISTED]
    )
    if request.GET.get("mark_as_read"):
        unread.filter(pk__in=[n["id"] for n in notifications]).update(unread=False)
    return JsonResponse(
        {"unread_count": unread.count(), "unread_list": notifications}
    )
