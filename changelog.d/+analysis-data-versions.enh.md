Analyses record the version of the data they were computed from (of the
measurement, the digital surface twin, or each twin of a set), and are out of
date once it changes: a data version of a twin now changes with each of its
measurements and when one is added or removed. Replaces the
`post_refresh_cache` signal, `Topography.data_changed` and the stamping of
`WorkflowResult.deprecation_time`, which now only marks results outdated for
other reasons (#1469)
