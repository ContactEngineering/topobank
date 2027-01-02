class AnalysisTooLargeError(Exception):
    """Predicted memory of a workflow result exceeds what a worker can provide.

    The message is shown to the user in the analysis card, so it says what
    happened and what to do about it rather than quoting internals.
    """

    def __init__(self, estimate, budget):
        self._estimate = estimate
        self._budget = budget
        super().__init__(estimate, budget)

    def __str__(self):
        from django.template.defaultfilters import filesizeformat

        return (
            f"This analysis is predicted to need about {filesizeformat(self._estimate)} "
            f"of memory, more than the {filesizeformat(self._budget)} available to a "
            "single analysis, so it was not started. Running it would have exhausted "
            "the memory of the machine. Consider analysing a smaller region or a "
            "coarser version of this measurement."
        )


class SubjectNotReadyException(Exception):
    """Subject is not in SUCCESS state when triggering a workflow result."""

    def __init__(self, subject):
        self._subject = subject

    def __str__(self):
        return f"The workflow subject {self._subject} is not in SUCCESS state."


class MeasurementNotReadableError(Exception):
    """The measurement to analyse was never read: processing its file failed.

    The message is shown to the user in the analysis card. Without this, the
    analysis fails with the list of everything the file readers tried.
    """

    def __init__(self, topography):
        # The measurement, or its name: an exception is rebuilt from its
        # arguments when it is copied or unpickled (as Celery does)
        self._name = getattr(topography, "name", topography)
        super().__init__(self._name)

    def __str__(self):
        return (
            f"The file of the measurement '{self._name}' could not be read, so "
            "there is no data to analyse. The measurement shows what was wrong "
            "with the file; upload it again, or in another format, to analyse it."
        )
