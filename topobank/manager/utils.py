import base64
import functools
import json
import logging
import os
import tempfile
from typing import Optional

import markdown2
import numpy as np
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.files import File
from django.db import models
from SurfaceTopography import open_topography
from SurfaceTopography.IO import ReaderBase
from SurfaceTopography.IO import readers as surface_topography_readers
from SurfaceTopography.IO.DZI import write_dzi
from SurfaceTopography.IO.ZarrPyramid import write_zarr_pyramid
from SurfaceTopography.Support.UnitConversion import (
    get_unit_conversion_factor,
    length_units,
    suggest_length_unit,
)

_log = logging.getLogger(__name__)

# Length units offered in the UI (mirrors Topography.LENGTH_UNIT_CHOICES). The
# natural-unit suggestion is clamped to this set so we never propose a unit the
# frontend cannot display/select.
_NATURAL_LENGTH_UNITS = {"km", "m", "mm", "µm", "nm", "Å", "pm"}


def to_natural_length_unit(size_x, size_y, unit):
    """
    Convert physical sizes to the most "natural" length unit, i.e. the one that
    represents the extent with the fewest digits (e.g. 9999.999 nm -> ~10 µm,
    6306280.9 nm -> ~6.31 mm).

    This is the single place where physical-size unit conversion happens for
    display and editing. Returns ``(size_x, size_y, unit)`` with the sizes
    rescaled to the suggested unit. If conversion is not possible (missing or
    unknown unit, zero extent, or a suggestion that is not an offered unit) the
    inputs are returned unchanged.
    """
    if unit is None or unit not in length_units or size_x is None:
        return size_x, size_y, unit

    to_meters = get_unit_conversion_factor(unit, "m")
    extent_m = abs(size_x)
    if size_y is not None:
        extent_m = max(extent_m, abs(size_y))
    extent_m *= to_meters
    if extent_m == 0:
        return size_x, size_y, unit

    natural = suggest_length_unit("linear", extent_m, extent_m)
    if natural == unit or natural not in _NATURAL_LENGTH_UNITS:
        return size_x, size_y, unit

    factor = get_unit_conversion_factor(unit, natural)
    new_x = size_x * factor
    new_y = size_y * factor if size_y is not None else None
    return new_x, new_y, natural


class TopographyFileException(Exception):
    pass


class TopographyFileFormatException(TopographyFileException):
    pass


class TopographyFileReadingException(TopographyFileException):

    def __init__(self, fname, detected_format, message):
        self._fname = fname
        self._detected_format = detected_format
        self._message = message

    def __str__(self):
        return "Error loading file '{}' (assuming format '{}'): {}".format(
            self._fname, self._detected_format, self._message
        )

    @property
    def detected_format(self):
        return self._detected_format

    @property
    def message(self):
        return self._message


#: Curvature below which a fitted paraboloid is treated as flat. The least-squares
#: fit of a plane leaves quadratic coefficients at the level of numerical noise
#: (~1e-18 / length²), and inverting those yields radii of order 1e17 length
#: units. Scaled by the scan size, genuine curvatures sit many orders of magnitude
#: above this.
_FLAT_CURVATURE = 1e-9


def detrend_parameters(st_topo):
    """
    The trend that was subtracted from a measurement, in physical units.

    A detrended topography carries the coefficients of the polynomial it removed,
    but in units of fractional position (`x = index / nb_grid_pts`), which are not
    meaningful to report. They are converted here: slopes to the dimensionless
    ratio of height over lateral distance, curvatures to a radius in the lateral
    unit of the measurement.

    The mixed term of a fitted paraboloid is left out. It is part of the removed
    trend, but it does not describe a radius in either lateral direction, which is
    what a reader is after.

    Parameters
    ----------
    st_topo : SurfaceTopography.HeightContainer.AbstractHeightContainer
        Topography, as returned by `detrend`.

    Returns
    -------
    dict
        Keys `slope_x`, `slope_y`, `radius_x` and `radius_y`, each present only
        where the fit determines it: a detrend mode that only subtracts the mean
        yields an empty dict, a line scan has no `y` component, and a direction the
        fit found to be flat has no radius. Radii are in the lateral unit of the
        measurement.
    """
    coeffs = getattr(st_topo, "coeffs", None)
    if coeffs is None:
        # Not a detrended topography; nothing was fitted.
        return {}

    directions = ["x", "y"][: st_topo.dim]
    sizes = st_topo.physical_sizes
    parameters = {}

    # A fit on a uniform grid is parameterized in fractional position
    # (`x = index / nb_grid_pts`), so its linear coefficients have to be divided
    # by the extent of the scan; a fit on a nonuniform line scan uses the real
    # positions and is already per unit length.
    extents = sizes if st_topo.is_uniform else (1,) * len(directions)

    # coeffs[0] is the offset, followed by one linear coefficient per direction.
    # A mode that only subtracts the mean stops after the offset.
    for index, (direction, extent) in enumerate(zip(directions, extents), start=1):
        if len(coeffs) > index:
            parameters[f"slope_{direction}"] = float(coeffs[index]) / extent

    # `curvatures` returns 1/R per direction, followed by the mixed term, and
    # already accounts for the parameterization of the fit.
    curvatures = getattr(st_topo, "curvatures", ())
    for direction, size, curvature in zip(directions, sizes, curvatures):
        if abs(curvature) * size > _FLAT_CURVATURE:
            parameters[f"radius_{direction}"] = 1 / float(curvature)

    return parameters


