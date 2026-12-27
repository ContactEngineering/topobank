import json
import warnings

from django.core.files.base import ContentFile
from topobank_file_processing.json_values import ExtendedJSONEncoder

JSON_CONSTANTS = {
    "NaN": float("nan"),
    "-Infinity": float("-inf"),
    "Infinity": float("inf"),
}


def loads_with_constants_as_strings(content):
    """Parse JSON `content`, with the non-standard constants `NaN`, `Infinity`
    and `-Infinity` (which Python writes for such floats) as the strings of the
    same name. The result is then standard JSON, as a database stores it;
    `decode_constants` turns the strings back into floats."""
    return json.loads(content, parse_constant=str)


def decode_constants(d):
    """Turn the strings "NaN", "Infinity" and "-Infinity" in `d` into the
    corresponding floats (see `loads_with_constants_as_strings`)."""
    if isinstance(d, dict):
        return {key: decode_constants(value) for key, value in d.items()}
    elif isinstance(d, list):
        return [decode_constants(value) for value in d]
    elif isinstance(d, str) and d in JSON_CONSTANTS:
        return JSON_CONSTANTS[d]
    return d


class SplitDictionaryHere:
    """Wrapper class for usage with `store_split_dict`.

    This allows to wrap a dictionary such that the function
    `store_split_dict` stores it in a separate file in storage.
    See there for more information.
    """

    def __init__(self, name, dict, supplementary={}):
        """

        Parameters
        ----------
        name : str
            Name of the subdirectionary. This will be used as a file prefix
            when writing this dictionary to JSON
        dict : dict
            The actual dictionary.
        supplementary : dict
            Supplementary dictionary to include only into the split variant.
        """
        warnings.warn(
            "`SplitDictionaryHere` is deprecated: write the file with "
            "`ManifestSet.save_json` and put its name into the result (see "
            "`topobank.analysis.workflows.series_entry`).",
            DeprecationWarning,
            stacklevel=2,
        )
        self._name = name
        self._dict = dict
        self._supplementary = supplementary

    def __getitem__(self, key):
        return self._dict.__getitem__(key)

    def __setitem__(self, key, value):
        return self._dict.__setitem__(key, value)

    @property
    def name(self):
        return self._name

    @property
    def dict(self):
        return self._dict

    @property
    def supplementary(self):
        return self._supplementary


def store_split_dict(folder, name, src_dict):
    """Store a dictionary in storage with optional splitting into several files.

    Parameters
    ----------
    folder : topobank.files.models.ManifestSet
        ManifestSet that contains the dictionary files
    name : str
        Determines the files name under which the dict is stored, the extension '.json'
        is appended automatically.
    src_dict : dict
        Dictionary to store, if it contains elements which are instances of
        `SplitDictionaryHere`, the corresponding dictionary is saved into a separate
        file, not in the root file which represents `src_dict`.

    Returns
    -------
    bytes
        The content of the root file, `<name>.json`.

    Each split dictionary is replaced in the root file by its supplementary
    dictionary and the key `file`, the name of the file it was written to.

    Deprecated: a workflow writes the files it needs itself (see
    `topobank.analysis.workflows.series_entry`), and returns what goes into the
    root file.

    Caution: Don't use the string literals "NaN" and "Infinity" and "-Infinity" as
             values, unless you want them decoded as the corresponding float values.
             This is a workaround for not having NaN in the JSON standard.
    """
    # Traverse dictionary and search for instances of SplitDictionaryHere.
    # Those are written to separate files.

    # We're using our own JSON encoder here, because it represents NaN values as null
    encoder_cls = ExtendedJSONEncoder

    def _split_dict(d):
        if isinstance(d, SplitDictionaryHere):
            split_d = _split_dict(d.dict)
            folder.save_file(
                f"{d.name}.json",
                "der",
                ContentFile(json.dumps(split_d, cls=encoder_cls).encode("utf-8")),
            )
            # Include supplementary dictionary in the toplevel JSON
            return {**d.supplementary, "file": f"{d.name}.json"}
        elif hasattr(d, "items"):
            new_d = {}
            for key, value in d.items():
                new_d[key] = _split_dict(value)
            return new_d
        elif isinstance(d, list):
            new_d = []
            for value in d:
                new_d.append(_split_dict(value))
            return new_d
        else:
            return d

    split_d = _split_dict(src_dict)
    content = json.dumps(split_d, cls=encoder_cls).encode("utf-8")
    folder.save_file(f"{name}.json", "der", ContentFile(content))
    return content


#: Key under which result files from before `file` name the file a part of the
#: result was written to (by `store_split_dict`)
LEGACY_FILE_KEY = "__external__"


def rename_legacy_file_keys(d):
    """Rename the key `__external__`, under which older result files name the
    file a part of the result was written to, to `file`, as it is written now."""
    if isinstance(d, dict):
        return {
            ("file" if key == LEGACY_FILE_KEY else key): rename_legacy_file_keys(value)
            for key, value in d.items()
        }
    elif isinstance(d, list):
        return [rename_legacy_file_keys(value) for value in d]
    return d
