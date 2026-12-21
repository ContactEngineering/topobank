`AnalysisController` bounds what one request can cost. It handles at most 1000
subjects, counting the measurements of datasets (`TooManySubjectsError`
otherwise), and returns no analyses without subjects instead of every result
that matches the keyword arguments. `trigger_missing_analyses` starts at most
200 analyses per call, and for a user who is not signed in only with the
default parameters of the workflow. Subjects are authorized, and the
measurements of datasets added, with one query per type of subject instead of
one per subject