def undefined_data_fraction(st_topo):
    """
    Fraction of the data points of a measurement that carry no value, in [0, 1].

    The number describes the data as it was *measured*, not the filtered
    instance: a topography with filling enabled reports no undefined data by
    definition (`interpolate_undefined_data_harmonic` overrides
    `has_undefined_data` to False and replaces the mask with interpolated
    values), so asking the instance itself would report zero for exactly those
    measurements where the answer matters. The mask is therefore read from the
    bottom of the pipeline, which is the node holding the data as read from the
    file.

    Parameters
    ----------
    st_topo : SurfaceTopography.HeightContainer.AbstractHeightContainer
        Topography, possibly the result of a chain of filters.

    Returns
    -------
    float or None
        The fraction of undefined data points, or None for an empty topography.
    """
    while hasattr(st_topo, "parent_topography"):
        st_topo = st_topo.parent_topography
    # Topographies without any undefined data carry a plain array rather than a
    # masked one; `getmaskarray` returns an all-False mask for those.
    mask = np.ma.getmaskarray(st_topo.heights())
    if mask.size == 0:
        return None
    return float(mask.sum()) / mask.size


def mangle_content_type(obj, default_app_label="manager"):
    """Mangle content type into a string that can be used as a Javascript variable name"""
    if not isinstance(obj, ContentType):
        obj = ContentType.objects.get_for_model(obj)
    app_label, name = obj.natural_key()
    if app_label == default_app_label:
        return name
    else:
        return f"{app_label}_{name}"


def demangle_content_type(s, default_app_label="manager"):
    """Return content type given its mangled string representation"""
    s = s.split("_", maxsplit=1)
    if len(s) == 1:
        return ContentType.objects.get_by_natural_key(default_app_label, *s)
    else:
        return ContentType.objects.get_by_natural_key(*s)


def get_reader_infos():
    reader_infos = []
    for reader_class in surface_topography_readers:
        # noinspection PyBroadException
        try:
            # some reader classes have no description yet
            descr = reader_class.description()
        except Exception:
            descr = "*description not yet available*"

        descr = markdown2.markdown(descr, extras=["fenced-code-blocks"])

        reader_infos.append((reader_class.name(), reader_class.format(), descr))

    return reader_infos


def get_topography_reader(
    filefield: models.FileField, format: Optional[str] = None
) -> ReaderBase:
    """Returns SurfaceTopography.IO.ReaderBase object.

    Parameters
    ----------

    filefield: models.FileField instance
        reference to file which should be opened by the reader
    format: str, optional
        specify in which format the file should be interpreted;
        if not given, the format is determined automatically

    Returns
    -------
        Instance of a `ReaderBase` subclass according to the format.
    """
    if not hasattr(filefield, "mode"):
        # Workaround such that the SurfaceTopography module recognizes this as a binary
        # stream
        filefield.mode = "rb"
    if hasattr(filefield.file, "seek"):
        # make sure the file is rewound
        filefield.file.seek(0)
    reader = open_topography(filefield, format=format)
    return reader


