"""Processing a measurement's data file, without Django.

Given the data file of a measurement and the parameters its user set, this
package finds the file's metadata and writes its derived files (the squeezed
datafile, and whatever steps a deployment lists: thumbnail, height pyramid, its
own).
It is the code a processing runtime needs: a Celery worker, or a container
elsewhere that holds no Django, no database and nothing of topobank.

It imports only the standard library, NumPy, Pillow, Matplotlib, pydantic and
SurfaceTopography. topobank decides where processing runs and records what it
finds; `topobank.manager.processing`, `.kinds` and `.steps` re-export this
package under the names it had there.

- `handler`: `run(request, storage)`, the entry point of every runtime
- `schemas`: the contract, as pydantic models: `ProcessingRequest`, `InspectionParameters`,
  `InspectionResult`, `RunReport`, `DerivedIndex`, and `MeasurementRef` for
  readers without database access
- `storage`, `s3`: `Storage`, with `LocalStorage` and `S3Storage`
- `files`: names of the derived files
- `readers`: opening and reading a data file
- `kinds`: measurement kinds and their adapters
- `metadata`: bandwidth, detrending, undefined data
- `rendering`: thumbnail and JPEG deep zoom writers
- `steps`: the processing steps that write derived files
- `inspection`: `inspect_datafile`, the compute core
"""
