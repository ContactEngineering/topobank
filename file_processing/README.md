# topobank-file-processing

The code that processes the data file of a measurement for
[topobank](https://github.com/ContactEngineering/topobank): given the file and
the parameters its user set, it finds the file's metadata and writes its derived
files (the squeezed datafile, and whatever processing steps a deployment lists:
thumbnail, height pyramid, its own).

It needs no Django, no database and nothing of topobank, so a processing
runtime (a Celery worker, a container on another service) can install it alone.
It depends on NumPy, SurfaceTopography, Matplotlib and Pillow. The extra
`pyramid` adds what the step `pyramid` needs (zarr), the extra `s3` what
`S3Storage` needs (boto3).

```sh
pip install "topobank-file-processing[pyramid] @ git+https://github.com/ContactEngineering/topobank.git#subdirectory=file_processing"
```

topobank ships the same package inside its own distribution; do not install
both into one environment in different versions.

## Running it

A runtime calls one function, with the request topobank built and the storage
of its environment:

```python
from topobank_file_processing.handler import run
from topobank_file_processing.s3 import S3Storage

report = run(request, S3Storage("my-bucket"))  # `request`: a dict, from JSON
```

`run` downloads the data file, inspects it, runs the steps the request lists,
and uploads into the request's folder each derived file, then `index.json`, and
last `result.json`, the report it also returns. An error does not raise: it is
in the report. A storage is any object with `download(key, path)`,
`upload(path, key)` and `delete(keys)`; `LocalStorage` is one for a directory.

A step of a deployment is any object with the attributes `steps` describes,
listed in the request by its import path.

## Modules

| Module | Holds |
| --- | --- |
| `handler` | `run(request, storage)` |
| `schemas` | the contract, as pydantic models that survive JSON (`model_dump(mode="json")`, `model_validate`): `ProcessingRequest`, `InspectionParameters`, `InspectionResult`, `RunReport`, `DerivedIndex`, `MeasurementRef`; `validate_report` |
| `storage`, `s3` | `Storage`; `LocalStorage`, `S3Storage`; `clean_filename` |
| `files` | names of the derived files |
| `readers` | opening a data file and reading it with the user's parameters |
| `kinds` | measurement kinds (map, uniform and nonuniform line scan) and their adapters |
| `metadata` | bandwidth, detrend parameters, undefined-data fraction |
| `rendering` | writers of the thumbnail and of JPEG deep zoom images |
| `steps` | the processing steps `squeezed` (always run), `thumbnail`, `pyramid` and `metadata`, and resolving a deployment's own |
| `inspection` | `inspect_datafile`, the compute core |
| `json_values` | `to_json`, the conversion of values to JSON, and `ExtendedJSONEncoder`, the same as an encoder class |

## Development

```sh
pip install -e ".[pyramid,dev]"
pytest
lint-imports
```

`lint-imports` fails if the package imports Django, Celery, Ray, django-storages
or topobank.
