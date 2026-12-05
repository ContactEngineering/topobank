"""Processing steps: the derived files a deployment generates for a measurement.

Inspecting a data file has two parts. Reading its metadata (channels, sizes,
units, instrument, bandwidth, ...) is the same for every deployment and lives in
`inspection`. Which derived files are generated from the data
depends on what the deployment's frontend needs: a thumbnail, a zoomable view of
the heights, JPEG deep zoom images, mesh maps. Only the squeezed datafile is
written for every deployment; this module ships a thumbnail and a height pyramid
step besides, and a deployment adds its own.
Each such file (or set of files) is written by a *step*, and the steps a
deployment runs are listed in the setting ``TOPOBANK_PROCESSING_STEPS``.

All files of a measurement's steps go into one folder, `Topography.derived`, under
names that are fixed per step (`squeezed.nc`, `thumbnail.<format>`,
`pyramid.ozx`, ...). A step names the files it owns with `owns`, so that one
step's files can be regenerated without the others'.

A step is any object with these attributes (no base class is required, so a
package can provide a step without depending on topobank):

``name`` : str
    Unique name; the key of the step in an `InspectionResult` and in
    `Topography.processing_steps`.
``version`` : str
    Changes whenever the files the step writes change. A measurement processed
    with another version (or other options) counts as out of date (see the
    management command ``reprocess_outdated``).
``required`` : bool
    Whether a measurement is incomplete without the step's files. A failure of
    any step is recorded and logged and does not fail the processing; that of a
    required step is logged as an error.
``applies_to(adapter) -> bool``
    Whether the step applies to measurements of the kind `adapter` handles
    (see `kinds`).
``owns(filename) -> bool``
    Whether `filename` in the derived folder is one of the step's files.
``check() -> None`` (optional)
    Raise if the step cannot run here (a package it needs is missing). Called
    when the step is resolved, so that a run fails before it reads the file.
``write(data, adapter, params, options, save) -> None``
    Write the step's files for the data object `data`, handing each local file to
    `save(filename, path)`. `params` are the measurement's
    `InspectionParameters`, `options` the step's entry of
    ``TOPOBANK_PROCESSING_STEP_OPTIONS`` (a dict, empty by default).

The steps are named in the processing request (`InspectionParameters.steps`) by
the name of a built-in step or the import path of an object (or a class, which is
instantiated), so that a processing backend in another process needs no Django
settings to resolve them; it needs only the packages that provide them.

Like the rest of this package, this module imports no Django.
"""

import hashlib
import importlib
import json
import os
import tempfile

import SurfaceTopography

from .files import (  # noqa: F401
    CANONICAL_DATAFILE_FORMAT,
    DEEPZOOM_FILENAME,
    PYRAMID_FILENAME,
    SQUEEZED_FILENAME,
    THUMBNAIL_STEM,
    thumbnail_filename,
)


class SqueezedStep:
    """The squeezed datafile: the measurement with all its filters applied, as
    NetCDF, which `Topography.read` reads instead of the raw file while it is
    current (of this version, and written with the measurement's parameters as
    they are).

    Every deployment runs it. Its version includes SurfaceTopography's, which
    reads the file: a reader fix makes the squeezed files out of date, so that
    `read` goes back to the raw file at once and `reprocess_outdated` renews
    them. A bump of the step's own number may change the values written, never
    the layout (see the tests of the layout). Not `required`: a measurement is
    read from its raw file without it.
    """

    name = "squeezed"
    version = f"2-st{SurfaceTopography.__version__}"
    required = False

    def applies_to(self, adapter):
        return adapter.has_canonical_file

    def owns(self, filename):
        return filename == SQUEEZED_FILENAME

    def write(self, data, adapter, params, options, save):
        with tempfile.NamedTemporaryFile(suffix=f".{CANONICAL_DATAFILE_FORMAT}") as tmp:
            adapter.write_canonical_file(data, tmp.name)
            save(SQUEEZED_FILENAME, tmp.name)


