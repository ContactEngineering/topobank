`topobank.analysis.controller` is removed. `AnalysisController`, with its
limits on subjects and started analyses and `TooManySubjectsError`, is now part
of topobank-rest-api, the only package that used it, as
`topobank_rest_api.analysis.v1.controller`
