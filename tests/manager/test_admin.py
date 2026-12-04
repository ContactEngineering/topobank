from topobank.manager.admin import TopographyAdmin
from topobank.manager.models import Topography


def test_the_derived_file_references_are_read_only_in_the_admin():
    """They are written by processing only, and a `save()` of the change form
    drops them anyway; editable, each would render a select over every
    manifest or folder."""
    assert set(Topography._DERIVED_FIELDS) <= set(TopographyAdmin.readonly_fields)
