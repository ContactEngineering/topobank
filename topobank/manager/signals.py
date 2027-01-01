import logging

from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete
from django.dispatch import receiver

from ..authorization import get_permission_model
from ..files.models import (
    Manifest,
    ManifestSet,
    folder_deletion,
    lock_archives,
    upload_confirmed,
)
from .models import Surface, Topography
from .zip_model import ZipContainer

_log = logging.getLogger(__name__)

# Fields that contribute to the full-text search document. Saves that only
# touch other fields (e.g. task state updates) do not trigger a re-index.
_SURFACE_SEARCH_FIELDS = {"name", "description", "created_by"}
_TOPOGRAPHY_SEARCH_FIELDS = {"name", "description", "created_by"}


def _modify_dataset(topography, surface_id):
    """Record that the dataset `surface_id` was modified by a change of its
    measurement `topography`, unless that is marked for deletion: the dataset
    was modified when it was marked, and deleting it for good (which removes
    its tags first), as the custodian does days later, changes nothing anybody
    sees."""
    if Topography.all_objects.filter(
        pk=topography.pk, deleted_at__isnull=True
    ).exists():
        Surface.measurements_modified(surface_id)


@receiver(pre_delete, sender=Topography)
def pre_delete_topography(sender, instance, using, **kwargs):
    # Lock the dataset, then the measurement, before anything else touches
    # the measurement's row: removing its files sets its file references to
    # NULL, the dataset's version is incremented afterwards (see
    # `topobank.analysis.signals`) and its search vector updated
    # (`update_search_vector_on_topography_delete`). Taking the locks in the
    # order every other writer takes them (reorders, moves, soft deletions)
    # keeps a deletion from deadlocking with them. Django deletes in a
    # transaction, also for querysets and cascades.
    surface = instance._lock_with_dataset()
    if surface is not None:
        # The dataset the row is in, which may differ from the one cached on a
        # stale instance: what the deletion does next refers to this one
        instance.surface = surface
        # Removing a measurement modifies its dataset
        _modify_dataset(instance, surface.pk)
    instance.remove_files()


@receiver(folder_deletion, sender=ManifestSet)
@receiver(pre_delete, sender=ManifestSet)
def lock_measurement_of_derived_folder(sender, instance, using, **kwargs):
    """Lock the measurement whose derived folder is deleted before the files in
    it, which are locked after this (`pre_delete_manifest`; Django sends the
    signals of a folder before those of its files). Rerunning a processing step
    takes them in that order: it locks the measurement and then moves the files
    of the other steps to the new folder (`Topography._attach_derived`).

    A folder deleted by itself (`folder_deletion`) is locked so before its
    files are looked up: the files a rerun has moved by then are no longer in
    it, and stay. Where the folder is deleted with something else (a cascade,
    a query), which sends only `pre_delete`, they are deleted with it."""
    list(
        Topography.all_objects.using(using)
        .select_for_update()
        .filter(derived_id=instance.pk)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


@receiver(post_delete, sender=Surface)
def post_delete_surface(sender, instance, using, **kwargs):
    # Delete permission set, which triggers deletion of all other associated data.
    # Needs to be in post_delete to avoid recursion.
    instance.permissions.delete()


#
# Full-text search index maintenance: keep `Surface.search_vector` up to date
# whenever searchable content changes. `update_search_vector` performs a plain
# queryset update, so these handlers do not recurse.
#


def _searchable_fields_changed(update_fields, searchable_fields):
    """True if a save may have modified fields in the search document."""
    return update_fields is None or bool(set(update_fields) & searchable_fields)


@receiver(post_save, sender=Surface)
def update_surface_search_vector(sender, instance, created, update_fields, **kwargs):
    if created or _searchable_fields_changed(update_fields, _SURFACE_SEARCH_FIELDS):
        instance.update_search_vector()


@receiver(post_save, sender=Topography)
def update_search_vector_on_topography_save(
    sender, instance, created, update_fields, **kwargs
):
    if created or _searchable_fields_changed(
        update_fields, _TOPOGRAPHY_SEARCH_FIELDS
    ):
        _update_parent_search_vector(instance, persisted=True)


@receiver(post_delete, sender=Topography)
def update_search_vector_on_topography_delete(sender, instance, using, **kwargs):
    # The row is gone; `pre_delete_topography` set the dataset it was in
    _update_parent_search_vector(instance, persisted=False)


def _update_parent_search_vector(topography, persisted):
    """Index the dataset of `topography` anew. With `persisted`, the dataset
    the row is in, not the one cached on the instance, which may be stale: a
    stale dataset is no dataset this change concerns, and updating it would
    lock it out of order (see `Topography._lock_with_dataset`). Returns the id
    of the dataset."""
    surface_id = None
    if persisted:
        surface_id = (
            Topography.all_objects.filter(pk=topography.pk)
            .values_list("surface_id", flat=True)
            .first()
        )
    if surface_id is None:
        surface_id = topography.surface_id
    surface = Surface.all_objects.filter(pk=surface_id).first()
    if surface is not None:
        # None where the dataset is deleted along with its measurements
        surface.update_search_vector()
    return surface_id


@receiver(m2m_changed, sender=Surface.tags.through)
def update_search_vector_on_surface_tags_change(
    sender, instance, action, reverse, **kwargs
):
    if action in ("post_add", "post_remove", "post_clear") and not reverse:
        instance.update_search_vector()


@receiver(m2m_changed, sender=Topography.tags.through)
def update_search_vector_on_topography_tags_change(
    sender, instance, action, reverse, **kwargs
):
    if action in ("post_add", "post_remove", "post_clear") and not reverse:
        surface_id = _update_parent_search_vector(instance, persisted=True)
        # Tagging a measurement modifies the dataset it is in
        _modify_dataset(instance, surface_id)


@receiver(pre_delete, sender=ZipContainer)
def pre_delete_zip_container(sender, instance, using, **kwargs):
    """Lock the container's archives before its row is deleted (see
    `lock_archives`): those the row has, which a stale instance need not know.
    Whoever deletes several containers locks the archives of all of them first."""
    lock_archives(ZipContainer._base_manager.filter(pk=instance.pk), using)


@receiver(post_delete, sender=ZipContainer)
def post_delete_zip_container(sender, instance, **kwargs):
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


@receiver(upload_confirmed, sender=Manifest)
def process_confirmed_upload(sender, manifest, processed_by=None, **kwargs):
    """Start processing the measurements of a data file whose upload was just
    confirmed, in the confirming transaction (see `uploads`). What was
    dispatched is left on the instance, for `confirm_and_dispatch`.

    A measurement that confirmed the file while processing it
    (`processed_by`) is not dispatched: that would process the file twice."""
    from .uploads import dispatch_processing

    manifest.dispatched_on_confirmation = dispatch_processing(
        manifest, exclude=() if processed_by is None else (processed_by,)
    )
