# topobank-file-processing

The code that processes the data file of a measurement for
[topobank](https://github.com/ContactEngineering/topobank): given the file and
the parameters its user set, it finds the file's metadata and writes its derived
files (squeezed datafile, thumbnail, deep zoom images, and whatever processing
steps a deployment adds).

It needs no Django, no database and nothing of topobank, so a processing
runtime (a Celery worker, a container on another service) can install it alone.
It depends on NumPy, SurfaceTopography, Matplotlib and Pillow. The extra
`pyramid` adds what writing the zoomable height pyramid needs.

```sh
pip install "topobank-file-processing[pyramid] @ git+https://github.com/ContactEngineering/topobank.git#subdirectory=file_processing"
```

topobank ships the same package inside its own distribution; do not install
both into one environment in different versions.

## Modules

| Module | Holds |
| --- | --- |
| `schemas` | `InspectionParameters`, `InspectionResult`, which survive JSON |
| `files` | names of the derived files |
| `readers` | opening a data file and reading it with the user's parameters |
| `kinds` | measurement kinds (map, uniform and nonuniform line scan) and their adapters |
| `metadata` | bandwidth, detrend parameters, undefined-data fraction |
| `rendering` | writers of the thumbnail and the deep zoom images |
| `steps` | the processing steps that write derived files, and resolving a deployment's own |
| `inspection` | `inspect_datafile`, which does all of it |

## Development

```sh
pip install -e ".[pyramid,dev]"
pytest
lint-imports
```

`lint-imports` fails if the package imports Django, Celery, Ray, a storage
client or topobank.
