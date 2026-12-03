"""The category key of a categorical property value."""

import importlib
import pathlib
import re
from types import SimpleNamespace

import pytest
from django.apps import apps
from django.core.management import CommandError, call_command
from django.db import IntegrityError, connection, transaction

import topobank
from topobank.properties.categories import category_key
from topobank.properties.models import Property
from topobank.testing.factories import PropertyFactory, SurfaceFactory

VECTORS = [
    ("pass", "pass"),
    ("Pass", "pass"),
    ("PASS", "pass"),
    (" Pass\t\n", "pass"),
    ("\u00a0Pass\u00a0", "pass"),  # no-break spaces
    ("Grade  A", "grade  a"),  # whitespace inside is kept
    ("Über", "über"),
    ("Stra\u00dfe", "stra\u00dfe"),  # lowercased, not case-folded to "strasse"
    ("Caf\u00e9", "caf\u00e9"),
    ("Cafe\u0301", "caf\u00e9"),  # e + combining accent: same category
    ("1.0", "1.0"),
    ("   ", ""),
    ("", ""),
]


@pytest.mark.parametrize("value, key", VECTORS)
def test_category_key(value, key):
    assert category_key(value) == key


@pytest.mark.parametrize("value, key", VECTORS)
def test_the_migration_fills_keys_by_the_same_rule(value, key):
    # The migration carries a frozen copy; a deliberate change to the rule
    # comes with a new migration and breaks this test on purpose.
    migration = importlib.import_module(
        "topobank.properties.migrations.0004_property_category_key"
    )
    assert migration._category_key(value) == key


@pytest.mark.django_db
class TestStoredKey:
    def test_save_sets_the_key_of_a_categorical_value(self):
        prop = PropertyFactory.create(
            name="result", value=" Pass ", surface=SurfaceFactory()
        )
        prop.refresh_from_db()
        assert prop.value_categorical == " Pass "  # stored as typed
        assert prop.category_key == "pass"

    def test_a_numerical_value_has_no_key(self):
        prop = PropertyFactory.create(
            name="thickness", value=2.0, unit="mm", surface=SurfaceFactory()
        )
        prop.refresh_from_db()
        assert prop.category_key is None

    def test_the_key_follows_the_value(self):
        prop = PropertyFactory.create(
            name="result", value="Pass", surface=SurfaceFactory()
        )
        prop.value = "FAIL"
        prop.save()
        prop.refresh_from_db()
        assert prop.category_key == "fail"

        prop.value = 1.5
        prop.save()
        prop.refresh_from_db()
        assert prop.category_key is None

    def test_the_key_follows_the_value_with_update_fields(self):
        prop = PropertyFactory.create(
            name="result", value="Pass", surface=SurfaceFactory()
        )
        prop.value_categorical = "FAIL"
        prop.save(update_fields=["value_categorical"])
        prop.refresh_from_db()
        assert prop.category_key == "fail"

    def test_an_assigned_key_is_overwritten(self):
        prop = PropertyFactory.build(
            name="result", value="Pass", surface=SurfaceFactory()
        )
        prop.category_key = "something else"
        prop.save()
        prop.refresh_from_db()
        assert prop.category_key == "pass"

    @pytest.mark.parametrize("value, text", [(5, "5"), (1.5, "1.5")])
    def test_a_number_stored_as_a_category_has_the_key_of_its_text(self, value, text):
        # import_datasets stores a unitless number this way.
        prop = Property.objects.create(
            surface=SurfaceFactory(), name="grade", value_categorical=value
        )
        prop.refresh_from_db()
        assert (prop.value_categorical, prop.category_key) == (text, text)

    def test_a_copy_has_the_key(self):
        prop = PropertyFactory.create(
            name="result", value="Pass", surface=SurfaceFactory()
        )
        target = SurfaceFactory()
        prop.deepcopy(target)
        assert target.properties.get().category_key == "pass"

    def test_a_categorical_row_without_a_key_is_refused(self):
        surface = SurfaceFactory()
        with pytest.raises(IntegrityError), transaction.atomic():
            Property.objects.bulk_create(
                [Property(surface=surface, name="result", value_categorical="Pass")]
            )
        with pytest.raises(IntegrityError), transaction.atomic():
            Property.objects.bulk_create(
                [
                    Property(
                        surface=surface,
                        name="thickness",
                        value_numerical=1.0,
                        category_key="1.0",
                    )
                ]
            )


