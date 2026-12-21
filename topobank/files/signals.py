from django.db import transaction
from django.db.models import CASCADE, DO_NOTHING
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from .models import Manifest, _delete_from_storage


def _lock_referrers(pk, using):
    """Lock the rows whose reference to manifest `pk` its deletion clears.

    Django clears them (`SET_NULL` and the like) after `pre_delete`, so a
    deletion that locked the manifest first would then wait for them, while
    whoever deletes such a row holds it and waits for the manifest: the
    container whose `post_delete` deletes its archive does. Taking them first
    gives both the same order. The lock is the one the clearing update takes.
    """
    for relation in Manifest._meta.related_objects:
        if relation.on_delete in (CASCADE, DO_NOTHING):
            # Deleted with the manifest, or not touched
            continue
        list(
            relation.related_model._base_manager.using(using)
            .select_for_update(no_key=True)
            .filter(**{relation.field.name: pk})
            .order_by("pk")
            .values_list("pk", flat=True)
        )


@receiver(pre_delete, sender=Manifest)
def pre_delete_manifest(sender, instance, using, **kwargs):
    # File must be deleted in signal, as the delete method is not triggered in a CASCADE
    # delete. The file deleted is the one the row references as it is deleted,
    # read under the row's lock, which a replacement takes too (`_store_replacing`),
    # not the one this instance was loaded with: a replacement published in
    # between would otherwise be left behind. It is deleted once the deletion is
    # committed. Nothing is saved: the row is about to be deleted. The rows
    # that reference the manifest are locked before it (`_lock_referrers`).
    _lock_referrers(instance.pk, using)
    current = (
        Manifest.objects.using(using)
        .select_for_update()
        .filter(pk=instance.pk)
        .values_list("file", flat=True)
        .first()
    )
    if current:
        transaction.on_commit(lambda: _delete_from_storage({current}), using=using)
