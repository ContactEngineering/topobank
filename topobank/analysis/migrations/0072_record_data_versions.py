from django.db import migrations
from django.db.models import OuterRef, Subquery
from django.utils import timezone


def record_data_versions(apps, schema_editor):
    """Record the data versions existing results were computed for.

    A current result (`deprecation_time` null) gets the versions its subject
    has now, so that nothing is out of date after the migration that was not
    before. A deprecated one gets version 0, which no data has: it stays out of
    date, and the custodian deletes it on the schedule of its
    `deprecation_time`. So do the results of a measurement whose change was not
    announced yet (`data_changed`), and those of its dataset: the inspection
    that would have announced it no longer does. Their subjects' data is
    recorded as changed now (`data_changed_at`), from when the custodian counts
    the delay before deleting them.
    """
    WorkflowResult = apps.get_model("analysis", "WorkflowResult")
    WorkflowResultSurface = apps.get_model("analysis", "WorkflowResultSurface")
    Topography = apps.get_model("manager", "Topography")
    Surface = apps.get_model("manager", "Surface")

    now = timezone.now()
    unannounced = Topography.objects.filter(data_changed=True)
    unannounced.update(data_changed_at=now)
    Surface.objects.filter(
        pk__in=unannounced.values("surface_id")
    ).update(data_changed_at=now)

    def version_of(model, column):
        return Subquery(
            model.objects.filter(pk=OuterRef(column)).values("data_version")[:1]
        )

    current = WorkflowResult.objects.filter(deprecation_time__isnull=True)
    current.filter(subject_topography__isnull=False).exclude(
        subject_topography__data_changed=True
    ).update(subject_data_version=version_of(Topography, "subject_topography_id"))
    current.filter(subject_surface__isnull=False).exclude(
        subject_surface__in=unannounced.values("surface_id")
    ).update(subject_data_version=version_of(Surface, "subject_surface_id"))
    WorkflowResult.objects.filter(
        subject_data_version__isnull=True
    ).exclude(subject_topography__isnull=True, subject_surface__isnull=True).update(
        subject_data_version=0
    )

    WorkflowResultSurface.objects.filter(
        workflowresult__deprecation_time__isnull=True
    ).exclude(surface__in=unannounced.values("surface_id")).update(
        data_version=version_of(Surface, "surface_id")
    )
    WorkflowResultSurface.objects.filter(data_version__isnull=True).update(
        data_version=0
    )


class Migration(migrations.Migration):
    dependencies = [
        ("analysis", "0071_workflowresult_data_versions"),
        ("manager", "0096_data_versions_of_surfaces"),
    ]

    operations = [
        migrations.RunPython(record_data_versions, migrations.RunPython.noop),
    ]
