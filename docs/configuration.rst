Configuration
=============

DOI Generation
--------------
.. list-table:: DOI Generation
    :widths: 25 10 20 45
    :header-rows: 1

    * - ENV Variable
      - Type
      - Default
      - Description
    * - :code:`PUBLICATION_URL_PREFIX`
      - str
      - :code:`'https://contact.engineering/go/'`
      - Every publication has a unique *short url* which is calculated from the internal ID. This short url
        is appended to this URL. Together it's the URL which leads to the webpage in the app showing
        the published surface.
    * - :code:`PUBLICATION_DOI_MANDATORY`
      - bool
      - :code:`False`
      - If set to `True`, a publication fails if the DOI generation fails.
    * - :code:`PUBLICATION_DOI_PREFIX`
      - str
      - :code:`'99.999'` (invalid)
      - Must start with `10.`, use a prefix registered by you.
    * - :code:`DATACITE_USERNAME`
      - str
      - :code:`testuser`
      - User at DataCite which is allowed to register DOIs.
    * - :code:`DATACITE_PASSWORD`
      - str
      - :code:`testpassword`
      - Password of above user at DataCite.
    * - :code:`DATACITE_API_URL`
      - str
      - :code:`'https://api.test.datacite.org'`
      - URL of the API at DataCite. The default references an API for testing your setup. The real URL is
        `'https://api.datacite.org'`. Use that for real DOIs.
    * - :code:`PUBLICATION_DOI_STATE`
      - str
      - :code:`'draft'`
      - One of `'draft'`, `'registered'`, and `'findable'`. Only `'draft'` DOIs can be deleted, so change with care.
        Registered DOIs can be converted to findable DOIs later and vice versa. Findable DOIs are the state
        you finally want to real DOIs. The default value should be used for testing unless you know the
        DOIs are okay to be persistent.
    * - :code:`PUBLICATION_MAX_NUM_AUTHORS`
      - int
      - :code:`200`
      - Maximum number of authors per publication.
    * - :code:`PUBLICATION_MAX_NUM_AFFILIATIONS_PER_AUTHOR`
      - int
      - :code:`20`
      - Maximum number affiliations per author per publication.

Data import
-----------
.. list-table:: Data import
    :widths: 25 10 20 45
    :header-rows: 1

    * - ENV Variable
      - Type
      - Default
      - Description
    * - :code:`TOPOBANK_REJECT_INCOMPLETE_METADATA`
      - bool
      - :code:`False`
      - If set to `True`, uploaded files that are of a supported format and can be read, but
        that do not contain the metadata required to process them (physical size and unit), are
        rejected. The measurement's task fails with an explicit error stating that the format is
        supported but the metadata is incomplete, instead of leaving the measurement in a state
        that requires the user to fill in the missing metadata manually. Container/ZIP imports
        are not affected, because they carry this metadata in their ``index.json`` and populate
        it before the file is inspected.


Container / ZIP export
----------------------
.. list-table:: Container / ZIP export
    :widths: 25 10 20 45
    :header-rows: 1

    * - ENV Variable
      - Type
      - Default
      - Description
    * - :code:`TOPOBANK_SPOOL_MAX_SIZE`
      - int
      - :code:`67108864` (64 MB)
      - Maximum archive size in bytes kept in memory before spilling to disk during ZIP file creation.


Measurement images
------------------
.. list-table:: Measurement images
    :widths: 25 10 20 45
    :header-rows: 1

    * - Setting
      - Type
      - Default
      - Description
    * - :code:`TOPOBANK_THUMBNAIL_FORMAT`
      - str
      - :code:`'jpeg'`
      - Image format of a measurement's thumbnail, as Pillow names it.
    * - :code:`TOPOBANK_VISUALIZATION_DETREND_MODE`
      - str
      - :code:`None`
      - Detrending applied to a measurement's thumbnail and deep zoom images when the measurement's own
        ``detrend_mode`` removes less: ``"height"`` removes tilt, ``"curvature"`` removes curvature and tilt.
        ``None`` shows the measurement as analyses see it. Only the images change; analyses and the squeezed
        datafile keep the measurement's own ``detrend_mode``. Existing images change only once the
        measurement's cache is refreshed (``manage.py refresh_cache``).


Task processing
---------------