class ThumbnailStep:
    """A thumbnail image, `thumbnail.<TOPOBANK_THUMBNAIL_FORMAT>`."""

    name = "thumbnail"
    version = "1"
    required = True

    def applies_to(self, adapter):
        return True

    def owns(self, filename):
        return filename.startswith(f"{THUMBNAIL_STEM}.")

    def write(self, data, adapter, params, options, save):
        from .rendering import visualization_topography

        image = adapter.render_thumbnail(
            visualization_topography(
                data, params.detrend_mode, params.visualization_detrend_mode
            ),
            format=params.thumbnail_format,
        )
        with tempfile.NamedTemporaryFile() as tmp:
            tmp.write(image.getvalue())
            tmp.flush()
            save(thumbnail_filename(params.thumbnail_format), tmp.name)


class PyramidStep:
    """The height pyramid of a map: its height values at every zoom level in a
    single file (`pyramid.ozx`, a zipped OME-Zarr), which an interactive viewer
    reads with HTTP range requests. Shows the map as the thumbnail does
    (`rendering.visualization_topography`).

    Needs the `pyramid` extra (zarr).
    """

    name = "pyramid"
    version = "1"
    required = True

    def check(self):
        try:
            import SurfaceTopography.IO.ZarrPyramid  # noqa: F401
            import zarr  # noqa: F401
        except ImportError as exc:
            raise ImportError(
                "The processing step 'pyramid' needs zarr: install "
                "topobank-file-processing[pyramid]."
            ) from exc

    def applies_to(self, adapter):
        return adapter.has_deepzoom

    def owns(self, filename):
        return filename == PYRAMID_FILENAME

    def write(self, data, adapter, params, options, save):
        from .rendering import visualization_topography

        data = visualization_topography(
            data, params.detrend_mode, params.visualization_detrend_mode
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, PYRAMID_FILENAME)
            data.to_zarr_pyramid(path)
            save(PYRAMID_FILENAME, path)


#: The built-in steps, by name
BUILTIN_STEPS = {
    step.name: step for step in (SqueezedStep(), ThumbnailStep(), PyramidStep())
}

#: The steps every deployment runs, whatever it configures
MANDATORY_STEPS = (SqueezedStep.name,)

#: The steps of a deployment that configures none (`TOPOBANK_PROCESSING_STEPS`).
#: Which images a measurement needs is for its frontend to say: the thumbnail
#: and the pyramid are shipped, and listed by the deployments that show them.
DEFAULT_STEPS = (SqueezedStep.name,)


def _import(path):
    module_path, _, attribute = path.rpartition(".")
    if not module_path:
        raise ImportError(f"'{path}' is neither a built-in step nor an import path.")
    return getattr(importlib.import_module(module_path), attribute)


_resolved = {}


def resolve_step(spec):
    """The step `spec` names: a built-in step's name, or the import path of a step
    object (or of a class, which is instantiated once). Raises what the step's
    `check` raises, if it cannot run here."""
    try:
        return _resolved[spec]
    except KeyError:
        pass
    if spec in BUILTIN_STEPS:
        step = BUILTIN_STEPS[spec]
    else:
        step = _import(spec)
        if isinstance(step, type):
            step = step()
        for attribute in ("name", "version", "applies_to", "owns", "write"):
            if not hasattr(step, attribute):
                raise TypeError(f"Processing step '{spec}' has no `{attribute}`.")
    check = getattr(step, "check", None)
    if check is not None:
        check()
    _resolved[spec] = step
    return step


def resolve_steps(specs):
    """The steps `specs` name, mandatory steps first and each name once."""
    steps = {}
    for spec in tuple(MANDATORY_STEPS) + tuple(specs):
        step = resolve_step(spec)
        if step.name in steps and steps[step.name] is not step:
            raise ValueError(f"Two processing steps are named '{step.name}'.")
        steps[step.name] = step
    return list(steps.values())


def step_version(step, options=None):
    """The version a step's files are recorded with: its own version, and, where
    the deployment passes it options, a digest of them, so that changing the
    options makes measurements out of date just as a new version does."""
    version = str(step.version)
    if options:
        digest = hashlib.sha256(
            json.dumps(options, sort_keys=True, default=str).encode()
        ).hexdigest()[:12]
        version = f"{version}+{digest}"
    return version
