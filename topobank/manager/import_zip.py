import logging
import zipfile
import zlib
from typing import Optional

import yaml
from django.core.files import File
from django.db import transaction
from django.utils.timezone import now
from topobank_file_processing.data_history import (
    normalize_data_history,
    normalize_processing_steps,
)

from ..authorization import get_permission_model
from ..files.models import Manifest
from ..files.upload import (
    format_bytes_binary,
    max_attachments_per_surface,
    max_container_import_bytes,
    max_measurements_per_import,
    max_surfaces_per_import,
    max_upload_bytes,
    storage_content_type,
)
from ..files.utils import is_folder_filename
from .container_schema import (
    CONTAINER_METADATA_FILENAME,
    LEGACY_METADATA_FILENAME,
    AttachmentMeta,
    ContainerMeta,
    TopographyMeta,
)
from .models import Surface, Tag, Topography
from .storage import delete_keys

_log = logging.getLogger(__name__)

#: Ceiling on the size of the metadata file of a container
MAX_METADATA_BYTES = 10 * 1024**2


def load_container_metadata(surface_zip, unsafe_yaml_loader=False) -> ContainerMeta:
    """
    Load and validate the metadata of a surface container.

    The canonical metadata file is ``index.json``. For backward compatibility
    with archives produced by older versions of TopoBank, a legacy ``meta.yml``
    file is accepted as a fallback. In both cases the metadata is validated
    against (and returned as) a :class:`ContainerMeta` instance.

    Parameters
    ----------
    surface_zip : zipfile.ZipFile
        The container archive.
    unsafe_yaml_loader : bool, optional
        If True, use an unsafe YAML loader when reading the legacy ``meta.yml``.
        This can execute malicious code contained in the YAML file and should be
        used with caution. (Default: False)

    Returns
    -------
    ContainerMeta
        The validated container metadata.
    """
    name = _metadata_filename(surface_zip)
    info = surface_zip.getinfo(name)
    check_readable(info)
    size = info.file_size
    if size > MAX_METADATA_BYTES:
        raise ValueError(
            f"{name} is larger than {format_bytes_binary(MAX_METADATA_BYTES)}."
        )
    try:
        with surface_zip.open(name, mode="r") as f:
            # A read without a size decompresses up to 1 GiB at once before it
            # stops at the declared size; one of the declared size decompresses
            # no more than that
            data = f.read(size)
    except DAMAGED_ARCHIVE_ERRORS as exc:
        raise ValueError(f"The archive is damaged: {exc}") from exc
    # A file declaring more than it holds reads short, without an error
    if len(data) != size:
        raise ValueError(f"The archive is damaged: {name} is shorter than declared.")
    if name == CONTAINER_METADATA_FILENAME:
        return ContainerMeta.model_validate_json(data)
    if unsafe_yaml_loader:
        return ContainerMeta.model_validate(yaml.full_load(data))
    return ContainerMeta.model_validate(yaml.load(data, Loader=_LoaderWithoutAliases))


class _LoaderWithoutAliases(yaml.SafeLoader):
    """`yaml.SafeLoader` that refuses aliases.

    An alias repeats what an anchor names without copying it, so a small file
    can describe metadata of any size; validating it builds every copy. No
    version of TopoBank wrote an alias into ``meta.yml``.
    """

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise ValueError(
                f"{LEGACY_METADATA_FILENAME} uses YAML aliases, which are not "
                f"supported."
            )
        return super().compose_node(parent, index)


def _metadata_filename(surface_zip):
    """Name of the metadata file of a container archive: ``index.json``, or
    the legacy ``meta.yml`` of older archives."""
    names = set(surface_zip.namelist())
    for name in (CONTAINER_METADATA_FILENAME, LEGACY_METADATA_FILENAME):
        if name in names:
            return name
    raise ValueError(
        f"Container archive contains neither '{CONTAINER_METADATA_FILENAME}' nor "
        f"'{LEGACY_METADATA_FILENAME}'; cannot determine its contents."
    )


def container_data_history(topo_meta: TopographyMeta):
    """The `data_history` of a measurement in a container, or None where it is
    unknown: absent, or a value this version of TopoBank does not know."""
    known = {value for value, _ in Topography.DATA_HISTORY_CHOICES}
    return topo_meta.data_history if topo_meta.data_history in known else None