def subjects_to_dict(subjects):
    """
    Returns a dictionary suitable for passing subjects (topography,
    surfaces or surface collections) in an AJAX call.

    Each content type from the given subjects is represented as key.
    Each subject is represented by an id in the array of integers.

    Parameters
    ----------
    subjects : list of Topography or Surface or Tag
        Subjects for serialization

    Returns
    -------
    A dictionary with
        key : str
            Mangled content type string
        values : list
            Integers with object ids for given content type (key)
    """
    tmp = {}  # key: ContentType, value: list of subject ids
    for sub in subjects:
        ct = ContentType.objects.get_for_model(sub)  # uses cache internally
        if ct not in tmp:
            tmp[ct] = []
        if ct.name == "tag":
            tmp[ct].append(sub.name)
        else:
            tmp[ct].append(sub.id)

    return {mangle_content_type(ct): sub_ids for ct, sub_ids in tmp.items()}


def subjects_from_dict(subjects_dict, user=None, function=None):
    """
    Return subject instances from ids given as a dictionary.

    Each content type from the given subjects is represented as key.
    Each subject is represented by an id in the array of integers.

    Parameters
    ----------
    subjects_dict : dict
        A dictionary with
            key : str
                Mangled content type string
            values : list
                Integers with object ids for given content type (key)
    user : topobank.users.models.User, optional
        User object. Function performs a permissions check if present.
        (Default: None)
    function : Workflow, optional
        If given an analysis function, the subjects returned will
        be filtered so only subjects are included which have
        an implementation for the given function. (Default: None)

    Returns
    -------
    List of subject instances (e.g. Topography or Surface)
    """

    # Build list with potential subjects
    subjects = []
    for subject_app_label_and_model, subject_ids in subjects_dict.items():
        ct = demangle_content_type(subject_app_label_and_model)
        if function:
            if not function.is_implemented_for_type(ct):
                # skip these subjects
                continue
        query = None
        for so_id in subject_ids:
            if ct.name == "tag":
                q = models.Q(name=so_id)
            else:
                q = models.Q(id=so_id)
            query = q if query is None else query | q
        if query is None:
            # skip these subjects
            continue
        subjects += [s for s in ct.get_all_objects_for_this_type().filter(query)]

    if subjects == []:
        # Skip permissions check
        return []

    # Check permissions is user is specified
    if user is not None:
        # Build list of related surfaces
        related_surfaces = [s.get_related_surfaces() for s in subjects]
        if related_surfaces == []:
            # Nothing to check
            return []
        unique_surfaces = set(
            [s for s in functools.reduce(lambda x, y: x + y, related_surfaces, [])]
        )
        if len(unique_surfaces) == 0:
            # Nothing to check (but should not really happen)
            return []
        permissions = [
            all([s.has_permission(user, "view") for s in r]) for r in related_surfaces
        ]

        # Filter only those subjects that have view permissions
        subjects = [s for s, p in zip(subjects, permissions) if p]

    return subjects


def dict_to_base64(d):
    """URL-safe base64 encoding of a dictionary."""
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode()


def dict_from_base64(s):
    """Return dictionary given a base64 encoded variant"""
    return json.loads(base64.urlsafe_b64decode(s.encode()).decode())


def subjects_to_base64(subjects):
    """
    Turns and encode URL into a list of subjects.

    Parameters
    ----------
    url : str
        Encoded subjects

    Returns
    -------
    List of subject instances (e.g. Topography or Surface)
    """
    return dict_to_base64(subjects_to_dict(subjects))


def subjects_from_base64(subjects, user=None, function=None):
    """
    Returns a string suitable for passing subjects (topography,
    surfaces or surface collections) in an URL.

    Parameters
    ----------
    subjects : list of Topography or Surface or Tag
        Subjects for serialization

    Returns
    -------
    Encoded dictionary object.
    """
    return subjects_from_dict(dict_from_base64(subjects), user=user, function=function)


def mailto_link_for_reporting_an_error(subject, info, err_msg, traceback) -> str:
    """Use this to create a mail body for reporting an error.

    :param subject: mail subject (str)
    :param info: some text about the context, where the error happened (str)
    :param err_msg: error message (str)
    :param traceback: as reported by traceback.format_exc() (str)
    :return: a string which can be used in a mailto link for the mail body
    """
    body = body_for_mailto_link_for_reporting_an_error(info, err_msg, traceback)
    return f"mailto:{settings.CONTACT_EMAIL_ADDRESS}?subject={subject}&body={body}"


