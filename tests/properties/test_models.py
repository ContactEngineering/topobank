"""Tests for topobank.properties.models.Property helpers."""

import importlib
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction

from topobank.properties.models import Property
from topobank.testing.factories import PropertyFactory, SurfaceFactory

NOT_FINITE = [float("nan"), float("inf"), float("-inf")]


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
@pytest.mark.parametrize("value", [*NOT_FINITE, 10**400])
def test_a_value_that_is_not_finite_is_refused(value):
    surface = SurfaceFactory()
    with pytest.raises(ValidationError, match="finite number"):
        PropertyFactory.create(name="p", value=value, unit="mm", surface=surface)
    prop = PropertyFactory.create(name="p", value=1.0, unit="mm", surface=surface)
    prop.value = value
    with pytest.raises(ValidationError, match="finite number"):
        prop.save()


@pytest.mark.django_db
@pytest.mark.parametrize("value", NOT_FINITE)
def test_the_database_refuses_a_value_that_is_not_finite(value):
    # A write that does not go through save()
    prop = PropertyFactory.create(
        name="p", value=1.0, unit="mm", surface=SurfaceFactory()
    )
    with pytest.raises(IntegrityError, match="property_value_is_finite"):
        with transaction.atomic():
            Property.objects.filter(pk=prop.pk).update(value_numerical=value)


@pytest.mark.django_db
def test_the_migration_deletes_values_that_are_not_finite():
    migration = importlib.import_module(
        "topobank.properties.migrations.0005_property_value_is_finite"
    )
    surface = SurfaceFactory()
    kept = [
        PropertyFactory.create(name="number", value=2.0, unit="mm", surface=surface),
        PropertyFactory.create(name="text", value="Infinity", surface=surface),
    ]
    bad = [
        PropertyFactory.create(name=f"bad{i}", value=1.0, unit="mm", surface=surface)
        for i in range(3)
    ]
    # As the table was before the migration: without the constraint
    (constraint,) = [
        c for c in Property._meta.constraints if c.name == "property_value_is_finite"
    ]
    with connection.cursor() as cursor:
        # The rows above were created in this transaction, and a table with
        # foreign keys still to be checked cannot be altered
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    with connection.schema_editor() as editor:
        editor.remove_constraint(Property, constraint)
    for prop, value in zip(bad, NOT_FINITE):
        Property.objects.filter(pk=prop.pk).update(value_numerical=value)

    # The deletion runs on the database being migrated
    editor = SimpleNamespace(connection=connection)
    migration.delete_properties_that_are_not_finite(apps, editor)

    assert set(surface.properties.all()) == set(kept)
    # The constraint can be added now, as the migration does next
    with connection.schema_editor() as editor:
        editor.add_constraint(Property, constraint)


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
