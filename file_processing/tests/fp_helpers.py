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
    )
    defaults.update(values)
    return schemas.InspectionParameters(**defaults)
