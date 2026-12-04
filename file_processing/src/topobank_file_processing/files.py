"""Names of the files processing derives from a measurement's data file.

All derived files of a measurement lie in one folder, under names fixed by the
step that writes them.
"""

#: Format of the canonical ("squeezed") representation of height data
CANONICAL_DATAFILE_FORMAT = "nc"

SQUEEZED_DATAFILE_FORMAT = CANONICAL_DATAFILE_FORMAT

#: Name of the squeezed datafile in the derived folder
SQUEEZED_FILENAME = f"squeezed.{CANONICAL_DATAFILE_FORMAT}"
#: Stem of the thumbnail's name in the derived folder (`thumbnail.<format>`)
THUMBNAIL_STEM = "thumbnail"
#: Name of the deep zoom images' descriptor in the derived folder
DEEPZOOM_FILENAME = "dzi.json"
#: Name of the height pyramid in the derived folder: the height values of a map
#: in a single file, a zipped OME-Zarr that the interactive viewer reads with
#: HTTP range requests
PYRAMID_FILENAME = "pyramid.ozx"

#: The longest name of a derived file (as `Manifest.filename` holds it)
MAX_FILENAME_LENGTH = 255
