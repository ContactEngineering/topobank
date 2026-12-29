"""
Tests for writing surface containers
"""

import json
import os
import struct
import tempfile
import tracemalloc
import zipfile
from unittest import mock

import pytest
import yaml
from django.core.files.base import ContentFile
from django.db import (
    DatabaseError,
    OperationalError,
    connection,
    connections,
    transaction,
)
from notifications.models import Notification
from topobank_file_processing.files import SQUEEZED_FILENAME

import topobank
from topobank.files.models import Manifest
from topobank.manager.export_zip import export_container_zip
from topobank.manager import import_zip
from topobank.manager.import_zip import import_container_zip, load_container_metadata
from topobank.manager.models import Surface, Tag, Topography
from topobank.manager.storage import delete_keys
from topobank.properties.models import Property
from topobank.testing.factories import (
    PropertyFactory,
    SurfaceFactory,
    TagFactory,
    Topography1DFactory,
    Topography2DFactory,
    UserFactory,
)
from topobank.testing.utils import import_container_from_url_or_skip


@pytest.mark.django_db
def test_surface_container(example_authors):
    instrument_name = "My nice profilometer"
    instrument_type = "contact-based"
    instrument_params = {
        "tip_radius": {
            "value": 10,
            "unit": "µm",
        }
    }
    has_undefined_data = False
    fill_undefined_data_mode = Topography.FILL_UNDEFINED_DATA_MODE_NOFILLING

    user = UserFactory()
    tag1 = TagFactory(name="apple")
    tag2 = TagFactory(name="banana")
    surface1 = SurfaceFactory(created_by=user, tags=[tag1])
    surface2 = SurfaceFactory(created_by=user)
    surface3 = SurfaceFactory(created_by=user, description="Nice results")

    PropertyFactory.create(name="categorical", value="abc", surface=surface2)
    PropertyFactory.create(name="numerical", value=1, unit="m", surface=surface2)

    topo1a = Topography1DFactory(surface=surface1)
    topo1b = Topography2DFactory(
        surface=surface1, datafile__filename="example4.txt", height_scale_editable=False
    )
    # for topo1b we use a datafile which has an height_scale_factor defined - this is needed in order
    # to test that this factor is NOT exported to index.json -
    # for the initialisation syntax (datafile__filename) here see:
    # https://factoryboy.readthedocs.io/en/stable/orms.html

    topo2a = Topography2DFactory(
        surface=surface2,
        tags=[tag1, tag2],
        description="Nice measurement",
        size_x=10,
        size_y=5,
        instrument_name=instrument_name,
        instrument_type=instrument_type,
        instrument_parameters=instrument_params,
        has_undefined_data=has_undefined_data,
        fill_undefined_data_mode=fill_undefined_data_mode,
    )

    # surface 3 is empty
    surfaces = [surface1, surface2, surface3]

    # make sure all squeezed files have been generated
    for t in [topo1a, topo1b, topo2a]:
        t.make_squeezed()

    #
    # Create container file
    #
    outfile = tempfile.NamedTemporaryFile(mode="wb", delete=False)
    export_container_zip(outfile, surfaces)
    outfile.close()

    # reopen and check contents
    with zipfile.ZipFile(outfile.name, mode="r") as zf:
        # meta.yml is no longer written; index.json is the single source of truth.
        assert "meta.yml" not in zf.namelist()
        meta_file = zf.open("index.json")
        meta = json.load(meta_file)

        meta_surfaces = meta["surfaces"]

        # check number of surfaces and topographies
        for surf_idx, surf in enumerate(surfaces):
            assert meta_surfaces[surf_idx]["name"] == surf.name
            # category is omitted when unset (exclude_none).
            assert meta_surfaces[surf_idx].get("category") == surf.category
            assert meta_surfaces[surf_idx]["description"] == surf.description
            assert meta_surfaces[surf_idx]["created_by"]["name"] == surf.created_by.name
            # orcid is omitted when the author has none (exclude_none).
            assert meta_surfaces[surf_idx]["created_by"].get("orcid") == surf.created_by.orcid_id
            assert (
                len(meta_surfaces[surf_idx]["topographies"])
                == surf.topography_set.count()
            )

        # check some tags
        assert meta_surfaces[0]["tags"] == ["apple"]
        assert meta_surfaces[1]["topographies"][0]["tags"] == ["apple", "banana"]

        # all data files should be included
        for surf_descr in meta_surfaces:
            for topo_descr in surf_descr["topographies"]:
                datafile_name = topo_descr["datafile"]["original"]
                assert datafile_name in zf.namelist()
                squeezed_datafile_name = topo_descr["datafile"]["squeezed-netcdf"]
                assert squeezed_datafile_name in zf.namelist()

        # check version information
        assert meta["versions"]["topobank"] == topobank.__version__
        assert "created_at" in meta

        # check publication fields
        assert not meta_surfaces[0]["is_published"]
        assert not meta_surfaces[1]["is_published"]
        assert not meta_surfaces[2]["is_published"]

        # topo1a should have an height_scale_factor in meta data because
        # this information is not included in the data file
        topo1a_meta = meta_surfaces[0]["topographies"][0]
        assert "height_scale" in topo1a_meta

        #
        # topo1b should have no height_scale_factor included
        # because it's already applied on import, see GH 718
        #
        topo1b_meta = meta_surfaces[0]["topographies"][1]
        assert topo1b_meta["name"] == topo1b.name
        assert "height_scale" not in topo1b_meta

        assert "fill_undefined_data_mode" in topo1a_meta
        assert "fill_undefined_data_mode" in topo1b_meta
        assert "has_undefined_data" in topo1a_meta
        assert "has_undefined_data" in topo1b_meta

        # check properties
        assert "properties" in meta_surfaces[1]
        assert len(meta_surfaces[1]["properties"]) == 2
        assert meta_surfaces[1]["properties"][0]["name"] == "categorical"
        assert meta_surfaces[1]["properties"][0]["value"] == "abc"
        assert meta_surfaces[1]["properties"][1]["name"] == "numerical"
        assert meta_surfaces[1]["properties"][1]["value"] == 1
        assert meta_surfaces[1]["properties"][1]["unit"] == "m"

    os.remove(outfile.name)


@pytest.mark.django_db
def test_import():
    user = UserFactory(username="testuser1", password="abcd$1234")
    surface_id = import_container_from_url_or_skip(
        user, "https://contact.engineering/go/867nv"
    ).id
    surface = Surface.objects.get(id=surface_id)
    assert surface.name == "Self-affine synthetic surface"
    assert surface.topography_set.count() == 3
    assert surface.description.startswith(
        "This surface contains virtual measurements taken"
    )
    assert (
        Notification.objects.filter(
            recipient=user,
            verb="imported",
            description__startswith="Successfully import digital surface twin",
        ).count()
        == 1
    )