def container_processing(topo_meta: TopographyMeta):
    """How the data of a measurement in a container was processed, as its data
    file says, as the fields of `Topography`: what this version of TopoBank
    can make of it, None where it is unknown."""
    return {
        "detected_data_history": normalize_data_history(
            topo_meta.detected_data_history
        ),
        "data_processing_steps": normalize_processing_steps(
            topo_meta.data_processing_steps
        ),
    }


#: What `zipfile` raises for a member whose data or local header does not match
#: the archive's central directory, found only while the member is read.
#: (`UnicodeDecodeError`: a local header whose name is marked UTF-8 and is not)
DAMAGED_ARCHIVE_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, UnicodeDecodeError)
#: Files are read in chunks of this size to check them
_CHUNK_SIZE = 1024 * 1024

#: Compression methods an import reads: those the writers of containers use
#: (TopoBank's export deflates, SurfaceTopography's stores)
READABLE_COMPRESSION_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)


def check_readable(info):
    """
    Check that a member of a container archive is one the import reads: not
    encrypted, and compressed in a way the writers of containers use.

    Parameters
    ----------
    info : zipfile.ZipInfo
        The member, as the archive's central directory describes it.

    Raises
    ------
    ValueError
        If the member is not one the import reads.
    """
    # Bit 0: encrypted; bit 6: strong encryption; bit 5: compressed patched data
    if info.flag_bits & 0x41:
        raise ValueError(f"'{info.filename}' is encrypted, which is not supported.")
    if info.flag_bits & 0x20:
        raise ValueError(
            f"'{info.filename}' holds compressed patched data, which is not "
            f"supported."
        )
    if info.compress_type not in READABLE_COMPRESSION_METHODS:
        raise ValueError(
            f"'{info.filename}' uses a compression method that is not supported."
        )


def check_references(meta, surface_zip):
    """
    Check what an import of a container archive would create and read, over
    all of its datasets: how many datasets and measurements, and how large the
    files it reads are together.

    Every file the metadata names is stored once for each time it is named, so
    a file may be named only once; the total counts the metadata file and the
    files it names, as the sizes the archive declares. `zipfile` never
    decompresses a file past its declared size, so they bound what an import
    reads. Files the metadata does not name are never read and not counted.

    Parameters
    ----------
    meta : ContainerMeta
        Validated metadata of the container.
    surface_zip : zipfile.ZipFile
        The container archive; every file the metadata names must be in it.

    Raises
    ------
    ValueError
        If a file is named more than once, or there are too many datasets or
        measurements, or the files are too large together.
    """
    max_datasets = max_surfaces_per_import()
    if len(meta.surfaces) > max_datasets:
        raise ValueError(
            f"The archive has {len(meta.surfaces)} datasets; at most "
            f"{max_datasets} are allowed."
        )

    names = _named_files(meta)
    nb_measurements = sum(len(s.topographies) for s in meta.surfaces)

    seen = set()
    for name in names:
        if name in seen:
            raise ValueError(f"'{name}' is named more than once in the archive.")
        seen.add(name)
        check_readable(surface_zip.getinfo(name))

    max_count = max_measurements_per_import()
    if nb_measurements > max_count:
        raise ValueError(
            f"The archive has {nb_measurements} measurements; at most "
            f"{max_count} are allowed."
        )

    max_bytes = max_container_import_bytes()
    total = surface_zip.getinfo(_metadata_filename(surface_zip)).file_size + sum(
        surface_zip.getinfo(name).file_size for name in names
    )
    if total > max_bytes:
        raise ValueError(
            f"The files the archive names are larger than "
            f"{format_bytes_binary(max_bytes)} together."
        )


def _named_files(meta):
    """The names of the files the metadata names, in the order it names them."""
    names = []
    for surface_meta in meta.surfaces:
        names += [a.file for a in surface_meta.attachments or []]
        for topo_meta in surface_meta.topographies:
            names.append(topo_meta.datafile.original)
            names += [a.file for a in topo_meta.attachments or []]
    return names


