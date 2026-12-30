"""
Columns for the plain foreign keys, next to the generic relations.

The version of the code before this one keeps reading and writing the table
during the deployment, and after a rollback. It does not know the new columns,
which are therefore optional, and this version does not write the ones that the
next migration removes from the model, which therefore get a default in the
database or may be empty.

Neither version knows all foreign keys of the table, so that Django does not
delete or empty all rows that refer to something deleted. The database does.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

ORGANIZATION_MODEL = getattr(
    settings, "TOPOBANK_ORGANIZATION_MODEL", "organizations.Organization"
)

ON_DELETE = {
    "recipient_id": "CASCADE",
    "surface_id": "CASCADE",
    "actor_id": "SET NULL",
    "organization_id": "SET NULL",
    "actor_organization_id": "SET NULL",
    "actor_content_type_id": "SET NULL",
    "target_content_type_id": "SET NULL",
    "action_object_content_type_id": "SET NULL",
}


def set_on_delete(apps, schema_editor, rules=ON_DELETE):
    """Recreate the foreign keys, under their names, with `rules`."""
    quote = schema_editor.quote_name
    connection = schema_editor.connection
    table = apps.get_model("notifications", "Notification")._meta.db_table
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, table)
    for name, constraint in constraints.items():
        if not constraint["foreign_key"]:
            continue
        (column,) = constraint["columns"]
        to_table, to_column = constraint["foreign_key"]
        rule = rules.get(column)
        schema_editor.execute(
            f"ALTER TABLE {quote(table)} DROP CONSTRAINT {quote(name)}, "
            f"ADD CONSTRAINT {quote(name)} FOREIGN KEY ({quote(column)}) "
            f"REFERENCES {quote(to_table)} ({quote(to_column)}) "
            + (f"ON DELETE {rule} " if rule else "")
            + "DEFERRABLE INITIALLY DEFERRED"
        )


def reset_on_delete(apps, schema_editor):
    set_on_delete(apps, schema_editor, rules={})


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0001_squashed"),
        # Any with the tables of datasets and measurements would do
        ("manager", "0079_backfill_owned_by"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        migrations.swappable_dependency(ORGANIZATION_MODEL),
    ]

    operations = [
        migrations.AlterField(
            model_name="notification",
            name="public",
            field=models.BooleanField(db_default=True, db_index=True, default=True),
        ),
        migrations.AlterField(
            model_name="notification",
            name="deleted",
            field=models.BooleanField(db_default=False, db_index=True, default=False),
        ),
        migrations.AlterField(
            model_name="notification",
            name="emailed",
            field=models.BooleanField(db_default=False, db_index=True, default=False),
        ),
        migrations.AlterField(
            model_name="notification",
            name="actor_content_type",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="notify_actor",
                to="contenttypes.contenttype",
            ),
        ),
        migrations.AlterField(
            model_name="notification",
            name="actor_object_id",
            field=models.CharField(max_length=255, null=True),
        ),
        migrations.AddField(
            model_name="notification",
            name="actor",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="notification",
            name="actor_organization",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=ORGANIZATION_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="notification",
            name="organization",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=ORGANIZATION_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="notification",
            name="surface",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="manager.surface",
            ),
        ),
        migrations.RunPython(set_on_delete, reset_on_delete),
    ]
