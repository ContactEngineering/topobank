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
#: Name of the descriptor of JPEG deep zoom images in the derived folder, which
#: a deployment's own step writes (`rendering.write_deepzoom`)
DEEPZOOM_FILENAME = "dzi.json"
#: Name of the height pyramid in the derived folder: the height values of a map
#: in a single file, a zipped OME-Zarr that the interactive viewer reads with
#: HTTP range requests
PYRAMID_FILENAME = "pyramid.ozx"

#: Name of the metadata the reader found in the header of the data file
#: (`raw_metadata`), as JSON
METADATA_FILENAME = "metadata.json"

#: Name of the index of a derived folder (`schemas.DerivedIndex`): its files, the
#: step that wrote each, the steps' versions, and the digest of the parameters
INDEX_FILENAME = "index.json"
#: Name of the report of the run that wrote a derived folder
#: (`schemas.RunReport`), which is written last
RESULT_FILENAME = "result.json"
#: The files a run writes besides those of its steps; no step may own them
RUN_FILENAMES = (INDEX_FILENAME, RESULT_FILENAME)

#: The longest name of a derived file (as `Manifest.filename` holds it)
MAX_FILENAME_LENGTH = 255


def thumbnail_filename(format):
    """Name of the thumbnail of image format `format` in the derived folder."""
    return f"{THUMBNAIL_STEM}.{format}"
