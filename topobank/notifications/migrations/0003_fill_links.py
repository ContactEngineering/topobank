"""
Fill the plain foreign keys from the generic relations, and remove these and the
other unused fields from the model. Their columns stay in the database for the
version of the code before this one, and are dropped in a later release.
"""

from django.conf import settings
from django.db import migrations


def fill_links(apps, schema_editor):
    Notification = apps.get_model("notifications", "Notification")
    ContentType = apps.get_model("contenttypes", "ContentType")
    User = apps.get_model(settings.AUTH_USER_MODEL)
    Surface = apps.get_model("manager", "Surface")
    Topography = apps.get_model("manager", "Topography")

    quote = schema_editor.quote_name

    def fill(column, relation, model, value):
        # The ids are compared as text: those of the generic relations are
        # text, and nothing guarantees that they are numbers
        content_type = (
            ContentType.objects.using(schema_editor.connection.alias)
            .filter(app_label=model._meta.app_label, model=model._meta.model_name)
            .first()
        )
        if content_type is None:
            return
        table = quote(Notification._meta.db_table)
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE {table} SET {quote(column)} = o.{quote(value)} "
                f"FROM {quote(model._meta.db_table)} o "
                f"WHERE {table}.{quote(relation + '_content_type_id')} = %s "
                f"AND {table}.{quote(relation + '_object_id')} = CAST(o.id AS text)",
                [content_type.pk],
            )

    fill("actor_id", "actor", User, "id")
    fill("surface_id", "target", Surface, "id")
    # A notification about a measurement links to its dataset
    fill("surface_id", "target", Topography, "surface_id")


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0002_plain_links"),
    ]

    operations = [
        migrations.RunPython(fill_links, migrations.RunPython.noop),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="notification", name=name)
                for name in (
                    "actor_content_type",
                    "actor_object_id",
                    "target_content_type",
                    "target_object_id",
                    "action_object_content_type",
                    "action_object_object_id",
                    "public",
                    "deleted",
                    "emailed",
                    "data",
                )
            ],
        ),
    ]
