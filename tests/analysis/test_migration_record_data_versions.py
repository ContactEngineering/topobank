"""The backfill of the data versions existing results were computed for
(`analysis/0072_record_data_versions`, #1469).

The rows are created at the latest state, the database is taken back to before
the backfill, the legacy state (`deprecation_time`, `data_changed`) is set, and
the backfill is run on it.
"""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from topobank.analysis.models import WorkflowResult
from topobank.testing.factories import (
    SurfaceFactory,
    Topography1DFactory,
    UserFactory,
)

BEFORE = [("analysis", "0071_workflowresult_data_versions")]
BACKFILL = [("analysis", "0072_record_data_versions")]


def _migrate(targets):
    executor = MigrationExecutor(connection)
    executor.migrate(targets)
    return MigrationExecutor(connection).loader.project_state(targets).apps


@pytest.mark.django_db(transaction=True)
def test_record_data_versions(test_workflow):
    user = UserFactory()

    def result(**subject):
        return WorkflowResult.objects.create(
            workflow_name=test_workflow.name,
            kwargs=test_workflow.clean_kwargs(None),
            created_by=user,
            task_state=WorkflowResult.SUCCESS,
            task_start_time=timezone.now(),
            **subject,
        )

    # A dataset with a measurement in its current state, and one whose change
    # was not announced yet
    calm = SurfaceFactory(created_by=user)
    calm_topo = Topography1DFactory(surface=calm)
    changed = SurfaceFactory(created_by=user)
    changed_topo = Topography1DFactory(surface=changed)
    deleted_topo = Topography1DFactory(surface=calm, name="deleted")

    current_topo_result = result(subject_topography=calm_topo)
    deprecated_topo_result = result(subject_topography=calm_topo)
    current_surface_result = result(subject_surface=calm)
    changed_topo_result = result(subject_topography=changed_topo)
    changed_surface_result = result(subject_surface=changed)
    deleted_topo_result = result(subject_topography=deleted_topo)
    deprecated_surface_result = result(subject_surface=calm)
    mixed_set_result = result()
    mixed_set_result.surfaces.set([calm, changed])
    tag_like_result = result()  # no subject recorded

    try:
        apps = _migrate(BEFORE)
        Topography = apps.get_model("manager", "Topography")
        Surface = apps.get_model("manager", "Surface")
        Result = apps.get_model("analysis", "WorkflowResult")
        Through = apps.get_model("analysis", "WorkflowResultSurface")

        # The legacy state: no versions recorded; versions other than 1, to
        # tell copied ones from defaults
        Result.objects.update(subject_data_version=None)
        Through.objects.update(data_version=None)
        Topography.objects.update(
            data_version=3, data_changed_at=None, data_changed=False
        )
        Surface.objects.update(data_version=5, data_changed_at=None)
        Topography.objects.filter(pk=changed_topo.pk).update(data_changed=True)
        Topography.objects.filter(pk=deleted_topo.pk).update(deleted_at=timezone.now())
        Result.objects.filter(
            pk__in=[deprecated_topo_result.pk, deprecated_surface_result.pk]
        ).update(deprecation_time=timezone.now())

        apps = _migrate(BACKFILL)
        Topography = apps.get_model("manager", "Topography")
        Surface = apps.get_model("manager", "Surface")
        Result = apps.get_model("analysis", "WorkflowResult")
        Through = apps.get_model("analysis", "WorkflowResultSurface")

        def version(r):
            return Result.objects.get(pk=r.pk).subject_data_version

        # Current results get their subject's version, also of a soft-deleted
        # subject, so that restoring it keeps them
        assert version(current_topo_result) == 3
        assert version(current_surface_result) == 5
        assert version(deleted_topo_result) == 3
        # Deprecated ones, and those of an unannounced change and of its
        # dataset, get 0, which no data has
        assert version(deprecated_topo_result) == 0
        assert version(deprecated_surface_result) == 0
        assert version(changed_topo_result) == 0
        assert version(changed_surface_result) == 0
        # A result without a subject records none
        assert version(tag_like_result) is None
        # A surface set: per surface
        assert dict(
            Through.objects.filter(workflowresult_id=mixed_set_result.pk).values_list(
                "surface_id", "data_version"
            )
        ) == {calm.pk: 5, changed.pk: 0}
        # The unannounced change is dated now, for the custodian's delay
        assert Topography.objects.get(pk=changed_topo.pk).data_changed_at is not None
        assert Surface.objects.get(pk=changed.pk).data_changed_at is not None
        assert Topography.objects.get(pk=calm_topo.pk).data_changed_at is None
        assert Surface.objects.get(pk=calm.pk).data_changed_at is None
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    # Out of date as the application sees it
    outdated = set(
        WorkflowResult.objects.filter(WorkflowResult.outdated_q()).values_list(
            "pk", flat=True
        )
    )
    assert outdated == {
        deprecated_topo_result.pk,
        deprecated_surface_result.pk,
        changed_topo_result.pk,
        changed_surface_result.pk,
        mixed_set_result.pk,
    }
