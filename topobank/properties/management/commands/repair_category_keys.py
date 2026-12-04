from django.core.management.base import BaseCommand, CommandError

from topobank.properties.categories import category_key
from topobank.properties.models import Property

CHUNK_SIZE = 2000


class Command(BaseCommand):
    help = (
        "Recompute Property.category_key from value_categorical and fix the "
        "rows where the stored key differs. Property.save() keeps the key in "
        "sync; this repairs rows written another way, and recomputes every "
        "key after a change to the category_key function."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--check",
            action="store_true",
            help="Report the stale keys without changing them; fail if any.",
        )

    def handle(self, *args, **options):
        check = options["check"]
        stale = repaired = 0
        rows = Property.objects.only("pk", "value_categorical", "category_key")
        for prop in rows.iterator(chunk_size=CHUNK_SIZE):
            value = prop.value_categorical
            key = None if value is None else category_key(value)
            if prop.category_key == key:
                continue
            stale += 1
            if check:
                self.stdout.write(
                    f"Property {prop.pk}: key is {prop.category_key!r}, "
                    f"should be {key!r}"
                )
                continue
            # Only where the value is still the one the key was computed
            # from: a save() in between has already written the right key for
            # its new value, and must not be overwritten with this one.
            unchanged = (
                Property.objects.filter(pk=prop.pk, value_categorical__isnull=True)
                if value is None
                else Property.objects.filter(pk=prop.pk, value_categorical=value)
            )
            repaired += unchanged.update(category_key=key)

        if check:
            if stale:
                raise CommandError(f"{stale} stale category key(s).")
            self.stdout.write("No stale category keys.")
        elif not stale:
            self.stdout.write("No stale category keys.")
        else:
            self.stdout.write(f"Repaired {repaired} stale category key(s).")
            if repaired < stale:
                self.stdout.write(
                    f"{stale - repaired} changed while this ran and were left "
                    "to the save that changed them."
                )
