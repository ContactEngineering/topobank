from django.core.management.base import BaseCommand, CommandError

from topobank.properties.categories import category_key
from topobank.properties.models import Property

BATCH_SIZE = 2000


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
        stale = 0
        batch = []
        rows = Property.objects.only("pk", "value_categorical", "category_key")
        for prop in rows.iterator(chunk_size=BATCH_SIZE):
            key = (
                None
                if prop.value_categorical is None
                else category_key(prop.value_categorical)
            )
            if prop.category_key == key:
                continue
            stale += 1
            if check:
                self.stdout.write(
                    f"Property {prop.pk}: key is {prop.category_key!r}, "
                    f"should be {key!r}"
                )
                continue
            prop.category_key = key
            batch.append(prop)
            if len(batch) >= BATCH_SIZE:
                Property.objects.bulk_update(batch, ["category_key"])
                batch = []
        if batch:
            Property.objects.bulk_update(batch, ["category_key"])

        if check and stale:
            raise CommandError(f"{stale} stale category key(s).")
        self.stdout.write(
            "No stale category keys."
            if not stale
            else f"Repaired {stale} stale category key(s)."
        )
