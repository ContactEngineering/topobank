"""Tests for topobank.properties.models.Property helpers."""

import pytest
from django.core.exceptions import ValidationError

from topobank.properties.models import Property
from topobank.testing.factories import PropertyFactory, SurfaceFactory


@pytest.mark.django_db
def test_property_numerical_vs_categorical_flags():
    surface = SurfaceFactory()
    numerical = PropertyFactory.create(
        name="thickness", value=2.0, unit="mm", surface=surface
    )
    categorical = PropertyFactory.create(
        name="material", value="steel", surface=surface
    )

    assert numerical.is_numerical and not numerical.is_categorical
    assert categorical.is_categorical and not categorical.is_numerical


@pytest.mark.django_db
def test_property_str_and_to_dict():
    surface = SurfaceFactory()
    numerical = PropertyFactory.create(
        name="thickness", value=2.0, unit="mm", surface=surface
    )
    categorical = PropertyFactory.create(
        name="material", value="steel", surface=surface
    )

    assert str(numerical).startswith("thickness: 2.0")
    assert "mm" in str(numerical)
    assert str(categorical) == "material: steel"

    num_dict = numerical.to_dict()
    assert num_dict["name"] == "thickness"
    assert num_dict["value"] == 2.0
    assert num_dict["unit"] == "mm"

    cat_dict = categorical.to_dict()
    assert cat_dict == {"name": "material", "value": "steel"}


@pytest.mark.django_db
def test_property_deepcopy_to_other_surface():
    creator = SurfaceFactory().created_by
    source = SurfaceFactory(created_by=creator)
    target = SurfaceFactory(created_by=creator)
    prop = PropertyFactory.create(
        name="thickness", value=2.0, unit="mm", surface=source
    )

    prop.deepcopy(target)

    copied = Property.objects.get(surface=target, name="thickness")
    assert copied.pk != prop.pk
    assert copied.value_numerical == 2.0
    assert copied.permissions == target.permissions


@pytest.mark.django_db
@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), float("-inf"), 10**400]
)
def test_a_value_that_is_not_finite_is_refused(value):
    surface = SurfaceFactory()
    with pytest.raises(ValidationError, match="finite number"):
        PropertyFactory.create(name="p", value=value, unit="mm", surface=surface)
    prop = PropertyFactory.create(name="p", value=1.0, unit="mm", surface=surface)
    prop.value = value
    with pytest.raises(ValidationError, match="finite number"):
        prop.save()


@pytest.mark.django_db
def test_a_stored_value_that_is_not_finite_does_not_prevent_a_copy():
    # Publishing copies the dataset; a value stored before it was refused must
    # not make that fail
    surface = SurfaceFactory()
    bad = PropertyFactory.create(name="bad", value=1.0, unit="mm", surface=surface)
    PropertyFactory.create(name="good", value=2.0, unit="mm", surface=surface)
    Property.objects.filter(pk=bad.pk).update(value_numerical=float("inf"))

    copy = surface.deepcopy()

    assert [p.name for p in copy.properties.all()] == ["good"]
    assert surface.properties.count() == 2


@pytest.mark.django_db
def test_a_number_given_as_text_is_stored_as_a_number():
    # `import_datasets` passes on what the archive holds, which may be text
    surface = SurfaceFactory()
    prop = Property.objects.create(
        surface=surface, name="p", value_numerical="1.5", unit="mm"
    )
    prop.refresh_from_db()
    assert prop.value == 1.5
    for value in ["inf", "no number"]:
        with pytest.raises(ValidationError, match="finite number"):
            Property.objects.create(
                surface=surface, name="q", value_numerical=value, unit="mm"
            )