def check_contents(meta, surface_zip):
    """
    Read every file the metadata names once, before anything is stored, so a
    damaged archive is refused before anything is created.

    `zipfile` checks a file's checksum when it has read it to its declared
    size. A file declaring more than it holds, with the right checksum, reads
    short without an error; it is counted, since it would otherwise be stored
    with the size it declares. Storage would see the other damage only while
    it reads, and S3 storage reports it as an error of its own.

    Parameters
    ----------
    meta : ContainerMeta
        Validated metadata of the container; `check_references` has bounded
        what its files declare.
    surface_zip : zipfile.ZipFile
        The container archive.

    Raises
    ------
    ValueError
        If a file is damaged, or shorter than it declares.
    """
    for name in _named_files(meta):
        nb_bytes = 0
        try:
            with surface_zip.open(name, mode="r") as f:
                while chunk := f.read(_CHUNK_SIZE):
                    nb_bytes += len(chunk)
        except DAMAGED_ARCHIVE_ERRORS as exc:
            raise ValueError(f"The archive is damaged: {exc}") from exc
        if nb_bytes != surface_zip.getinfo(name).file_size:
            raise ValueError(
                f"The archive is damaged: {name} is shorter than declared."
            )


def check_database_limits(surface_meta):
    """
    Check the values of a surface in a container that the database bounds,
    before importing any: the import builds its objects from the metadata
    directly, so nothing else checks them before the database refuses them.
    The limits are read from the model fields.

    Parameters
    ----------
    surface_meta : SurfaceMeta
        Validated metadata of the surface.

    Raises
    ------
    ValueError
        If a value does not fit its database field, or a name that must be
        unique is repeated: a property or measurement name within a dataset,
        or an attachment name within a folder.
    """

    def max_length(model, field):
        return model._meta.get_field(field).max_length

    def check_length(value, model, field, what):
        if value is not None and len(value) > max_length(model, field):
            raise ValueError(
                f"A {what} is longer than {max_length(model, field)} characters."
            )

    check_length(surface_meta.name, Surface, "name", "dataset name")
    categories = {value for value, _ in Surface._meta.get_field("category").choices}
    if surface_meta.category is not None and surface_meta.category not in categories:
        raise ValueError(
            f"Dataset '{surface_meta.name}' has the unknown category "
            f"'{surface_meta.category}'."
        )
    tags = list(surface_meta.tags)
    for topo_meta in surface_meta.topographies:
        tags += topo_meta.tags
        # The name of a measurement names its data file in storage
        if not is_folder_filename(topo_meta.name):
            raise ValueError(f"'{topo_meta.name[:80]}' is not a valid measurement name.")
        if topo_meta.instrument is not None:
            check_length(
                topo_meta.instrument.name, Topography, "instrument_name", "instrument name"
            )
    for tag in tags:
        check_length(tag, Tag, "name", "tag")

    # Names the database holds once: properties and measurements per dataset,
    # attachments per folder (the dataset's, and each measurement's)
    where = f"Dataset '{surface_meta.name}'"
    check_once([p.name for p in surface_meta.properties or []], where, "property")
    check_once([t.name for t in surface_meta.topographies], where, "measurement")
    check_once(
        [a.filename for a in surface_meta.attachments or []], where, "attachment"
    )
    for topo_meta in surface_meta.topographies:
        check_once(
            [a.filename for a in topo_meta.attachments or []],
            f"Measurement '{topo_meta.name}'",
            "attachment",
        )


def check_once(names, where, what):
    """Raise a ValueError if one of `names` is there more than once."""
    seen = set()
    for name in names:
        if name in seen:
            raise ValueError(f"{where} has more than one {what} named '{name[:80]}'.")
        seen.add(name)


def check_measurements(surface_meta, surface_zip):
    """
    Check the measurement files of a surface in a container before importing
    any: each must be in the archive and fit the size limit of an upload.

    Parameters
    ----------
    surface_meta : SurfaceMeta
        Validated metadata of the surface.
    surface_zip : zipfile.ZipFile
        The container archive holding the files.

    Raises
    ------
    ValueError
        If a measurement file is not acceptable.
    """
    max_bytes = max_upload_bytes("raw")
    for topo_meta in surface_meta.topographies:
        name = topo_meta.datafile.original
        try:
            info = surface_zip.getinfo(name)
        except KeyError:
            raise ValueError(
                f"Measurement '{topo_meta.name}' is listed, but '{name}' is not "
                f"in the archive."
            )
        if info.file_size > max_bytes:
            raise ValueError(
                f"Measurement '{topo_meta.name}' is larger than "
                f"{format_bytes_binary(max_bytes)}."
            )