@pytest.mark.django_db
def test_container_extra_metadata_roundtrip():
    """Opaque ``extra_metadata`` is written verbatim and read back unchanged."""
    user = UserFactory()
    surfaces = [
        SurfaceFactory(created_by=user, name="S0"),
        SurfaceFactory(created_by=user, name="S1"),
    ]
    # Mimics what the SDS API will attach: training groups referencing surfaces
    # by their index in the container.
    extra = {"training_groups": [{"name": "Tiles 2024", "members": [0, 1]}]}

    outfile = tempfile.NamedTemporaryFile(mode="wb", delete=False)
    export_container_zip(outfile, surfaces, extra_metadata=extra)
    outfile.close()

    try:
        with zipfile.ZipFile(outfile.name, mode="r") as zf:
            meta = json.load(zf.open("index.json"))
            assert meta["extra"] == extra
            # ...and round-trips through the pydantic schema unchanged.
            assert load_container_metadata(zf).extra == extra
    finally:
        os.remove(outfile.name)


@pytest.mark.django_db
def test_container_metadata_keeps_non_ascii_readable():
    """Non-ASCII text such as "µm" is written as is, not escaped (#374)."""
    user = UserFactory()
    surface = SurfaceFactory(created_by=user, name="Rauheit µm-Skala")

    outfile = tempfile.NamedTemporaryFile(mode="wb", delete=False)
    export_container_zip(outfile, [surface])
    outfile.close()

    try:
        with zipfile.ZipFile(outfile.name, mode="r") as zf:
            raw = zf.read("index.json").decode("utf-8")
            assert "Rauheit µm-Skala" in raw
            assert "\\u00b5" not in raw
            assert load_container_metadata(zf).surfaces[0].name == "Rauheit µm-Skala"
    finally:
        os.remove(outfile.name)


@pytest.mark.django_db
def test_container_without_extra_metadata_omits_key():
    """Without ``extra_metadata`` the ``extra`` key is absent (exclude_none)."""
    user = UserFactory()
    surface = SurfaceFactory(created_by=user, name="S0")

    outfile = tempfile.NamedTemporaryFile(mode="wb", delete=False)
    export_container_zip(outfile, [surface])
    outfile.close()

    try:
        with zipfile.ZipFile(outfile.name, mode="r") as zf:
            meta = json.load(zf.open("index.json"))
            assert "extra" not in meta
            assert load_container_metadata(zf).extra is None
    finally:
        os.remove(outfile.name)


@pytest.mark.django_db
def test_a_squeezed_file_gone_since_the_metadata_is_not_named():
    """Reprocessing may replace the derived folder while the container is
    written: the metadata names only a squeezed file the container holds."""
    topo = Topography1DFactory()
    assert topo.squeezed_datafile_is_current()
    to_dict = Topography.to_dict

    def to_dict_then_reprocessed(self):
        result = to_dict(self)
        self.derived_file(SQUEEZED_FILENAME).delete()
        return result

    outfile = tempfile.NamedTemporaryFile(mode="wb", delete=False)
    with mock.patch.object(Topography, "to_dict", to_dict_then_reprocessed):
        export_container_zip(outfile, [topo.surface])
    outfile.close()

    try:
        with zipfile.ZipFile(outfile.name, mode="r") as zf:
            meta = json.load(zf.open("index.json"))
            (topo_meta,) = meta["surfaces"][0]["topographies"]
            assert "squeezed-netcdf" not in topo_meta["datafile"]
            assert not any(n.endswith("-squeezed.nc") for n in zf.namelist())
    finally:
        os.remove(outfile.name)


@pytest.mark.django_db
def test_import_preserves_surface_order():
    """import_container_zip returns surfaces in the container's surface order.

    The SDS API relies on this to map ``extra`` member indices back to the
    freshly-created surfaces, so the contract is pinned here.
    """
    user = UserFactory()
    surfaces = [
        SurfaceFactory(created_by=user, name=f"Surface {i}") for i in range(3)
    ]

    outfile = tempfile.NamedTemporaryFile(mode="wb", delete=False)
    export_container_zip(outfile, surfaces)
    outfile.close()

    importer = UserFactory()
    try:
        with zipfile.ZipFile(outfile.name, mode="r") as zf:
            imported = import_container_zip(zf, importer)
    finally:
        os.remove(outfile.name)

    assert [s.name for s in imported] == [s.name for s in surfaces]


def _export_to_tempfile(surfaces):
    outfile = tempfile.NamedTemporaryFile(mode="wb", delete=False, suffix=".zip")
    export_container_zip(outfile, surfaces)
    outfile.close()
    return outfile.name


def _attach(folder, filename, content, kind="att", note=""):
    folder.save_file(filename, kind, ContentFile(content))
    if note:
        manifest = folder.find_file(filename)
        manifest.note = note
        manifest.save()


@pytest.mark.django_db
def test_container_contains_attachments():
    """Files attached to a surface and a measurement are bundled and listed."""
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    _attach(surface.attachments, "certificate.pdf", b"Certificate", note="Rev. C")
    _attach(topo.attachments, "photo.png", b"Photo")
    # Files the system derived are not attachments and stay out of the archive
    _attach(surface.attachments, "report.json", b"{}", kind="der")

    filename = _export_to_tempfile([surface])
    try:
        with zipfile.ZipFile(filename, mode="r") as zf:
            meta = json.load(zf.open("index.json"))
            (surface_meta,) = meta["surfaces"]
            assert surface_meta["attachments"] == [
                {
                    "filename": "certificate.pdf",
                    "file": "attachments/certificate.pdf",
                    "note": "Rev. C",
                }
            ]
            (topo_meta,) = surface_meta["topographies"]
            (topo_attachment,) = topo_meta["attachments"]
            assert topo_attachment["filename"] == "photo.png"
            # The note is omitted when empty (exclude_none)
            assert "note" not in topo_attachment
            assert topo_attachment["file"].endswith("-attachments/photo.png")

            assert zf.read("attachments/certificate.pdf") == b"Certificate"
            assert zf.read(topo_attachment["file"]) == b"Photo"
            assert not any(n.endswith("report.json") for n in zf.namelist())
            assert "attachments" in zf.read("README.txt").decode()
    finally:
        os.remove(filename)