@pytest.mark.django_db
class TestRepair:
    def _stale(self):
        surface = SurfaceFactory()
        prop = PropertyFactory.create(name="result", value="Pass", surface=surface)
        PropertyFactory.create(name="grade", value="A", surface=surface)
        PropertyFactory.create(name="thickness", value=2.0, unit="mm", surface=surface)
        # A write that bypasses save().
        Property.objects.filter(pk=prop.pk).update(value_categorical="FAIL")
        return prop

    def test_check_reports_stale_keys_and_changes_nothing(self, capsys):
        prop = self._stale()
        with pytest.raises(CommandError, match="1 stale"):
            call_command("repair_category_keys", "--check")
        assert f"Property {prop.pk}" in capsys.readouterr().out
        prop.refresh_from_db()
        assert prop.category_key == "pass"

    def test_repair_recomputes_stale_keys(self):
        prop = self._stale()
        call_command("repair_category_keys")
        prop.refresh_from_db()
        assert prop.category_key == "fail"
        call_command("repair_category_keys", "--check")

    def test_repair_leaves_a_row_that_changed_meanwhile(self, monkeypatch):
        # Between reading a stale row and repairing it, a save() writes a new
        # value with its key. The repair must not overwrite that key with the
        # one it computed from the old value.
        from topobank.properties.management.commands import repair_category_keys

        prop = self._stale()  # value "FAIL", stale key "pass"

        def key_while_someone_saves(value):
            fresh = Property.objects.get(pk=prop.pk)
            fresh.value = "Maybe"
            fresh.save()
            return category_key(value)

        monkeypatch.setattr(
            repair_category_keys, "category_key", key_while_someone_saves
        )
        call_command("repair_category_keys")

        prop.refresh_from_db()
        assert (prop.value_categorical, prop.category_key) == ("Maybe", "maybe")

    def test_the_migration_fills_the_keys_of_existing_rows(self):
        prop = self._stale()
        migration = importlib.import_module(
            "topobank.properties.migrations.0004_property_category_key"
        )
        # The fill runs on the database being migrated.
        editor = SimpleNamespace(connection=SimpleNamespace(alias="no-such-database"))
        with pytest.raises(Exception, match="no-such-database"):
            migration.fill_category_keys(apps, editor)
        migration.fill_category_keys(apps, SimpleNamespace(connection=connection))
        prop.refresh_from_db()
        assert prop.category_key == "fail"


def test_properties_are_only_written_through_save():
    # category_key is kept in sync by Property.save(). A bulk write of
    # properties would leave it stale; if one is needed, it has to set the key
    # itself and be added to the allowlist here.
    allowed = {
        "properties/migrations/0004_property_category_key.py",
        "properties/management/commands/repair_category_keys.py",
    }
    bulk_write = re.compile(
        r"\bPropert(y|ies)\b.*\.(bulk_create|bulk_update|update)\(", re.IGNORECASE
    )  # the migration's "properties.bulk_update" is allowlisted above
    root = pathlib.Path(topobank.__file__).parent
    offenders = [
        f"{path.relative_to(root)}:{number}: {line.strip()}"
        for path in root.rglob("*.py")
        if str(path.relative_to(root)) not in allowed
        for number, line in enumerate(path.read_text().splitlines(), 1)
        if bulk_write.search(line)
    ]
    assert offenders == []
