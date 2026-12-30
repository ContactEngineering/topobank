"""
Fill the plain foreign keys from the generic relations, and remove these and the
other unused fields from the model. Their columns stay in the database for the
version of the code before this one, and are dropped in a later release.
"""

from django.conf import settings
from django.db import migrations, models
from django.db.models.functions import Cast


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


def fill_generic_relations(apps, schema_editor):
    """
    Fill the generic relations of notifications sent since from the plain
    foreign keys: before this app, every notification had an actor.
    """
    Notification = apps.get_model("notifications", "Notification")
    ContentType = apps.get_model("contenttypes", "ContentType")
    using = schema_editor.connection.alias

    def content_type(label):
        app_label, model = label.lower().split(".")
        return ContentType.objects.using(using).get_or_create(
            app_label=app_label, model=model
        )[0]

    def as_text(column):
        return Cast(column, models.CharField(max_length=255))

    notifications = Notification.objects.using(using)
    without_actor = notifications.filter(actor_content_type=None)
    without_actor.filter(actor__isnull=False).update(
        actor_content_type=content_type(settings.AUTH_USER_MODEL),
        actor_object_id=as_text("actor_id"),
    )
    # The site stood in for a missing actor
    without_actor.update(
        actor_content_type=content_type("sites.Site"),
        actor_object_id=str(getattr(settings, "SITE_ID", 1)),
    )
    notifications.filter(target_content_type=None, surface__isnull=False).update(
        target_content_type=content_type("manager.Surface"),
        target_object_id=as_text("surface_id"),
    )


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0002_plain_links"),
    ]

    operations = [
        migrations.RunPython(fill_links, fill_generic_relations),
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