@pytest.mark.django_db
def test_container_attachments_roundtrip():
    """Importing a container restores the attachments of surfaces and measurements."""
    user = UserFactory()
    surfaces = [SurfaceFactory(created_by=user, name=f"S{i}") for i in range(2)]
    topo = Topography1DFactory(surface=surfaces[1])
    _attach(surfaces[0].attachments, "certificate.pdf", b"Certificate", note="Rev. C")
    _attach(topo.attachments, "photo.png", b"Photo")
    _attach(topo.attachments, "notes.txt", b"Some notes")

    filename = _export_to_tempfile(surfaces)
    importer = UserFactory()
    try:
        with zipfile.ZipFile(filename, mode="r") as zf:
            imported = import_container_zip(zf, importer)
    finally:
        os.remove(filename)

    def contents(folder):
        return {m.filename: m.read() for m in folder.get_valid_files()}

    surface0, surface1 = imported
    assert contents(surface0.attachments) == {"certificate.pdf": b"Certificate"}
    manifest = surface0.attachments.find_file("certificate.pdf")
    assert manifest.kind == "att"
    assert manifest.note == "Rev. C"
    assert manifest.created_by == importer
    assert manifest.permissions == surface0.permissions
    assert contents(surface1.attachments) == {}

    (imported_topo,) = surface1.topography_set.all()
    assert contents(imported_topo.attachments) == {
        "photo.png": b"Photo",
        "notes.txt": b"Some notes",
    }
    assert imported_topo.attachments.find_file("photo.png").content_type == "image/png"


@pytest.mark.django_db
def test_container_without_attachments_imports():
    """A container without attachments omits the key and still imports."""
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    Topography1DFactory(surface=surface)

    filename = _export_to_tempfile([surface])
    importer = UserFactory()
    try:
        with zipfile.ZipFile(filename, mode="r") as zf:
            meta = json.load(zf.open("index.json"))
            (surface_meta,) = meta["surfaces"]
            assert "attachments" not in surface_meta
            assert "attachments" not in surface_meta["topographies"][0]
            assert not any("attachments/" in n for n in zf.namelist())
            (imported,) = import_container_zip(zf, importer)
    finally:
        os.remove(filename)

    assert len(imported.attachments) == 0
    (imported_topo,) = imported.topography_set.all()
    assert len(imported_topo.attachments) == 0


def _stored_content_types():
    """Records the content type each stored file is handed to storage with,
    whichever storage backend the tests run with."""
    stored = {}
    # `__class__` of the lazy default storage is that of the backend
    backend = Manifest._meta.get_field("file").storage.__class__
    real_save = backend._save

    def _save(storage, name, content):
        stored[os.path.basename(name)] = getattr(content, "content_type", None)
        return real_save(storage, name, content)

    return stored, mock.patch.object(backend, "_save", _save)


@pytest.mark.django_db
def test_imported_attachments_are_stored_with_a_safe_content_type():
    """Storage is told the type, so that it does not guess it from the name: an
    S3 backend would serve an `.html` attachment inline."""
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    _attach(surface.attachments, "page.html", b"<script></script>")
    _attach(surface.attachments, "photo.png", b"Photo")

    filename = _export_to_tempfile([surface])
    stored, patch = _stored_content_types()
    try:
        with zipfile.ZipFile(filename, mode="r") as zf, patch:
            import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)

    assert stored["page.html"] == "binary/octet-stream"
    assert stored["photo.png"] == "image/png"


def _container_with_attachments(surface_attachments, topo_attachments=()):
    """Exported container of a dataset with a measurement and these files."""
    user = UserFactory()
    surface = SurfaceFactory(created_by=user)
    topo = Topography1DFactory(surface=surface)
    for name, content in surface_attachments:
        _attach(surface.attachments, name, content)
    for name, content in topo_attachments:
        _attach(topo.attachments, name, content)
    return _export_to_tempfile([surface])


def _import_fails(filename, match):
    try:
        with zipfile.ZipFile(filename, mode="r") as zf:
            with pytest.raises(ValueError, match=match):
                import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    # Nothing was created
    assert not Surface.objects.filter(description__contains="Imported").exists()


@pytest.mark.django_db
def test_import_rejects_too_many_attachments(settings):
    """Those of the surface and its measurements count together."""
    settings.TOPOBANK_MAX_ATTACHMENTS_PER_SURFACE = 2
    filename = _container_with_attachments(
        [("a.txt", b"a"), ("b.txt", b"b")], [("c.txt", b"c")]
    )
    _import_fails(filename, "at most 2")


@pytest.mark.django_db
def test_import_rejects_an_attachment_too_large(settings):
    settings.TOPOBANK_MAX_ATTACHMENT_UPLOAD_BYTES = 10
    filename = _container_with_attachments([], [("big.txt", b"x" * 11)])
    _import_fails(filename, "larger than 10 B")


@pytest.mark.django_db
def test_import_accepts_attachments_at_the_limits(settings):
    settings.TOPOBANK_MAX_ATTACHMENTS_PER_SURFACE = 2
    settings.TOPOBANK_MAX_ATTACHMENT_UPLOAD_BYTES = 10
    filename = _container_with_attachments([("a.txt", b"x" * 10)], [("b.txt", b"b")])
    try:
        with zipfile.ZipFile(filename, mode="r") as zf:
            (imported,) = import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    assert len(imported.attachments) == 1


@pytest.mark.django_db
def test_import_rejects_an_attachment_missing_from_the_archive():
    filename = _container_with_attachments([("a.txt", b"a")])
    rewritten = filename + ".rewritten.zip"
    with zipfile.ZipFile(filename) as src, zipfile.ZipFile(rewritten, "w") as dst:
        for item in src.infolist():
            if item.filename != "attachments/a.txt":
                dst.writestr(item, src.read(item.filename))
    os.remove(filename)
    _import_fails(rewritten, "not in the archive")


#
# Limits on what an import reads and stores. Every check runs on the sizes and
# metadata the archive declares, before anything is created; `zipfile` never
# decompresses a file past its declared size, so declared sizes bound what is
# read. `_import_fails` checks that a refused import created nothing.
#


def _measurement_name(filename):
    """Name in the archive of the first measurement of the first dataset."""
    with zipfile.ZipFile(filename) as zf:
        meta = json.loads(zf.read("index.json"))
    return meta["surfaces"][0]["topographies"][0]["datafile"]["original"]


