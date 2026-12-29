import logging

from django.db.models import OuterRef, Subquery
from django.db.models.signals import m2m_changed, post_delete, pre_delete
from django.dispatch import receiver
from django.utils import timezone

from ..authorization import get_permission_model
from ..files.models import ManifestSet, lock_archives
from ..manager.models import Surface, Topography, measurements_changed
from .models import WorkflowResult, WorkflowResultSurface
from .zip_model import ResultZipContainer

_log = logging.getLogger(__name__)


@receiver(pre_delete, sender=ResultZipContainer)
def pre_delete_result_zip_container(sender, instance, using, **kwargs):
    """Lock the container's archives before its row is deleted (see
    `lock_archives`): those the row has, which a stale instance need not know.
    Whoever deletes several containers locks the archives of all of them first."""
    lock_archives(ResultZipContainer._base_manager.filter(pk=instance.pk), using)


@receiver(post_delete, sender=ResultZipContainer)
def post_delete_result_zip_container(sender, instance, **kwargs):
    """
    Delete the archive of a ZIP container together with the container.

    The `manifest` foreign key is SET_NULL, so deleting the container does not
    by itself remove the archive. Deleting the permission set the container owns
    cascades to the manifest, whose own `pre_delete` handler removes the file
    from storage. Has to happen in `post_delete` to avoid recursing back into
    the container through its own (cascading) permissions field.
    """
    if instance.permissions_id is None:
        return
    try:
        instance.permissions.delete()
    except get_permission_model().DoesNotExist:
        # Already gone, nothing to do
        pass


@receiver(post_delete, sender=WorkflowResult)
def post_delete_analysis(sender, instance, **kwargs):
    """
    Delete the analysis instance, including its associated task and storage files.

    This method performs the following steps:
    1. Cancels the task if it is currently running.
    2. Deletes the database entry for the analysis instance.

    Parameters
    ----------
    *args : tuple
        Variable length argument list.
    **kwargs : dict
        Arbitrary keyword arguments.
    """
    # Cancel task (if running)
    instance.cancel_task()

    # Delete permission set, which triggers deletion of all other associated data.
    # Needs to be in post_delete to avoid recursion.
    if instance.permissions_id is not None:
        try:
            instance.permissions.delete()
        except get_permission_model().DoesNotExist:
            # This permissions set may have been deleted when analysis was deleted in
            # pre_delete_topography. This happens when a surface is deleted, which
            # trigger pre_delete_topography and this triggers pre_delete_analysis twice
            pass
    elif instance.folder_id is not None:
        try:
            instance.folder.delete()
        except ManifestSet.DoesNotExist:
            pass


@receiver(m2m_changed, sender=WorkflowResult.surfaces.through)
def record_surface_data_versions(sender, instance, action, pk_set, **kwargs):
    """The surfaces added to a result's surface set are recorded with their
    data versions as they are now (see `WorkflowResultSurface.data_version`).
    Only from the result's side: `instance` is a result."""
    if action != "post_add" or not isinstance(instance, WorkflowResult) or not pk_set:
        return
    WorkflowResultSurface.objects.filter(
        workflowresult=instance, surface_id__in=pk_set, data_version__isnull=True
    ).update(
        data_version=Subquery(
            Surface.all_objects.filter(pk=OuterRef("surface_id")).values(
                "data_version"
            )[:1]
        )
    )


@receiver(pre_delete, sender=Surface)
def pre_delete_surface(sender, instance, **kwargs):
    """A result over a set of datasets loses its link to a dataset deleted for
    good, and with it the version recorded for it, so that the versions of the
    others would leave it current. It is marked out of date instead, before
    the links go, in the transaction that deletes them; the custodian deletes
    it unless it is named (see `deprecation_time`)."""
    WorkflowResult.objects.filter(
        pk__in=WorkflowResultSurface.objects.filter(surface=instance).values(
            "workflowresult_id"
        ),
        deprecation_time__isnull=True,
    ).update(deprecation_time=timezone.now())


@receiver(pre_delete, sender=Topography)
def pre_delete_topography(sender, instance, **kwargs):
    """A measurement deleted from a dataset outdates the dataset's analyses (see
    `Surface.bump_data_version`), in the transaction that deletes it. Its own
    analyses are deleted with it (`WorkflowResult.subject_topography`).

    The dataset is the one the row is in, which may differ from the one cached
    on a stale `instance`."""
    _log.debug(
        f"Measurement {instance} was deleted: Incrementing the data version of its "
        "dataset..."
    )
    surface_id = (
        Topography.all_objects.filter(pk=instance.pk)
        .values_list("surface_id", flat=True)
        .first()
    )
    Surface.bump_data_version(
        instance.surface_id if surface_id is None else surface_id
    )


@receiver(measurements_changed, sender=Topography)
def outdate_surface_analyses(sender, surface, **kwargs):
    """A measurement of `surface` was soft-deleted or restored: the dataset's
    analyses (averages over its measurements) are out of date, and so are
    those of sets that include it. Its data version is incremented in the
    transaction of the change; a later restore, or deleting again, is a
    change of its own, so that no result is lost."""
    Surface.bump_data_version(surface.pk)