def check_attachments(surface_meta, surface_zip):
    """
    Check the attachments of a surface in a container before importing any.

    They are held to what an upload of them would be: a valid file name, the
    size limit for each file, and the limit on attachments per dataset, which
    counts those of the surface and of all its measurements.

    Parameters
    ----------
    surface_meta : SurfaceMeta
        Validated metadata of the surface.
    surface_zip : zipfile.ZipFile
        The container archive holding the files.

    Raises
    ------
    ValueError
        If an attachment is not acceptable.
    """
    attachments = list(surface_meta.attachments or [])
    for topo_meta in surface_meta.topographies:
        attachments += topo_meta.attachments or []

    max_count = max_attachments_per_surface()
    if len(attachments) > max_count:
        raise ValueError(
            f"Dataset '{surface_meta.name}' has {len(attachments)} attachments; "
            f"at most {max_count} are allowed."
        )

    max_bytes = max_upload_bytes("att")
    for attachment_meta in attachments:
        # The name comes from the archive; only accept what an upload could
        # have been named
        if not is_folder_filename(attachment_meta.filename):
            raise ValueError(
                f"'{attachment_meta.filename}' is not a valid attachment file name."
            )
        try:
            info = surface_zip.getinfo(attachment_meta.file)
        except KeyError:
            raise ValueError(
                f"Attachment '{attachment_meta.filename}' is listed, but "
                f"'{attachment_meta.file}' is not in the archive."
            )
        # The size the archive declares bounds what is read: `zipfile` stops
        # decompressing there
        if info.file_size > max_bytes:
            raise ValueError(
                f"Attachment '{attachment_meta.filename}' is larger than "
                f"{format_bytes_binary(max_bytes)}."
            )


def import_attachments(
    attachments_meta: Optional[list[AttachmentMeta]],
    surface_zip,
    folder,
    user,
    stored_keys=None,
):
    """
    Restore attached files from a surface container into a folder.

    Parameters
    ----------
    attachments_meta : list of AttachmentMeta or None
        Validated metadata of the attachments. Nothing is done if None.
    surface_zip : zipfile.ZipFile
        The container archive holding the files.
    folder : topobank.files.models.ManifestSet
        Attachments folder of the newly created surface or topography.
    user : topobank.users.models.User
        The user who is recorded as having attached the files.
    stored_keys : list of str, optional
        The storage key of each file is appended once it is stored.
    """
    for attachment_meta in attachments_meta or []:
        # Names, sizes and count were checked by `check_attachments`
        manifest = Manifest.objects.create(
            permissions=folder.permissions,
            folder=folder,
            filename=attachment_meta.filename,
            kind="att",
            created_by=user,
            note=attachment_meta.note or "",
            # Derived from the name, never taken from the archive (see
            # `storage_content_type`)
            content_type=storage_content_type(attachment_meta.filename),
        )
        # The size the archive declares, which reading it confirmed: Django
        # would ask the server for the size of a file of the member's name
        info = surface_zip.getinfo(attachment_meta.file)
        with surface_zip.open(info, mode="r") as f:
            manifest.save_file(File(f), size_bytes=info.file_size)
        if stored_keys is not None:
            stored_keys.append(manifest.file.name)


