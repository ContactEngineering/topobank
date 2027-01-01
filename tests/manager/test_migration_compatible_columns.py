"""The version of the code before 1.79.0 runs on the migrated database during a
deployment and after a rollback: what it reads has to be there, and what it does
not write has to have a default."""

import pytest
from django.db import connection


@pytest.mark.django_db
@pytest.mark.parametrize(
    "table, column, default",
    [
        ("manager_topography", "data_changed", "true"),
        ("manager_surface", "data_version", "1"),
    ],
)
def test_column_has_a_default_in_the_database(table, column, default):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_name = %s AND column_name = %s",
            [table, column],
        )
        assert cursor.fetchone() == (default,)
