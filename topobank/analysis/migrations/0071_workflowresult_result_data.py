"""
The copy of the result file, `stored_result_metadata`, becomes the result,
`result_data`, and results record the size of their result file
(`result_size`).

Result files name the files that parts of the result were written to under the
key `file` now, no longer `__external__`. The copies in the database are
renamed here; result files in storage keep the old key, which
`WorkflowResult.result` renames when it reads them.
"""

from django.db import migrations, models

#: Rows per UPDATE, so that no statement holds locks on the whole table
BATCH_SIZE = 10000


def rename_legacy_file_keys(apps, schema_editor):
    WorkflowResult = apps.get_model("analysis", "WorkflowResult")
    table = schema_editor.quote_name(WorkflowResult._meta.db_table)
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(f"SELECT min(id), max(id) FROM {table}")
        first, last = cursor.fetchone()
        if first is None:
            return
        for start in range(first, last + 1, BATCH_SIZE):
            # The text of a jsonb value writes a key as `"key": `, directly after
            # the `{` of its object or after the `, ` that ends the previous
            # member. Neither can occur inside a string, whose quotes are
            # escaped, so this matches the key `__external__` and nothing else
            # (not a value, nor a key ending in `"__external__`).
            cursor.execute(
                f"""
                UPDATE {table}
                SET result_data = regexp_replace(
                    result_data::text,
                    '(\\{{|, )"__external__":',
                    '\\1"file":',
                    'g'
                )::jsonb
                WHERE id >= %s AND id < %s
                AND result_data IS NOT NULL
                AND result_data::text LIKE '%%"__external__":%%'
                """,
                [start, start + BATCH_SIZE],
            )


class Migration(migrations.Migration):
    # Each batch commits on its own
    atomic = False

    dependencies = [
        ("analysis", "0070_workflowresult_stored_result_metadata"),
    ]

    operations = [
        migrations.RenameField(
            model_name="workflowresult",
            old_name="stored_result_metadata",
            new_name="result_data",
        ),
        migrations.AddField(
            model_name="workflowresult",
            name="result_size",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        # The reverse leaves the key `file`, which the code before this
        # migration does not read from the copies, but the card endpoints of
        # that time find the series files by their names
        migrations.RunPython(
            rename_legacy_file_keys, migrations.RunPython.noop, elidable=True
        ),
    ]