.. list-table:: Task processing
    :widths: 25 10 20 45
    :header-rows: 1

    * - Setting
      - Type
      - Default
      - Description
    * - :code:`TOPOBANK_PROCESSING_BACKEND`
      - str
      - :code:`None`
      - Dotted path of a function ``submit(request)`` that runs the processing of a measurement
        instead of the Celery task, e.g. on a serverless function (``topobank.manager.backends``).
        It is handed the request ``backends.build_request`` builds, as a dict, and returns once the
        run is handed off. The runtime runs ``topobank_file_processing.handler.run`` with it, in a
        folder of its own for each attempt (``backends.attempt_target``), and the run's report
        comes back to ``backends.record_report``, or, stored as ``result.json``, to
        ``backends.record_result_file``. ``None`` processes in the Celery worker.
    * - :code:`TOPOBANK_PROCESSING_REPORTS_IN_STORAGE`
      - bool
      - :code:`False`
      - Whether runs on the backend are recorded from the ``result.json`` they store, through a
        storage notification. The custodian then records a stored report whose notification was
        lost, before it would fail the run as lost.
    * - :code:`TOPOBANK_RESULT_SWEEP_GRACE`
      - timedelta or seconds
      - :code:`None` (five minutes)
      - How long a stored report may wait for its notification before the custodian records it.
    * - :code:`TOPOBANK_PROCESSING_STEPS`
      - list
      - :code:`['squeezed']`
      - The processing steps that derive files from each measurement's data file
        (``topobank_file_processing.steps``), by the name of a shipped step (``squeezed``,
        ``thumbnail``, ``pyramid``, ``metadata``) or the import path of a step provided by another package.
        ``squeezed`` always runs, and is all that runs by default: a deployment lists the images its
        frontend shows. ``thumbnail`` writes ``thumbnail.<format>``, ``pyramid`` the height values of a
        map at every zoom level in one file (``pyramid.ozx``), ``metadata`` the metadata in the header
        of the data file as its reader reports it (``metadata.json``). JPEG deep zoom images (``dzi.json``)
        are a step of the deployment that shows them.
        The files of all steps go into the measurement's ``derived`` folder under names fixed by the
        steps, next to the folder's ``index.json`` and the ``result.json`` of the run that wrote it.
        A step applies to the kinds of
        measurement it chooses (``pyramid`` to maps only). After a step is added, or its version or
        options change, ``manage.py reprocess_outdated`` processes the measurements again whose files
        are out of date. ``manage.py make_pyramids`` writes only the ``pyramid`` of the maps that have
        none (``--published`` for those of published datasets, ``--check-storage`` to also find
        pyramids that are recorded but gone from storage), from the squeezed datafile where that
        is current: it keeps the other files and also serves a measurement whose data file is gone.
    * - :code:`TOPOBANK_PROCESSING_STEP_OPTIONS`
      - dict
      - :code:`{}`
      - Options handed to the processing steps, by step name. They are part of the version a step's
        files are recorded with, so changing them makes the measurements out of date.
    * - :code:`TOPOBANK_PROCESSING_STORAGE_PREFIX`
      - str
      - :code:`'derived'`
      - Storage folder under which the processing of a measurement writes its derived files, in a
        folder per measurement and run. This is where the files stay: the manifests created for
        them reference the files where they were written, so changing the prefix affects only the
        files written from then on. A plain folder name, without a leading slash or ``..``.
    * - :code:`TOPOBANK_TASK_RECLAIM_AFTER`
      - int
      - :code:`None`
      - Seconds after which a redelivered task message may take over a run recorded as ``STARTED``
        under the same task id. ``None`` takes a run over only once it is older than the task's
        hard time limit; a task with no hard time limit is never taken over. A redelivery that
        arrives sooner is ignored, which acknowledges and consumes it, so the broker's visibility
        timeout must exceed this value (or the hard time limit) for a crashed worker's message to
        be picked up at all. Otherwise the row waits for the custodian, which gives a run up as
        lost only once it is this old (past it no worker holds the run, and a processing backend
        has had as long to end it); without a hard time limit the custodian relies on the workers
        alone, and a lost Celery run's files are kept until it is past the hard time limit
        (indefinitely without one), as it may still record its result. A row still pending this
        long after its dispatch reads as failed and may be dispatched again; its message, if it
        is delivered later, does not run and fails the row.


Workflows
---------

.. list-table:: Workflows
    :widths: 25 10 20 45
    :header-rows: 1

    * - Setting
      - Type
      - Default
      - Description
    * - :code:`TOPOBANK_WORKFLOW_DISPATCHER`
      - str
      - :code:`None`
      - Dotted path of a callable ``dispatcher(analysis, force_submit)`` that hands a workflow
        result just set pending to whatever runs it, called once the submitting transaction
        commits. ``None`` sends it to the Celery task (``submit_analysis_task_to_celery``, which a
        dispatcher may delegate to for the workflows it does not run itself). A dispatcher that
        runs a workflow elsewhere sets ``analysis.task_id`` right away and drives ``task_state``
        itself. The dependencies of a workflow are scheduled by the Celery task and do not pass
        through the dispatcher.


File uploads
------------

Defaults for these live in :code:`topobank/settings/defaults.py`; a deployment
only defines the ones it wants to change.

.. list-table:: File uploads
    :widths: 25 10 20 45
    :header-rows: 1

    * - ENV Variable
      - Type
      - Default
      - Description
    * - :code:`TOPOBANK_UPLOAD_EXPIRE_SECONDS`
      - int
      - :code:`900`
      - Seconds a presigned upload POST stays valid.
    * - :code:`TOPOBANK_MAX_MEASUREMENT_UPLOAD_BYTES`
      - int
      - :code:`5368709120` (5 GiB)
      - Size ceiling for a measurement file, carried in the upload policy so storage enforces it.
        S3 refuses a single object above 5 GiB, so a larger value here would only promise what
        storage then rejects.
    * - :code:`TOPOBANK_MAX_ATTACHMENT_UPLOAD_BYTES`
      - int
      - :code:`104857600` (100 MiB)
      - Size ceiling for a single attachment, carried in the upload policy.
    * - :code:`TOPOBANK_MAX_ATTACHMENTS_PER_SURFACE`
      - int
      - :code:`200`
      - Maximum number of attachments a single dataset may hold. Bounds the unpaginated listing.
    * - :code:`TOPOBANK_OPAQUE_CONTENT_TYPE`
      - str
      - :code:`'binary/octet-stream'`
      - Content type stored for an attachment that is not previewable. Opaque on purpose: a bare
        presigned GET serves from the bucket origin, where an inline `.html` or `.svg` would be
        stored XSS. Measurement files are always stored opaquely and ignore this setting.
    * - :code:`TOPOBANK_INLINE_PREVIEW_TYPES`
      - dict
      - :code:`{'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.gif': 'image/gif'}`
      - Attachment extensions a browser may render inline, mapped to the content type stored for
        them. The type is derived from the extension, never taken from the client. SVG stays out
        for the reason given above.