def _replace_members(filename, replacements):
    """Copy of the container with members replaced by `replacements`, a
    mapping from name to content (`None` drops the member); names not in the
    archive are added."""
    rewritten = filename + ".rewritten.zip"
    with zipfile.ZipFile(filename) as src, zipfile.ZipFile(
        rewritten, "w", zipfile.ZIP_DEFLATED
    ) as dst:
        for item in src.infolist():
            if item.filename not in replacements:
                dst.writestr(item.filename, src.read(item.filename))
            elif replacements[item.filename] is not None:
                dst.writestr(item.filename, replacements[item.filename])
        for name, content in replacements.items():
            if content is not None and name not in src.namelist():
                dst.writestr(name, content)
    os.remove(filename)
    return rewritten


def _patch_entry(filename, name, local=(), central=()):
    """Patch fields of the headers of member `name` in place: `local` and
    `central` are `(offset, struct format, function of the old value)` for
    its local header and its central directory entry."""
    # A local header starts at the member's header offset; a central directory
    # entry starts with `PK\x01\x02`, with the member's name at byte 46
    with zipfile.ZipFile(filename) as zf:
        header_offset = zf.getinfo(name).header_offset
    data = bytearray(open(filename, "rb").read())

    def patch(start, fields):
        for offset, fmt, change in fields:
            (value,) = struct.unpack_from(fmt, data, start + offset)
            struct.pack_into(fmt, data, start + offset, change(value))

    patch(header_offset, local)
    position = data.find(b"PK\x01\x02")
    while position >= 0:
        name_length = struct.unpack_from("<H", data, position + 28)[0]
        if data[position + 46:position + 46 + name_length] == name.encode():
            patch(position, central)
        position = data.find(b"PK\x01\x02", position + 1)
    open(filename, "wb").write(bytes(data))


def _declare_size(filename, name, size):
    """Make the archive declare `size` bytes for member `name`, in its local
    header and in the central directory, without changing its data."""
    # The uncompressed size is at byte 22 of a local header, 24 of a central
    # directory entry
    _patch_entry(filename, name, local=[(22, "<I", lambda _: size)],
                 central=[(24, "<I", lambda _: size)])


def _referenced_files(filename):
    """Names of the files the metadata of the container refers to, once for
    each reference."""
    with zipfile.ZipFile(filename) as zf:
        meta = json.loads(zf.read("index.json"))
    names = []
    for surface in meta["surfaces"]:
        names += [a["file"] for a in surface.get("attachments") or []]
        for topography in surface["topographies"]:
            names.append(topography["datafile"]["original"])
            names += [a["file"] for a in topography.get("attachments") or []]
    return names


def _read_total(filename):
    """Size of the files the import reads: the metadata and every file it
    refers to."""
    with zipfile.ZipFile(filename) as zf:
        return zf.getinfo("index.json").file_size + sum(
            zf.getinfo(name).file_size for name in _referenced_files(filename)
        )


def _rewrite_index(filename, change):
    """Copy of the container with `change` applied to its parsed index.json."""
    with zipfile.ZipFile(filename) as zf:
        meta = json.loads(zf.read("index.json"))
    change(meta)
    return _replace_members(filename, {"index.json": json.dumps(meta).encode()})


def _container_with_measurements(nb_measurements, nb_surfaces=1):
    """Exported container of datasets with this many measurements each."""
    user = UserFactory()
    surfaces = []
    for _ in range(nb_surfaces):
        surface = SurfaceFactory(created_by=user)
        for _ in range(nb_measurements):
            Topography1DFactory(surface=surface)
        surfaces.append(surface)
    return _export_to_tempfile(surfaces)


@pytest.mark.django_db
def test_import_rejects_a_high_ratio_measurement(settings):
    # A small archive that decompresses to much more than the limit: the
    # limit applies to the decompressed size, so it is refused
    settings.TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES = 1024**2
    filename = _container_with_attachments([])
    name = _measurement_name(filename)
    # 16 MiB of zeros, deflated to about 16 kB
    filename = _replace_members(filename, {name: bytes(16 * 1024**2)})
    with zipfile.ZipFile(filename) as zf:
        info = zf.getinfo(name)
    assert info.file_size > 1000 * info.compress_size
    _import_fails(filename, "larger than 1 MiB")


@pytest.mark.django_db
def test_import_rejects_a_measurement_missing_from_the_archive():
    # Refused up front, not when the import reaches it
    filename = _container_with_attachments([])
    filename = _replace_members(filename, {_measurement_name(filename): None})
    _import_fails(filename, "not in the archive")


@pytest.mark.django_db
def test_import_rejects_a_measurement_lying_about_its_size():
    # Declared smaller than it is: zipfile stops at the declared size and
    # finds the checksum wrong, after the import has begun
    filename = _container_with_attachments([])
    name = _measurement_name(filename)
    _declare_size(filename, name, 1)
    _import_fails(filename, "damaged")


def _declare_more(filename, name, extra=100):
    """Make member `name` declare `extra` bytes more than it holds. Its
    checksum stays right, so zipfile returns what there is and no error."""
    with zipfile.ZipFile(filename) as zf:
        size = zf.getinfo(name).file_size
    _declare_size(filename, name, size + extra)


@pytest.mark.django_db
def test_reading_metadata_declaring_more_than_it_holds():
    filename = _container_with_attachments([])
    _declare_more(filename, "index.json")
    try:
        with zipfile.ZipFile(filename) as zf:
            with pytest.raises(ValueError, match="damaged"):
                load_container_metadata(zf)
    finally:
        os.remove(filename)


@pytest.mark.django_db
@pytest.mark.parametrize("which", ["measurement", "attachment"])
def test_import_rejects_a_file_declaring_more_than_it_holds(which):
    # It would be stored with the size it declares. Found before anything is
    # stored, as all damage is
    filename = _container_with_attachments([("a.txt", b"a" * 100)])
    with zipfile.ZipFile(filename) as zf:
        meta = json.loads(zf.read("index.json"))
    surface = meta["surfaces"][0]
    name = (
        surface["topographies"][0]["datafile"]["original"]
        if which == "measurement"
        else surface["attachments"][0]["file"]
    )
    _declare_more(filename, name)
    stored, storage, patch = _stored_names()
    with patch:
        _import_fails(filename, "damaged")
    assert not stored


@pytest.mark.django_db
def test_import_rejects_metadata_too_large():
    # The metadata is read whole into memory, so it has a limit of its own
    filename = _container_with_attachments([])
    with zipfile.ZipFile(filename) as zf:
        index = zf.read("index.json")
    # Trailing whitespace keeps the JSON valid
    padded = index + b" " * (10 * 1024**2)
    _import_fails(_replace_members(filename, {"index.json": padded}),
                  "index.json is larger than")


