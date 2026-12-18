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
        if "file" in form.changed_data:
            # A file replaced here has no copy (see `Manifest.save_file`)
            obj.cached_content = None
            obj._cached_stream = None
        super().save_model(request, obj, form, change)


@admin.register(ManifestSet)
class ManifestSetAdmin(admin.ModelAdmin):
    list_display = ("id",)
