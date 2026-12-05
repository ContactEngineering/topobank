"""A processing step as a deployment provides one, for tests.

topobank ships the steps `squeezed`, `thumbnail` and `pyramid`
(`topobank_file_processing.steps`); anything else is a step of the deployment
whose frontend needs it, named by its import path in
``TOPOBANK_PROCESSING_STEPS``. `DeepZoomStep` is such a step, for the tests of
topobank and of the packages built on it.
"""

from topobank_file_processing.files import DEEPZOOM_FILENAME
from topobank_file_processing.rendering import visualization_topography


class DeepZoomStep:
    """JPEG deep zoom images of a map: `dzi.json` and the tiles in
    `dzi_files/`. Fills the deprecated field `Topography.deepzoom`."""

    name = "deepzoom"
    version = "2"
    required = True

    def applies_to(self, adapter):
        return adapter.has_deepzoom

    def owns(self, filename):
        return filename.split("/", 1)[0] in (DEEPZOOM_FILENAME, "dzi_files")

    def write(self, data, adapter, params, options, save):
        adapter.write_deepzoom(
            visualization_topography(
                data, params.detrend_mode, params.visualization_detrend_mode
            ),
            save,
        )