@pytest.mark.django_db
def test_reading_metadata_lying_about_its_size_stays_small():
    # Declared small, but holds 64 MiB of spaces (deflated to a few kB): a
    # read of everything would decompress it all before finding it damaged
    filename = _container_with_attachments([])
    filename = _replace_members(filename, {"index.json": b" " * (64 * 1024**2)})
    _declare_size(filename, "index.json", 100)
    try:
        with zipfile.ZipFile(filename) as zf:
            tracemalloc.start()
            try:
                with pytest.raises(ValueError, match="damaged"):
                    load_container_metadata(zf)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
    finally:
        os.remove(filename)
    # The declared 100 bytes and the decompressor's buffers, not 64 MiB
    assert peak < 1024**2


@pytest.mark.django_db
def test_import_rejects_an_archive_too_large(settings):
    # One byte over the total of the files the import reads
    filename = _container_with_attachments([("a.txt", b"a" * 100)])
    settings.TOPOBANK_MAX_CONTAINER_IMPORT_BYTES = _read_total(filename) - 1
    _import_fails(filename, "larger than")


@pytest.mark.django_db
def test_import_accepts_an_archive_at_the_limits(settings):
    # Exactly at every limit at once, so no check is off by one
    filename = _container_with_attachments([("a.txt", b"a" * 100)])
    with zipfile.ZipFile(filename) as zf:
        measurement = zf.getinfo(_measurement_name(filename)).file_size
    settings.TOPOBANK_MAX_CONTAINER_IMPORT_BYTES = _read_total(filename)
    settings.TOPOBANK_MAX_MEASUREMENTS_PER_IMPORT = 1
    settings.TOPOBANK_MAX_SURFACES_PER_IMPORT = 1
    settings.TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES = measurement
    try:
        with zipfile.ZipFile(filename, mode="r") as zf:
            (imported,) = import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    assert imported.topography_set.count() == 1


def _stored_names():
    """Records the name of each file handed to storage."""
    stored = []
    storage = Manifest._meta.get_field("file").storage
    backend = storage.__class__
    real_save = backend._save

    def _save(storage, name, content):
        stored_name = real_save(storage, name, content)
        stored.append(stored_name)
        return stored_name

    return stored, storage, mock.patch.object(backend, "_save", _save)


def _listing(storage, folder="uploads"):
    """Every file in `storage` below `folder`, on any storage backend."""
    try:
        folders, files = storage.listdir(folder)
    except FileNotFoundError:
        # A local folder that was never created
        return set()
    names = {f"{folder}/{name}" for name in files}
    for name in folders:
        names |= _listing(storage, f"{folder}/{name}")
    return names


@pytest.mark.django_db
def test_a_database_error_leaves_no_files_in_storage():
    # A database error breaks the transaction: the rows are rolled back, and
    # the database can no longer be asked which files belong to them. The files
    # already stored (the first dataset's attachment and measurement, the second
    # measurement) must still be removed. The error is an SQL error, as a
    # constraint the checks do not know of would raise
    filename = _rewrite_index(
        _container_with_measurements(1, nb_surfaces=2),
        lambda meta: meta["surfaces"][0].update(
            attachments=[{"filename": "a.txt", "file": "a.txt"}]
        ),
    )
    filename = _replace_members(filename, {"a.txt": b"a" * 100})
    real_import_measurement = import_zip.import_measurement
    calls = []

    def import_measurement_then_break_the_transaction(*args, **kwargs):
        topography = real_import_measurement(*args, **kwargs)
        calls.append(topography)
        if len(calls) == 2:
            # PostgreSQL refuses this, and then every query until the rollback,
            # as after a violated constraint. An exception raised in Python
            # would leave the transaction usable
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1/0")
        return topography

    stored, storage, patch = _stored_names()
    before = _listing(storage)
    try:
        with patch, mock.patch(
            "topobank.manager.import_zip.import_measurement",
            import_measurement_then_break_the_transaction,
        ), zipfile.ZipFile(filename, mode="r") as zf:
            with pytest.raises(DatabaseError):
                import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    assert not Surface.objects.filter(description__contains="Imported").exists()
    # Three files were stored, so the test checks what it means to
    assert len(stored) == 3
    assert _listing(storage) - before == set()


@pytest.mark.django_db(transaction=True)
def test_a_failed_commit_keeps_the_files():
    # The commit reached the database, but the connection dropped before the
    # answer came back: the rows exist, so their files must stay. (A real
    # transaction: in other tests the import's is a savepoint, never committed)
    filename = _container_with_attachments([("a.txt", b"a" * 100)])
    db = connections["default"]
    real_commit = db.commit

    def commit_then_lose_the_connection():
        real_commit()
        raise OperationalError("server closed the connection unexpectedly")

    # Created first: creating a user commits too
    user = UserFactory()
    stored, storage, patch = _stored_names()
    try:
        with patch, mock.patch.object(
            db, "commit", commit_then_lose_the_connection
        ), zipfile.ZipFile(filename, mode="r") as zf:
            with pytest.raises(OperationalError):
                import_container_zip(zf, user)
        assert Surface.objects.filter(description__contains="Imported").exists()
        # Two files were stored, so the test checks what it means to
        assert len(stored) == 2
        assert set(stored) <= _listing(storage)
    finally:
        os.remove(filename)
        for name in stored:
            storage.delete(name)


@pytest.mark.django_db
def test_a_failure_while_storing_leaves_no_files_in_storage():
    # The dataset's attachment is stored before storing the measurement fails;
    # a rolled back import must not leave it behind. Nor the measurement's own
    # file: local storage creates it before copying into it, so it is left
    # empty or partly written. Hence a listing of storage, which sees it,
    # rather than the files whose storing completed, which do not include it.
    # Damage is found before anything is stored, so it is let through here to
    # make storing fail late, as a full disk or a lost connection would
    filename = _container_with_attachments([("a.txt", b"a" * 100)])
    _declare_size(filename, _measurement_name(filename), 1)
    stored, storage, patch = _stored_names()
    before = _listing(storage)
    try:
        with patch, mock.patch(
            "topobank.manager.import_zip.check_contents"
        ), zipfile.ZipFile(filename, mode="r") as zf:
            # Local storage reports the damage, S3 its own error
            with pytest.raises(Exception):
                import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    assert not Surface.objects.filter(description__contains="Imported").exists()
    # The attachment was stored, so the test checks what it means to
    assert stored
    assert _listing(storage) - before == set()


@pytest.mark.django_db
def test_stored_keys_lists_every_file_the_import_stores():
    # The measurement's data file and both attachments, as storage names them
    filename = _container_with_attachments(
        [("a.txt", b"a" * 100)], topo_attachments=[("b.txt", b"b" * 100)]
    )
    stored, storage, patch = _stored_names()
    stored_keys = []
    try:
        with patch, zipfile.ZipFile(filename, mode="r") as zf:
            import_container_zip(zf, UserFactory(), stored_keys=stored_keys)
    finally:
        os.remove(filename)
    assert len(stored) == 3
    assert sorted(stored_keys) == sorted(stored)