def import_measurement(
    topo_meta: TopographyMeta,
    topo_file,
    surface,
    size_bytes=None,
    stored_keys=None,
):
    """
    Create a single topography from a surface container.

    Parameters
    ----------
    topo_meta : TopographyMeta
        Validated metadata of the topography.
    topo_file : file
        File object with the topography data.
    surface : Surface
        Surface instance to which the topography belongs.
    size_bytes : int, optional
        Size of the data. Django would ask the server for the size of a file
        named like `topo_file`, and an archive names its members as it likes.
        If None, Django works it out from `topo_file`.
    stored_keys : list of str, optional
        The storage key of the data file is appended once it is stored.

    Returns
    -------
    Topography
        The newly created topography.
    """
    size_x, *size_rest = topo_meta.size
    size_y = None if len(size_rest) == 0 else size_rest[0]

    user = surface.created_by

    topo_kwargs = dict(
        created_by=user,
        name=topo_meta.name,
        surface=surface,
        size_x=size_x,
        size_y=size_y,
        measurement_date=topo_meta.measurement_date,
        description=topo_meta.description,
        data_source=topo_meta.data_source,
        unit=topo_meta.unit,
        tags=topo_meta.tags,
        fill_undefined_data_mode=topo_meta.fill_undefined_data_mode,
        detrend_mode=topo_meta.detrend_mode,
        is_periodic=topo_meta.is_periodic,
        data_history=container_data_history(topo_meta),
        **container_processing(topo_meta),
    )

    if topo_meta.instrument is not None:
        topo_kwargs.update(
            instrument_name=topo_meta.instrument.name or "",
            instrument_type=topo_meta.instrument.type or "",
            instrument_parameters=topo_meta.instrument.parameters,
        )

    if topo_meta.height_scale is not None:
        # If height_scale is not included, it has probably already been applied
        # because of the file contents while loading.
        topo_kwargs["height_scale"] = topo_meta.height_scale

    topography = Topography(**topo_kwargs)
    topography.datafile = Manifest.objects.create(
        permissions=surface.permissions,
        filename=topo_meta.name,
        kind="raw",
        created_by=user,
    )
    topography.datafile.save_file(File(topo_file), size_bytes=size_bytes)
    if stored_keys is not None:
        stored_keys.append(topography.datafile.file.name)
    # We need to save again to store the new file name
    topography.save()
    return topography


def import_container_zip(
    surface_zip,
    user,
    ignore_missing=False,
    unsafe_yaml_loader=False,
    tag=None,
    stored_keys=None,
):
    """
    Import surfaces from a ZIP archive and create corresponding Surface instances in the database.

    This function processes a ZIP archive containing surface data, including metadata and topography files. It creates
    Surface instances for each surface in the archive, sets created_by to the specified user, and imports topographies
    associated with each surface, as well as the files attached to surfaces and topographies. It also handles optional
    tagging of surfaces.

    The metadata is loaded and validated through the :class:`ContainerMeta` schema, which preferentially reads the
    canonical ``index.json`` and falls back to the legacy ``meta.yml``. Missing optional attributes are filled with the
    schema's defaults, so ``ignore_missing`` is kept only for backward compatibility and no longer changes behavior.

    Parameters
    ----------
    surface_zip : zipfile.ZipFile
        The ZIP archive containing surfaces and their metadata.
    user : topobank.users.models.User
        The user who will be set as created_by of the imported surfaces.
    ignore_missing : bool, optional
        Deprecated and ignored; defaults for missing attributes are now supplied by the schema. Default is False.
    unsafe_yaml_loader : bool, optional
        If True, an unsafe YAML loader will be used to load a legacy ``meta.yml``. This can potentially execute
        malicious code contained in the YAML file, so it should be used with caution. Default is False.
    tag : str, optional
        An optional tag to add to all imported surfaces. Default is None.
    stored_keys : list of str, optional
        Filled in place with the storage key (the path in S3 or on disk) of
        each file the import stores, as soon as it is stored. Database rows
        need no such list: a rollback removes them, but not the files. The
        import deletes these files itself if it fails, and takes their keys
        off the list again: keys that were on it before, as of an earlier
        import, stay and their files are not touched. A file the storage
        could not delete (it may be out of reach for a while) is still
        there, and so is its key on the list: after a failed import the
        list names, after the keys it held before, the files left to delete,
        which `delete_keys` can be asked to delete again. Pass a list if you
        call the import inside your own transaction and it goes on after the
        import: should your transaction roll back, the rows are gone, and you
        can delete the files with `topobank.manager.storage.delete_keys`,
        since the database may no longer be able to tell which they are; it
        returns the keys of the files it could not delete.
        Delete them only after a rollback: if the import ran outside a
        transaction, or your commit raised, the rows may exist and need their
        files.

    Returns
    -------
    list of Surface
        A list of the Surface instances that were created as a result of the import.

    Notes
    -----
    The function assumes the ZIP archive's structure is correct and does not perform extensive validation of the
    archive's contents beyond the metadata schema.
    """
    meta = load_container_metadata(surface_zip, unsafe_yaml_loader=unsafe_yaml_loader)

    # Nothing is created for a container with a file that is not acceptable
    for surface_meta in meta.surfaces:
        check_database_limits(surface_meta)
        check_measurements(surface_meta, surface_zip)
        check_attachments(surface_meta, surface_zip)
    check_references(meta, surface_zip)
    check_contents(meta, surface_zip)

    # Storing can still fail, and so can the database; nothing of the import is
    # kept then. A rollback removes the rows but not the files stored, and once
    # the database has failed it cannot be asked which files belong to the
    # rows, so the import records each file it stores and removes them itself
    surfaces = []
    if stored_keys is None:
        stored_keys = []
    # A caller's list may hold the keys of earlier imports, which are not
    # this import's to delete
    mine = len(stored_keys)
    error = _run_import(meta, surface_zip, user, tag, surfaces, stored_keys)
    if error is not None:
        # Rolled back by `_run_import`, which caught the error: none of the
        # rows exist, so their files can go. A file that could not be deleted
        # is still there: its key stays on the list, for another attempt
        stored_keys[mine:] = delete_keys(
            Manifest._meta.get_field("file").storage, stored_keys[mine:]
        )
        if isinstance(error, DAMAGED_ARCHIVE_ERRORS):
            raise ValueError(f"The archive is damaged: {error}") from error
        raise error
    return surfaces


