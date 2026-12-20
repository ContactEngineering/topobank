"""Default values for the ``TOPOBANK_*`` settings.

A deployment overrides any of these in its own Django settings module.
"""

#: Seconds a presigned upload POST stays valid.
TOPOBANK_UPLOAD_EXPIRE_SECONDS = 900

#: Ceiling for a measurement file. S3 refuses a single object above 5 GiB, so a
#: larger value here would only promise what storage then rejects.
TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES = 5 * 1024**3

#: Ceiling for a single attachment.
TOPOBANK_MAX_ATTACHMENT_UPLOAD_BYTES = 100 * 1024**2

#: Ceiling on attachments per dataset; bounds the unpaginated listing.
TOPOBANK_MAX_ATTACHMENTS_PER_SURFACE = 200

#: Stored type for an attachment that is not previewable. Opaque on purpose: a
#: bare presigned GET serves from the bucket origin, where an inline ``.html``
#: or ``.svg`` would be stored XSS.
TOPOBANK_OPAQUE_CONTENT_TYPE = "binary/octet-stream"

#: Attachment extensions a browser may render inline, mapped to the stored type.
#: SVG stays out for the reason above.
TOPOBANK_INLINE_PREVIEW_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

#: Seconds after which a delivered message may take over a task that is still
#: recorded as ``STARTED`` under the same Celery task id. With ``task_acks_late``
#: the broker redelivers the message of a worker that died mid-run once its
#: visibility timeout lapses, but it redelivers the message of a run that merely
#: outlives that timeout just the same, and a second delivery must not take over
#: a live run. ``None`` (the default) takes a run over only once it is older than
#: the task's hard time limit, past which the worker has killed it; a task with
#: no hard time limit is never taken over. Set a number of seconds to take over
#: sooner, on an installation where no run can live that long.
TOPOBANK_TASK_RECLAIM_AFTER = None

#: Detrending applied to a measurement's thumbnail and deep zoom images on top of
#: its own ``detrend_mode`` -- one of the ``Topography.DETREND_MODE_CHOICES`` keys,
#: or ``None`` to show the measurement exactly as analyses see it. Only the images
#: are affected.
TOPOBANK_VISUALIZATION_DETREND_MODE = None

#: Image format of a measurement's thumbnail
TOPOBANK_THUMBNAIL_FORMAT = "jpeg"

#: Storage prefix under which the processing of a measurement writes its derived
#: files, one folder per measurement and run. This is where they stay: the
#: manifests created for them reference the files where they were written, so
#: that changing the prefix affects only the files written from then on.
TOPOBANK_PROCESSING_STORAGE_PREFIX = "derived"

#: Dotted path of a function ``submit(request)`` that runs the claimed
#: processing of a measurement instead of the Celery task, or ``None`` (the
#: default) for the Celery task (see ``topobank.manager.backends``). It is called
#: once the dispatching transaction commits, often within a web request, with
#: the run started and the request built from the measurement as it is then
#: (``backends.build_request``, as a JSON-safe dict); it only hands the run off
#: (an asynchronous invocation, say) and returns, and an exception it raises
#: fails the run. The runtime processes the data file with
#: ``topobank_file_processing.handler.run``, in a folder of its own for each
#: attempt within the request's folder (``backends.attempt_target``), so that a
#: retried attempt cannot touch the files of one that was recorded, and the run's
#: report comes back to ``backends.record_report`` (in a worker, as it deletes
#: the files the report replaces), or, stored as ``result.json``, to
#: ``backends.record_result_file``. A run that is never recorded is failed by
#: the custodian as lost once it is older than the task's hard time limit (see
#: ``TOPOBANK_TASK_RECLAIM_AFTER``; the workers cannot vouch for a run the
#: backend holds, so neither can they for a Celery run of the same model while
#: a backend is configured), which must therefore exceed the longest a healthy
#: run can take to end, from the hand-off through any wait before the backend
#: runs it to the recording of its result.
TOPOBANK_PROCESSING_BACKEND = None

#: Whether runs on the backend are recorded from the report they store
#: (``result.json``, through a storage notification): the custodian then records
#: a stored report whose notification was lost before it fails its run as lost
#: (``backends.sweep_unrecorded_results``). Off, storage is never listed for it.
TOPOBANK_PROCESSING_REPORTS_IN_STORAGE = False

#: How long a stored report may wait for its notification before the custodian
#: records it (a ``timedelta`` or seconds); ``None`` for five minutes
TOPOBANK_RESULT_SWEEP_GRACE = None

# The processing steps that derive files from each measurement's data file
# (`topobank_file_processing.steps`), by the name of a shipped step ("squeezed",
# "thumbnail", "pyramid") or the import path of a step. "squeezed" always runs,
# and is all that runs by default: which images a measurement needs is for the
# deployment's frontend to say. JPEG deep zoom images are a step of the deployment
# that shows them.
# The files go into the measurement's `derived` folder.
TOPOBANK_PROCESSING_STEPS = ["squeezed"]

# Options handed to the processing steps, by step name. Part of the version a
# step's files are recorded with, so changing them makes measurements out of
# date (see the management command `reprocess_outdated`).
TOPOBANK_PROCESSING_STEP_OPTIONS = {}

#: Dotted path of a callable ``dispatcher(analysis, force_submit)`` that hands a
#: workflow result just set pending to whatever runs it, or ``None`` (the
#: default) for the Celery task (``submit_analysis_task_to_celery``). It is
#: called once the submitting transaction commits, from every submit path, and
#: only hands the run off. A dispatcher that does not delegate to the Celery
#: task must set ``analysis.task_id`` to an id of its own right away and drive
#: ``task_state`` itself (see ``topobank.analysis.models.dispatch_workflow``).
#: The dependencies of a workflow are scheduled by the Celery task itself and do
#: not pass through the dispatcher.
TOPOBANK_WORKFLOW_DISPATCHER = None

#: The cache (an alias in `CACHES`) that keeps the content of small files the
#: system writes, so that reading them needs no request to storage
#: (`topobank.files.cache`). Its entries expire; with Redis shared with the
#: Celery broker, use an eviction policy that evicts only keys that expire
#: (`volatile-lru`).
TOPOBANK_FILE_CACHE = "default"

#: Largest file, in bytes, whose content is kept in the file cache; 0 caches none
TOPOBANK_FILE_CACHE_MAX_BYTES = 256 * 1024

#: Seconds an entry of the file cache lives
TOPOBANK_FILE_CACHE_TIMEOUT = 24 * 60 * 60

#: Threads that read files missing in the cache from storage at once, when many
#: are read together (`topobank.files.cache.read_contents`)
TOPOBANK_FILE_CACHE_READ_WORKERS = 16
