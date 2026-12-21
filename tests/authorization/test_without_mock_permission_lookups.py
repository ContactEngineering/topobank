"""
`without_mock_permission_lookups` leaves out the lookups of the test
permission backend, and nothing else: in particular not a query for datasets
that joins the permission tables.
"""

import pytest
from django.contrib.auth.models import Group
from django.db import connection
from django.test.utils import CaptureQueriesContext

from topobank.authorization import get_anonymous_user
from topobank.manager.models import Surface
from topobank.testing.factories import SurfaceFactory, UserFactory
from topobank.testing.utils import without_mock_permission_lookups


@pytest.fixture
def user_in_a_group():
    user = UserFactory()
    user.groups.add(Group.objects.create(name="a group"))
    get_anonymous_user()  # created on first use, which is not a lookup
    return user


@pytest.mark.django_db
def test_the_permission_lookups_are_left_out(user_in_a_group):
    surface = SurfaceFactory(created_by=user_in_a_group)
    permissions = Surface.objects.get(pk=surface.pk).permissions

    with CaptureQueriesContext(connection) as context:
        permissions.get_for_user(user_in_a_group)

    # All of them: the user's permissions (also the anonymous user's, which
    # needs the anonymous user), the user's groups, the organizations' ones
    assert len(context.captured_queries) >= 4
    assert without_mock_permission_lookups(context) == []


@pytest.mark.django_db
def test_a_dataset_query_joining_the_permission_tables_is_kept(user_in_a_group):
    """For a user in a group, `filter_queryset` joins the permissions of the
    organizations into the query for the datasets itself."""
    SurfaceFactory(created_by=user_in_a_group)
    backend = type(Surface.objects.first().permissions)

    with CaptureQueriesContext(connection) as context:
        list(backend.filter_queryset(Surface.objects.all(), user_in_a_group, "view"))

    kept = without_mock_permission_lookups(context)
    assert len(kept) == 1
    assert '"authorization_organizationpermission"' in kept[0]
    assert kept[0].startswith('SELECT DISTINCT "manager_surface"."id"')


def test_a_prefetch_of_user_permissions_is_kept():
    """A real backend answers from a prefetch, which looks up by ``IN``."""

    class Captured:
        captured_queries = [
            {
                "sql": 'SELECT "authorization_userpermission"."id", '
                '"authorization_userpermission"."parent_id" '
                'FROM "authorization_userpermission" '
                'WHERE "authorization_userpermission"."parent_id" IN (1, 2)'
            },
            {
                "sql": 'SELECT "manager_surface"."id", (SELECT U0."id" FROM '
                '"auth_group" U0 LIMIT 1) AS "g" FROM "manager_surface"'
            },
        ]

    assert len(without_mock_permission_lookups(Captured)) == 2
