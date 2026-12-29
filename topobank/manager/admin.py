import django_tagulous.models.fields
from django.contrib import admin
from django_tagulous.admin import TagModelAdmin

from .models import Surface, Tag, Topography

# Monkey-patch FakeQuerySet to display properly in admin
# This is needed for Django 5.2 compatibility with tagulous
_original_fakequeryset_str = django_tagulous.models.fields.FakeQuerySet.__str__


def _fakequeryset_str(self):
    """Return the tag string instead of object representation"""
    if hasattr(self.obj, 'pk') and isinstance(self.obj.pk, str):
        return self.obj.pk
    return _original_fakequeryset_str(self)


django_tagulous.models.fields.FakeQuerySet.__str__ = _fakequeryset_str


class TagFieldAdminMixin:
    """Build the form field of a TagField without a queryset

    `TagAdmin` sets `ordering`, so Django passes the ordered queryset of tags
    to the form field of every relation to `Tag`, and the form field of a
    TagField does not take one (still so in django-tagulous 2.2.3).
    """

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        """Override to handle TagField compatibility with Django 5.2"""
        import django_tagulous.models as tm
        from django_tagulous.forms import AdminTagWidget

        if isinstance(db_field, tm.TagField):
            # For TagFields, bypass Django's queryset injection and call formfield directly
            # Remove any queryset that might have been passed
            kwargs.pop('queryset', None)

            # Ensure we use the admin widget
            if 'widget' not in kwargs:
                kwargs['widget'] = AdminTagWidget

            # Get the form field from tagulous
            formfield = db_field.formfield(**kwargs)

            # Ensure autocomplete_tags is set (the tag model's queryset)
            if hasattr(db_field, 'tag_model') and formfield:
                if not hasattr(formfield, 'autocomplete_tags') or formfield.autocomplete_tags is None:
                    formfield.autocomplete_tags = db_field.tag_model.objects.all()

            return formfield

        return super().formfield_for_manytomany(db_field, request, **kwargs)

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        """Override to handle TagField compatibility"""
        import django_tagulous.models as tm
        from django_tagulous.forms import AdminTagWidget

        # For TagFields, ensure queryset is not passed
        if isinstance(db_field, (tm.TagField, tm.SingleTagField)):
            kwargs.pop('queryset', None)

            # Ensure we use the admin widget for tag fields
            if 'widget' not in kwargs:
                kwargs['widget'] = AdminTagWidget

            # Call the field's formfield directly
            formfield = db_field.formfield(**kwargs)

            # Ensure autocomplete_tags is set
            if hasattr(db_field, 'tag_model') and formfield:
                if not hasattr(formfield, 'autocomplete_tags') or formfield.autocomplete_tags is None:
                    formfield.autocomplete_tags = db_field.tag_model.objects.all()

            return formfield

        # `request` by keyword: the mixin that django-tagulous adds to every
        # ModelAdmin takes it from the keyword arguments only
        return super().formfield_for_dbfield(db_field, request=request, **kwargs)


@admin.register(Surface)
class SurfaceAdmin(TagFieldAdminMixin, admin.ModelAdmin):
    list_display = ("id", "name", "tags_display", "deleted_at", "created_at")
    ordering = ["-created_at"]
    search_fields = ("name", "id", "tags__name")
    # Render foreign keys as ID inputs with a lookup popup rather than <select>
    # dropdowns. The default widget enumerates the entire related table (users,
    # organizations, manifest sets), which makes the change form load slowly and
    # can time out on large installations.
    raw_id_fields = (
        "permissions",
        "created_by",
        "updated_by",
        "owned_by",
        "attachments",
    )

    def get_queryset(self, request):
        return Surface.all_objects.all()

    @admin.display(description="Tags")
    def tags_display(self, obj):
        """Display tags as a comma-separated string."""
        return str(obj.tags) if obj.tags else ""


@admin.register(Topography)
class TopographyAdmin(TagFieldAdminMixin, admin.ModelAdmin):
    list_display = ("id", "name", "deleted_at", "created_at", "task_state", "task_id")
    list_filter = ("task_state",)
    ordering = ["-created_at"]
    search_fields = ("name", "id", "task_id")
    # Render foreign keys as ID inputs with a lookup popup rather than <select>
    # dropdowns. The datafile field points at the Manifest table (one row per stored file), so the default
    # widget enumerates tens of thousands of options per dropdown, making the
    # change form load in tens of seconds and time out on large installations.
    raw_id_fields = (
        "surface",
        "permissions",
        "attachments",
        "datafile",
        "created_by",
        "updated_by",
        "owned_by",
    )
    # The task columns and the derived-file references are written by the task
    # machinery and `refresh_cache` only: a full `save()` of an existing
    # measurement, which is what the change form does, leaves them alone (see
    # `Topography._OWNED_ELSEWHERE`), so an edit here would be dropped without
    # a word.
    readonly_fields = (
        "task_state",
        "task_id",
        "launcher_task_id",
        "task_submission_time",
        "task_start_time",
        "task_end_time",
        "task_error",
        "task_traceback",
        "task_memory",
        "task_timer",
        "derived",
    )

    def get_queryset(self, request):
        return Topography.all_objects.all()


@admin.register(Tag)
class TagAdmin(TagFieldAdminMixin, TagModelAdmin):
    list_display = ("id", "name", "label", "parent")
    ordering = ["id"]
    search_fields = ("name", "label")