def body_for_mailto_link_for_reporting_an_error(info, err_msg, traceback) -> str:
    """Use this to create a mail body for reporting an error.

    :param info: some text about the context, where the error happened
    :param err_msg: error message
    :param traceback: as reported by traceback.format_exc()
    :return: a string which can be used in a mailto link for the mail body
    """

    body = (
        "Hey there,\n\n"
        "I've problems with 'contact.engineering'.\n\nHere are some details:\n\n"
        f"Context: {info}\n"
        f"Error message: {err_msg}\n"
    )

    body += "Traceback:\n"

    body += "-" * 72 + "\n"
    body += f"\n{traceback}\n"
    body += "-" * 72 + "\n"
    body += "\n\nBest, <your name>"

    # change characters to we can use this in a link
    body = body.replace("\n", "%0D%0A")
    return body


# Zoomable height pyramid (zipped OME-Zarr) next to the JPG pyramid in the
# deepzoom folder of a topography
PYRAMID_FILENAME = "pyramid.ozx"


def render_deepzoom(
    data,
    folder,
    physical_sizes=None,
    unit=None,
    quality=95,
    colorbar_title=None,
    cmap=None,
    storage_prefix="",
    generate_pyramid=True,
):
    """
    Make JPG Deep Zoom Image (DZI) files given data on a two-dimensional grid.

    The DZI format specifies multiple files:
        1. A JSON file containing structural information on the file
        2. A set of image files at different zoom levels

    Optionally also writes the height values as a zoomable pyramid in a
    single file, `PYRAMID_FILENAME`: a zipped OME-Zarr that the interactive
    viewer reads with HTTP range requests.

    Parameters
    ----------
    data : :obj:SurfaceTopography.Topogaphy or :obj:numpy.ndarray
        Data container holding the 2D data set.
    folder : topobank.files.models.ManifestSet
        ManifestSet containing the Deep Zoom Image files.
    physical_sizes : tuple of float, optional
        Physical sizes of the two-dimensional map, if not specified by `data`.
        (Default: None)
    unit : str, optional
        Length unit of the physical sizes, if not specified by `data`.
        (Default: None)
    quality : int, optional
        Quality of JPG, passed to Pillow's `save` function.
    colorbar_title : str, optional
        Title of colorbar; this information is dumped into the metadata json
        and a proprietary extension to the official DZI format.
        (Default: None)
    cmap : str, optional
        Name of colormap; this information is dumped into the metadata json
        and a proprietary extension to the official DZI format.
        (Default: None)
    storage_prefix : str, optional
        Prefix to attach in front of the DZI filenames. (Default: '')
    generate_pyramid : bool, optional
        If True, also write the height pyramid for the interactive viewer.
        (Default: True)
    """
    with tempfile.TemporaryDirectory() as tmpdirname:
        try:
            # This is a Topography
            filenames = data.to_dzi(
                "dzi",
                root_directory=tmpdirname,
                meta_format="json",
                quality=quality,
                cmap=cmap,
            )
        except AttributeError:
            # This is likely just a numpy array
            if physical_sizes is None or unit is None:
                raise ValueError(
                    "You need to provide `physical_sizes` and `unit` when visualizing "
                    "numpy arrays."
                )
            filenames = write_dzi(
                data,
                "dzi",
                physical_sizes,
                unit,
                root_directory=tmpdirname,
                meta_format="json",
                quality=quality,
                colorbar_title=colorbar_title,
                cmap=cmap,
            )
        for filename in filenames:
            # Strip tmp directory
            storage_filename = os.path.join(
                storage_prefix, filename[len(tmpdirname) + 1:]
            )
            # Upload to S3
            folder.save_file(storage_filename, "der", File(open(filename, mode="rb")))

        # Height pyramid for the interactive viewer, in a single file
        if generate_pyramid:
            filename = os.path.join(tmpdirname, PYRAMID_FILENAME)
            # Decide by type rather than by catching AttributeError, which
            # would hide an error raised inside the topography's writer
            if hasattr(data, "to_zarr_pyramid"):
                # This is a Topography
                data.to_zarr_pyramid(filename)
            else:
                # A numpy array; the sizes and unit were checked above. The
                # colormap is a property of the JPG pyramid, not of the heights.
                write_zarr_pyramid(
                    data,
                    filename,
                    physical_sizes,
                    unit,
                    colorbar_title=colorbar_title,
                )
            with open(filename, mode="rb") as f:
                folder.save_file(
                    os.path.join(storage_prefix, PYRAMID_FILENAME), "der", File(f)
                )