@pytest.mark.django_db
def test_a_failed_import_keeps_the_files_of_an_earlier_one_on_the_same_list():
    # One list for two imports: the second fails after storing an attachment
    # and removes its own files, not those of the first, whose rows exist
    storage = Manifest._meta.get_field("file").storage
    user = UserFactory()
    stored_keys = []
    first = _container_with_attachments([("a.txt", b"a" * 100)])
    second = _container_with_attachments([("a.txt", b"a" * 100)])
    _declare_size(second, _measurement_name(second), 1)
    try:
        with zipfile.ZipFile(first, mode="r") as zf:
            (surface,) = import_container_zip(zf, user, stored_keys=stored_keys)
        earlier = list(stored_keys)
        assert len(earlier) == 2
        after_first = _listing(storage)
        stored, _, patch = _stored_names()
        with patch, mock.patch(
            "topobank.manager.import_zip.check_contents"
        ), zipfile.ZipFile(second, mode="r") as zf:
            with pytest.raises(Exception):
                import_container_zip(zf, user, stored_keys=stored_keys)
    finally:
        os.remove(first)
        os.remove(second)
    # The second import did store something, which is gone again
    assert stored
    assert _listing(storage) == after_first
    assert all(storage.exists(key) for key in earlier)
    assert Surface.objects.filter(pk=surface.pk).exists()
    # The list names the files that are there
    assert stored_keys == earlier


@pytest.mark.django_db
def test_a_failed_import_keeps_the_keys_of_the_files_it_could_not_delete():
    # Storage is out of reach for one of the files when the failed import
    # cleans up: that file is still there, and so is its key, after the keys
    # of an earlier import, so that the caller can delete it later
    storage = Manifest._meta.get_field("file").storage
    user = UserFactory()
    stored_keys = []
    first = _container_with_attachments([("a.txt", b"a" * 100)])
    second = _container_with_attachments(
        [("a.txt", b"a" * 100), ("b.txt", b"b" * 100)]
    )
    _declare_size(second, _measurement_name(second), 1)
    asked = []

    def delete_all_but_the_first(storage, keys):
        keys = list(keys)
        asked.extend(keys)
        return keys[:1] + delete_keys(storage, keys[1:])

    try:
        with zipfile.ZipFile(first, mode="r") as zf:
            import_container_zip(zf, user, stored_keys=stored_keys)
        earlier = list(stored_keys)
        after_first = _listing(storage)
        with mock.patch(
            "topobank.manager.import_zip.delete_keys", delete_all_but_the_first
        ), mock.patch(
            "topobank.manager.import_zip.check_contents"
        ), zipfile.ZipFile(second, mode="r") as zf:
            with pytest.raises(Exception):
                import_container_zip(zf, user, stored_keys=stored_keys)
    finally:
        os.remove(first)
        os.remove(second)
    # The second import stored two attachments and asked to delete only those
    assert len(asked) == 2
    assert not set(asked) & set(earlier)
    # The one that could not be deleted is still listed; the other is not
    assert stored_keys == earlier + asked[:1]
    assert _listing(storage) - after_first == set(asked[:1])
    # With its key, the caller deletes it once storage is back
    assert delete_keys(storage, stored_keys[len(earlier):]) == []
    assert _listing(storage) == after_first


@pytest.mark.django_db
def test_stored_keys_let_a_caller_remove_the_files_when_it_rolls_back():
    # A caller whose own transaction goes on after the import, and fails: the
    # rows are rolled back, and with the keys it can remove their files without
    # asking the database, which may no longer answer
    filename = _container_with_attachments([("a.txt", b"a" * 100)])
    storage = Manifest._meta.get_field("file").storage
    before = _listing(storage)
    stored_keys = []
    try:
        with pytest.raises(RuntimeError, match="after the import"):
            with transaction.atomic(), zipfile.ZipFile(filename, mode="r") as zf:
                import_container_zip(zf, UserFactory(), stored_keys=stored_keys)
                raise RuntimeError("the caller fails after the import")
    finally:
        os.remove(filename)
    assert not Surface.objects.filter(description__contains="Imported").exists()
    assert len(stored_keys) == 2
    delete_keys(storage, stored_keys)
    assert _listing(storage) - before == set()


@pytest.mark.django_db
def test_import_rejects_a_measurement_file_named_twice():
    # Stored once for each time it is named, but in the archive only once
    filename = _container_with_measurements(2)

    def name_the_first_file_twice(meta):
        first, second = meta["surfaces"][0]["topographies"]
        second["datafile"]["original"] = first["datafile"]["original"]

    _import_fails(_rewrite_index(filename, name_the_first_file_twice),
                  "more than once")


@pytest.mark.django_db
def test_import_rejects_an_attachment_naming_a_measurement_file():
    # As above, with the file named once as a measurement, once as an
    # attachment
    filename = _container_with_attachments([("a.txt", b"a")])

    def point_attachment_at_measurement(meta):
        surface = meta["surfaces"][0]
        surface["attachments"][0]["file"] = (
            surface["topographies"][0]["datafile"]["original"]
        )

    _import_fails(_rewrite_index(filename, point_attachment_at_measurement),
                  "more than once")


@pytest.mark.django_db
def test_import_rejects_too_many_measurements(settings):
    # Each measurement is rows in the database and a file in storage; tiny
    # files fit many into an archive within the limits on bytes
    settings.TOPOBANK_MAX_MEASUREMENTS_PER_IMPORT = 3
    # Counted over all datasets of the archive: 2 x 2 is one too many
    filename = _container_with_measurements(2, nb_surfaces=2)
    _import_fails(filename, "at most 3")


@pytest.mark.django_db
def test_import_rejects_too_many_datasets(settings):
    # Each dataset is rows in the database, even one without measurements, so
    # the cap on measurements does not bound them: ten MiB of metadata hold
    # hundreds of thousands of empty datasets
    settings.TOPOBANK_MAX_SURFACES_PER_IMPORT = 2
    filename = _container_with_measurements(1, nb_surfaces=3)
    _import_fails(filename, "at most 2")


