import pytest
from django.contrib import admin
from django.test import RequestFactory

from topobank.manager.admin import TopographyAdmin
from topobank.manager.models import Surface, Tag, Topography
from topobank.testing.factories import SurfaceFactory, Topography1DFactory


def test_the_derived_file_references_are_read_only_in_the_admin():
    """They are written by processing only, and a `save()` of the change form
    drops them anyway; editable, each would render a select over every
    manifest or folder."""
    assert set(Topography._DERIVED_FIELDS) <= set(TopographyAdmin.readonly_fields)


@pytest.mark.django_db
@pytest.mark.parametrize("model", [Surface, Topography, Tag])
def test_the_admin_builds_its_change_form(model, user_alice):
    """Django and django-tagulous disagree on the arguments of the form fields
    of tags, which the admin classes work around; an upgrade of either may
    break the form."""
    surface = SurfaceFactory(created_by=user_alice)
    surface.tags = ["material/steel"]
    surface.save()
    topography = Topography1DFactory(surface=surface)
    topography.tags = ["polished"]
    topography.save()
    instance = {
        Surface: surface,
        Topography: topography,
        Tag: Tag.objects.get(name="material/steel"),
    }[model]
    request = RequestFactory().get("/")
    request.user = user_alice

    form_class = admin.site._registry[model].get_form(request, instance)
    form = form_class(instance=instance)

    if model is not Tag:
        assert "tags" in form.fields
        assert form.initial["tags"] == instance.tags
