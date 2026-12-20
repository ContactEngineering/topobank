from django.contrib import admin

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
        if change and "file" not in form.changed_data:
            # Only what the form changed: the file loaded with the form may
            # have been replaced meanwhile, together with its copy, and a full
            # save would bring back the old one (maybe deleted by now)
            fields = [
                name
                for name in form.changed_data
                if name in {field.name for field in obj._meta.concrete_fields}
            ]
            if fields:
                obj.save(update_fields=[*fields, "updated_at"])
            return
        if "file" in form.changed_data:
            # A file replaced here has no copy (see `Manifest.save_file`)
            obj.cached_content = None
            obj._cached_stream = None
        super().save_model(request, obj, form, change)


@admin.register(ManifestSet)
class ManifestSetAdmin(admin.ModelAdmin):
    list_display = ("id",)