@pytest.mark.django_db
def test_import_counts_only_the_files_it_reads(settings):
    # Files the metadata does not refer to (squeezed copies, README, licences)
    # are never read, so they do not count towards the total: a 1 MiB file
    # over the limit is accepted
    filename = _container_with_attachments([])
    with zipfile.ZipFile(filename, "a", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("unread.bin", bytes(1024**2))
    settings.TOPOBANK_MAX_CONTAINER_IMPORT_BYTES = _read_total(filename)
    try:
        with zipfile.ZipFile(filename, mode="r") as zf:
            (imported,) = import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    assert imported.topography_set.count() == 1


def _as_legacy(filename, change=lambda meta: None):
    """Copy of the container with its metadata in a legacy meta.yml instead of
    index.json, `change` applied to it first. PyYAML writes an object that
    appears more than once as an anchor and aliases."""
    with zipfile.ZipFile(filename) as zf:
        meta = json.loads(zf.read("index.json"))
    change(meta)
    return _replace_members(
        filename,
        {"index.json": None, "meta.yml": yaml.safe_dump(meta).encode()},
    )


@pytest.mark.django_db
def test_import_of_a_legacy_container():
    # Containers exported before index.json existed carry only meta.yml; they
    # must still import with the stricter YAML loader
    filename = _as_legacy(_container_with_measurements(2))
    try:
        with zipfile.ZipFile(filename, mode="r") as zf:
            (imported,) = import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    assert imported.topography_set.count() == 2


@pytest.mark.django_db
def test_import_rejects_yaml_aliases():
    # Aliases make a small file describe a large one: here 100 datasets of
    # 100 measurements each, which no export ever wrote. Kept small: without
    # the refusal, a later check fails on the expanded metadata instead of
    # the test expanding it to gigabytes
    def repeat(meta):
        surface = meta["surfaces"][0]
        surface["topographies"] = [surface["topographies"][0]] * 100
        meta["surfaces"] = [surface] * 100

    filename = _as_legacy(_container_with_measurements(1), repeat)
    with zipfile.ZipFile(filename) as zf:
        assert zf.getinfo("meta.yml").file_size < 10_000
    _import_fails(filename, "aliases")


#
# Values the database bounds. The import builds its objects straight from the
# metadata, without the serializers that check an upload, so a value too long
# for its column used to fail in the database halfway through the import. The
# limits come from the models, so the tests follow them if they change.
#


def _max_length(model, field):
    return model._meta.get_field(field).max_length


# Each `_set_*` puts `value` into one field of the first dataset or measurement


def _set_surface_name(meta, value):
    meta["surfaces"][0]["name"] = value


def _set_category(meta, value):
    meta["surfaces"][0]["category"] = value


def _set_surface_tag(meta, value):
    meta["surfaces"][0]["tags"] = [value]


def _set_measurement_tag(meta, value):
    meta["surfaces"][0]["topographies"][0]["tags"] = [value]


def _set_instrument_name(meta, value):
    meta["surfaces"][0]["topographies"][0]["instrument"] = {"name": value}


def _set_measurement_name(meta, value):
    meta["surfaces"][0]["topographies"][0]["name"] = value


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change, value, match",
    # One character over each limit, or a value the column does not allow
    [
        (
            _set_surface_name,
            lambda: "s" * (_max_length(Surface, "name") + 1),
            "dataset name",
        ),
        # The column holds three characters: `exp`, `sim` or `dum`
        (_set_category, lambda: "experimental", "category"),
        (
            _set_surface_tag,
            lambda: "t" * (_max_length(Tag, "name") + 1),
            "tag",
        ),
        (
            _set_measurement_tag,
            lambda: "t" * (_max_length(Tag, "name") + 1),
            "tag",
        ),
        (
            _set_instrument_name,
            lambda: "i" * (_max_length(Topography, "instrument_name") + 1),
            "instrument name",
        ),
        # The name of a measurement names its data file, in the database and
        # in storage, so it is held to what an attachment's name is
        (
            _set_measurement_name,
            lambda: "m" * (_max_length(Manifest, "filename") + 1),
            "not a valid measurement name",
        ),
        # A path out of the measurement's folder in storage
        (_set_measurement_name, lambda: "../m.txt", "not a valid measurement name"),
    ],
)
def test_import_rejects_metadata_the_database_cannot_hold(change, value, match):
    # Refused with a ValueError before anything is created (`_import_fails`
    # checks both), not with a DataError from the database halfway through
    filename = _rewrite_index(
        _container_with_attachments([("a.txt", b"a")]),
        lambda meta: change(meta, value()),
    )
    _import_fails(filename, match)


def _duplicate_property(meta):
    meta["surfaces"][0]["properties"] = [
        {"name": "p", "value": 1},
        {"name": "p", "value": 2},
    ]


def _duplicate_measurement(meta):
    topographies = meta["surfaces"][0]["topographies"]
    topographies[1]["name"] = topographies[0]["name"]


def _duplicate_dataset_attachment(meta):
    attachments = meta["surfaces"][0]["attachments"]
    attachments[1]["filename"] = attachments[0]["filename"]


def _duplicate_measurement_attachment(meta):
    attachments = meta["surfaces"][0]["topographies"][0]["attachments"]
    attachments[1]["filename"] = attachments[0]["filename"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "build, change",
    [
        (lambda: _container_with_attachments([]), _duplicate_property),
        (lambda: _container_with_measurements(2), _duplicate_measurement),
        (
            lambda: _container_with_attachments([("a.txt", b"a"), ("b.txt", b"b")]),
            _duplicate_dataset_attachment,
        ),
        (
            lambda: _container_with_attachments(
                [], [("a.txt", b"a"), ("b.txt", b"b")]
            ),
            _duplicate_measurement_attachment,
        ),
    ],
    ids=["property", "measurement", "dataset attachment", "measurement attachment"],
)
def test_import_rejects_names_the_database_holds_once(build, change):
    # The database holds each of these names once per dataset (properties,
    # measurements) or per folder (attachments). A second would be refused by
    # the database only after files were stored, so it is refused before
    # anything is created
    filename = _rewrite_index(build(), change)
    stored, storage, patch = _stored_names()
    with patch:
        _import_fails(filename, "more than one")
    assert not stored


@pytest.mark.django_db
def test_import_accepts_the_same_name_in_different_places():
    # Two datasets may have a property and a measurement of the same name, and
    # a dataset an attachment of the same name as one of its measurement's:
    # each is in another dataset or folder
    def change(meta):
        for surface in meta["surfaces"]:
            surface["properties"] = [{"name": "p", "value": 1}]
        second = meta["surfaces"][1]["topographies"][0]
        second["name"] = meta["surfaces"][0]["topographies"][0]["name"]
        meta["surfaces"][0]["attachments"] = [
            {"filename": "a.txt", "file": "dataset-a.txt"}
        ]
        meta["surfaces"][0]["topographies"][0]["attachments"] = [
            {"filename": "a.txt", "file": "measurement-a.txt"}
        ]

    filename = _replace_members(
        _rewrite_index(_container_with_measurements(1, nb_surfaces=2), change),
        {"dataset-a.txt": b"a", "measurement-a.txt": b"b"},
    )
    try:
        with zipfile.ZipFile(filename) as zf:
            surfaces = import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    assert len(surfaces) == 2


