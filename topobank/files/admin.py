import os

from django.contrib import admin
from django.db import transaction
from django.utils import timezone

from .models import Manifest, ManifestSet


@admin.register(Manifest)
class FileManifestAdmin(admin.ModelAdmin):
    list_display = ("id", "file", "kind", "is_valid", "created_at", "updated_at")
    list_filter = ("kind",)
    ordering = ["-created_at"]
    # Written with the file, by `Manifest.save_file` and `confirm_upload`: the
    # form compares them with the row as it is on submit, so an edit of the
    # note would write back those of a file replaced after the form was shown
    readonly_fields = ("confirmed_at", "size_bytes")

    def save_model(self, request, obj, form, change):
        if not change:
            # A new manifest: no file of another can be clobbered. One added
            # with a file is confirmed with it, as `confirmed_at` is not edited
            # here and `confirm_upload` takes only a direct upload
            if obj.file:
                obj.confirmed_at = timezone.now()
            super().save_model(request, obj, form, change)
            return
        # Only what the form changed: the file loaded with the form may have
        # been replaced meanwhile, and a full save would bring back the old one
        # (maybe deleted by now)
        concrete = {field.name for field in obj._meta.concrete_fields}
        fields = [
            name for name in form.changed_data if name != "file" and name in concrete
        ]
        if "file" not in form.changed_data:
            if fields:
                obj.save(update_fields=[*fields, "updated_at"])
            return
        uploaded = form.cleaned_data.get("file")
        # The file the row references, rather than the one the form put on
        # the instance
        obj.file = Manifest.objects.values_list("file", flat=True).get(pk=obj.pk)
        if uploaded:
            # Under a key of its own, with the file it displaces deleted once
            # committed, and the fields the form changed written with it, in
            # the update that publishes it: no lock is held while the file is
            # stored (see `Manifest.save_file`). Under the name of the upload:
            # the filename may be a display name, which storage need not take
            obj.save_file(
                uploaded,
                size_bytes=getattr(uploaded, "size", None),
                filename=os.path.basename(getattr(uploaded, "name", "") or "") or None,
                update_fields=fields,
            )
            return
        with transaction.atomic():
            if fields:
                obj.save(update_fields=[*fields, "updated_at"])
            # Cleared: the manifest has no file, nor a size. The object stays
            # in storage, as a cleared `FileField` leaves it.
            Manifest.objects.filter(pk=obj.pk).update(
                file="", size_bytes=None, updated_at=timezone.now()
            )
            obj.file = None
            obj.size_bytes = None


@admin.register(ManifestSet)
class ManifestSetAdmin(admin.ModelAdmin):
    list_display = ("id",)
