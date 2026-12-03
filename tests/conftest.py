#
# Common settings and fixtures used with pytest
#

import topobank.testing.fixtures  # noqa: F401, F403
from topobank.testing.fixtures import *  # noqa: F401, F403


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_django_cache():
    """Keep cache-held state (e.g. the custodian's protected rows) per test."""
    from django.core.cache import cache

    cache.clear()
    yield
    cache.clear()