@pytest.mark.django_db
@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_export_leaves_out_a_property_that_is_not_finite(value):
    # Such a value is refused today, but may have been stored before
    surface = SurfaceFactory()
    bad = PropertyFactory(surface=surface, name="bad", value=1.0, unit="m")
    Property.objects.filter(pk=bad.pk).update(value_numerical=value)
    PropertyFactory(surface=surface, name="good", value=1.5, unit="m")
    filename = _export_to_tempfile([surface])
    try:
        with zipfile.ZipFile(filename) as zf:
            (meta,) = json.loads(zf.read("index.json"))["surfaces"]
            (imported,) = import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    assert meta["properties"] == [{"name": "good", "value": 1.5, "unit": "m"}]
    assert [(p.name, p.value) for p in imported.properties.all()] == [("good", 1.5)]


@pytest.mark.django_db
@pytest.mark.parametrize("rewrite", [_rewrite_index, _as_legacy])
@pytest.mark.parametrize("value", [None, float("inf"), float("nan")])
def test_import_skips_a_property_that_is_not_finite(value, rewrite, caplog):
    # Older versions wrote NaN as null and an infinity as `Infinity`
    def change(meta):
        meta["surfaces"][0]["properties"] = [
            {"name": "bad", "value": value, "unit": "m"},
            {"name": "text", "value": "Infinity"},
        ]

    filename = rewrite(_container_with_measurements(1), change)
    try:
        with zipfile.ZipFile(filename) as zf:
            (imported,) = import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    assert [(p.name, p.value) for p in imported.properties.all()] == [
        ("text", "Infinity")
    ]
    assert "Skipping property 'bad'" in caplog.text


@pytest.mark.django_db
def test_import_accepts_metadata_at_the_database_limits():
    # Exactly at each limit fits the column, so the checks must not be off by
    # one; the import then succeeds
    def at_the_limits(meta):
        _set_surface_name(meta, "s" * _max_length(Surface, "name"))
        _set_surface_tag(meta, "t" * _max_length(Tag, "name"))
        _set_instrument_name(meta, "i" * _max_length(Topography, "instrument_name"))
        _set_measurement_name(meta, "m" * _max_length(Manifest, "filename"))

    filename = _rewrite_index(_container_with_attachments([]), at_the_limits)
    try:
        with zipfile.ZipFile(filename, mode="r") as zf:
            (imported,) = import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    assert imported.name == "s" * _max_length(Surface, "name")


#
# Archives zipfile cannot read as they are. Each must be refused with a
# ValueError that says what is wrong, like the other checks, not with whatever
# zipfile raises; the metadata file and the files it names are read alike.
#


def _member(filename, which):
    return "index.json" if which == "metadata" else _measurement_name(filename)


# Flag bits and the compression method are at bytes 8 and 10 of a central
# directory entry, the ones zipfile goes by


def _set_flag(bit):
    return [(8, "<H", lambda flags: flags | bit)]


def _set_method(method):
    return [(10, "<H", lambda _: method)]


@pytest.mark.django_db
@pytest.mark.parametrize("which", ["metadata", "measurement"])
@pytest.mark.parametrize(
    "central, match",
    [
        (_set_flag(0x1), "encrypted"),
        # Compressed patched data, and strong encryption
        (_set_flag(0x20), "not supported"),
        (_set_flag(0x40), "encrypted"),
        # bzip2, which zipfile reads but no writer of containers uses, and a
        # method zipfile does not know
        (_set_method(zipfile.ZIP_BZIP2), "compression"),
        (_set_method(99), "compression"),
    ],
)
def test_import_rejects_members_zipfile_cannot_read(which, central, match):
    filename = _container_with_attachments([])
    _patch_entry(filename, _member(filename, which), central=central)
    _import_fails(filename, match)


@pytest.mark.django_db
@pytest.mark.parametrize("which", ["metadata", "measurement"])
def test_import_rejects_an_invalid_name_in_a_local_header(which):
    # The local header says its name is UTF-8, and it is not: zipfile fails to
    # decode it when it opens the member, which only reading notices
    filename = _container_with_attachments([])
    with zipfile.ZipFile(filename) as zf:
        offset = zf.getinfo(_member(filename, which)).header_offset
    data = bytearray(open(filename, "rb").read())
    struct.pack_into("<H", data, offset + 6,
                     struct.unpack_from("<H", data, offset + 6)[0] | 0x800)
    data[offset + 30] = 0xFF
    open(filename, "wb").write(bytes(data))
    _import_fails(filename, "damaged")


@pytest.mark.django_db
def test_import_rejects_an_archive_without_metadata():
    filename = _container_with_attachments([])
    _import_fails(_replace_members(filename, {"index.json": None}), "neither")


@pytest.mark.django_db
@pytest.mark.parametrize("which", ["measurement", "attachment"])
def test_import_records_the_size_of_the_file_in_the_archive(tmp_path, which):
    # Django takes the size of a file it is given from the file of that name
    # on the server, if there is one; a member of an archive is named as the
    # archive says, so a member named like a server file was recorded with
    # that file's size
    host_file = tmp_path / "host-file"
    host_file.write_bytes(b"h" * 12345)
    filename = _container_with_attachments([("a.txt", b"a" * 100)])
    with zipfile.ZipFile(filename) as zf:
        meta = json.loads(zf.read("index.json"))
    surface = meta["surfaces"][0]
    if which == "measurement":
        reference = surface["topographies"][0]["datafile"]
        key = "original"
    else:
        reference = surface["attachments"][0]
        key = "file"
    with zipfile.ZipFile(filename) as zf:
        content = zf.read(reference[key])
    old_name, reference[key] = reference[key], str(host_file)
    filename = _replace_members(filename, {
        old_name: None,
        str(host_file): content,
        "index.json": json.dumps(meta).encode(),
    })
    try:
        with zipfile.ZipFile(filename, mode="r") as zf:
            (imported,) = import_container_zip(zf, UserFactory())
    finally:
        os.remove(filename)
    if which == "measurement":
        manifest = imported.topography_set.get().datafile
    else:
        manifest = imported.attachments.files.get()
    assert manifest.size_bytes == len(content) != 12345
