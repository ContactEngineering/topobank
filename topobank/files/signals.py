from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from .models import Manifest, _delete_from_storage


@receiver(pre_delete, sender=Manifest)
def pre_delete_manifest(sender, instance, using, **kwargs):
    # File must be deleted in signal, as the delete method is not triggered in a CASCADE
    # delete. The file deleted is the one the row references as it is deleted,
    # read under the row's lock, which a replacement takes too (`_store_replacing`),
    # not the one this instance was loaded with: a replacement published in
    # between would otherwise be left behind. It is deleted once the deletion is
    # committed. Nothing is saved: the row is about to be deleted. The
    # manifest is locked before the rows that reference it, whose reference
    # Django clears after this: the order in which confirming an upload takes
    # them (`confirm_upload`, which starts the processing of the measurement),
    # and deleting a measurement or a container (`lock_manifests`).
    current = (
        Manifest.objects.using(using)
        .select_for_update()
        .filter(pk=instance.pk)
        .values_list("file", flat=True)
        .first()
    )
    if current:
        transaction.on_commit(lambda: _delete_from_storage({current}), using=using)
