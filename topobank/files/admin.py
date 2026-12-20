from django.contrib import admin
from django.db import transaction
from django.utils import timezone

from .models import Manifest, ManifestSet


@admin.register(Manifest)
class FileManifestAdmin(admin.ModelAdmin):
    list_display = ("id", "file", "kind", "is_valid", "created_at", "updated_at")
    list_filter = ("kind",)
    ordering = ["-created_at"]
    # The copy of the content in the database is the file's: it is not edited
    # on its own
    exclude = ("cached_content",)

    def save_model(self, request, obj, form, change):
        if not change:
            # A new manifest: no file of another can be clobbered
            super().save_model(request, obj, form, change)
            return
        # Only what the form changed: the file loaded with the form may have
        # been replaced meanwhile, together with its copy, and a full save
        # would bring back the old one (maybe deleted by now)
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
        with transaction.atomic():
            if fields:
                obj.save(update_fields=[*fields, "updated_at"])
            if uploaded:
                # Under a key of its own, with the file it displaces deleted
                # once committed, and without a copy (see `Manifest.save_file`)
                obj.save_file(uploaded, size_bytes=getattr(uploaded, "size", None))
            else:
                # Cleared: the manifest has no file, nor a copy of one. The
                # object stays in storage, as a cleared `FileField` leaves it.
                Manifest.objects.filter(pk=obj.pk).update(
                    file="", cached_content=None, size_bytes=None,
                    updated_at=timezone.now(),
                )
                obj.file = None
                obj.cached_content = None
                obj._cached_stream = None
                obj.size_bytes = None


@admin.register(ManifestSet)
class ManifestSetAdmin(admin.ModelAdmin):
    list_display = ("id",)
