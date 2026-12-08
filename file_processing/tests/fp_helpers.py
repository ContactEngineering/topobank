"""Helpers of the tests: a writer that needs only a directory, and parameters."""

import os

from topobank_file_processing import schemas

#: The data files the tests read. They are the ones topobank ships for its own
#: tests, found by their place in the repository, so that these tests need no
#: topobank.
FIXTURE_DATA_DIR = os.path.join(
    os.path.dirname(__file__), "..", "..", "topobank", "testing", "data"
)


class LocalWriter:
    """A writer that needs nothing but a directory."""

    def __init__(self, root):
        self.root = root
        self.keys = []

    def save(self, name, path):
        target = os.path.join(self.root, name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(path, "rb") as src, open(target, "wb") as dst:
            dst.write(src.read())
        self.keys.append(name)
        return {"key": name, "size": os.path.getsize(target)}

    def delete(self, keys=None):
        for key in list(self.keys if keys is None else keys):
            os.remove(os.path.join(self.root, key))
            self.keys.remove(key)


class DeepZoomStep:
    """A step as a deployment provides one: JPEG deep zoom images of a map."""

    name = "deepzoom"
    version = "2"
    required = True

    def applies_to(self, adapter):
        return adapter.has_deepzoom

    def owns(self, filename):
        return filename.split("/", 1)[0] in ("dzi.json", "dzi_files")

    def write(self, data, adapter, params, options, save):
        adapter.write_deepzoom(data, save)


#: Every shipped step but the pyramid, which needs the `pyramid` extra, and a
#: deployment's own
STEPS = ("squeezed", "thumbnail", "fp_helpers.DeepZoomStep")


def parameters(**values):
    defaults = dict(
        name="measurement",
        filename="10x10.txt",
        data_source=None,
        size_x=1.0,
        size_y=1.0,
        unit="nm",
        height_scale=1.0,
        is_periodic=None,
        fill_undefined_data_mode="do-not-fill",
        detrend_mode="center",
        instrument_name="",
        instrument_parameters={},
        steps=STEPS,
    )
    defaults.update(values)
    return schemas.InspectionParameters(**defaults)