def _run_import(meta, surface_zip, user, tag, surfaces, stored_keys):
    """
    Run `_import_surfaces` in a transaction.

    Returns the exception the import raised, once the transaction is rolled
    back, or None once it is committed. An error from committing is raised
    instead: the database may have committed before the connection failed,
    so whether the rows exist is unknown.
    """
    with transaction.atomic():
        try:
            _import_surfaces(meta, surface_zip, user, tag, surfaces, stored_keys)
        except Exception as exc:
            # Leaving the block rolls the transaction back instead of
            # committing it. The caller, `import_container_zip`, then deletes
            # the files recorded in `stored_keys` and raises the error
            transaction.set_rollback(True)
            return exc
    return None


def _import_surfaces(meta, surface_zip, user, tag, surfaces, stored_keys):
    """Create the surfaces of a checked container (see `import_container_zip`),
    appending each to `surfaces` as soon as it exists, and the storage key of
    each file to `stored_keys` as soon as it is stored."""
    import_time = str(now())

    for surface_meta in meta.surfaces:
        surface_description = surface_meta.description
        surface_description += (
            f'\n\nImported from file "{surface_zip.filename}" on {import_time}.'
        )
        tags = set(surface_meta.tags)
        if tag is not None:
            tags.add(tag)
        surface = Surface.objects.create(
            created_by=user,
            name=surface_meta.name,
            category=surface_meta.category,
            description=surface_description,
            tags=tags,
            permissions=get_permission_model().objects.create(),
        )
        surface.save()
        surfaces.append(surface)
        surface.permissions.grant_for_user(user, "full")

        if surface_meta.properties:
            from topobank.properties.models import Property

            for property_meta in surface_meta.properties:
                if not property_meta.has_value:
                    _log.warning(
                        "Skipping property %r of imported dataset %s: its value is "
                        "not a finite number.",
                        property_meta.name,
                        surface.id,
                    )
                    continue
                Property.objects.create(
                    surface=surface,
                    name=property_meta.name,
                    value=property_meta.value,
                    unit=property_meta.unit,
                )
            surface.save()

        import_attachments(
            surface_meta.attachments, surface_zip, surface.attachments, user, stored_keys
        )

        for topo_meta in surface_meta.topographies:
            # We just import the original data file.
            info = surface_zip.getinfo(topo_meta.datafile.original)
            topo_file = surface_zip.open(info, mode="r")
            topography = import_measurement(
                topo_meta, topo_file, surface, info.file_size, stored_keys
            )
            import_attachments(
                topo_meta.attachments,
                surface_zip,
                topography.attachments,
                user,
                stored_keys,
            )
